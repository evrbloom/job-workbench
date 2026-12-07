from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config_bundle import config_bundle
from app.models.job import Job

logger = logging.getLogger("job_hunter.services.match_score")

Band = Literal["H", "M", "boundary", "L", "excluded"]


@dataclass(frozen=True)
class MatchReason:
    code: str
    message: str
    terms: list[str]
    field: str
    section: str | None = None
    paragraph_index: int | None = None


@dataclass(frozen=True)
class MatchResult:
    band: Band
    direction: str
    score: int
    reasons: list[MatchReason]
    rule_version: str


@dataclass(frozen=True)
class _Paragraph:
    field: str
    section: str
    index: int
    text: str


@dataclass(frozen=True)
class _TitleConditionMatch:
    terms: list[str]
    grouped_only: bool


def _config_path() -> Path:
    return config_bundle().config_dir / "match_rules.toml"


@lru_cache(maxsize=1)
def load_match_rules() -> dict[str, Any]:
    bundle = config_bundle()
    rules = deepcopy(bundle.raw["match_rules.toml"])
    scope = bundle.shared_match_scope()
    rules["location"] = {
        "allowed_cities": [city.label for city in scope.cities.values()],
        "remote_terms": list(scope.remote_terms),
    }
    rules.setdefault("hard_exclude", {})["company_flags"] = sorted(scope.excluded_employment_flags)
    return rules


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value or "").strip()


def _contains(text: str, term: str) -> bool:
    normalized_text = _normalize(text)
    normalized_term = _normalize(term)
    if not normalized_term:
        return False
    if re.fullmatch(r"[A-Za-z0-9_ +/.-]+", normalized_term):
        return (
            re.search(
                rf"(?<![A-Za-z0-9_]){re.escape(normalized_term)}(?![A-Za-z0-9_])",
                normalized_text,
                flags=re.IGNORECASE,
            )
            is not None
        )
    return normalized_term.casefold() in normalized_text.casefold()


def _matched_terms(text: str, terms: list[str]) -> list[str]:
    return list(dict.fromkeys(term for term in terms if _contains(text, term)))


def _has_excluded_group_suffix(
    text: str,
    term: str,
    rules: dict[str, Any],
    exclusions: list[dict[str, Any]],
) -> bool:
    normalized_text = _normalize(text)
    normalized_term = _normalize(term)
    matching_exclusions = [
        exclusion
        for exclusion in exclusions
        if normalized_term.casefold() == _normalize(str(exclusion["term"])).casefold()
    ]
    if not matching_exclusions:
        return False
    if re.fullmatch(r"[A-Za-z0-9_ +/.-]+", normalized_term):
        term_pattern = rf"(?<![A-Za-z0-9_]){re.escape(normalized_term)}(?![A-Za-z0-9_])"
    else:
        term_pattern = re.escape(normalized_term)
    matches = list(re.finditer(term_pattern, normalized_text, flags=re.IGNORECASE))
    for match in matches:
        remainder = normalized_text[match.end() :]
        excluded = False
        for exclusion in matching_exclusions:
            suffixes = _config_value(rules, str(exclusion["suffix_terms_ref"]))
            for suffix_value in suffixes:
                suffix = _normalize(str(suffix_value))
                suffix_end = (
                    r"(?![A-Za-z0-9_])" if re.fullmatch(r"[A-Za-z0-9_ +/.-]+", suffix) else ""
                )
                if re.match(
                    rf"[\s\-_–—]*{re.escape(suffix)}{suffix_end}",
                    remainder,
                    flags=re.IGNORECASE,
                ):
                    excluded = True
                    break
            if excluded:
                break
        if not excluded:
            return False
    return bool(matches)


def _title_condition_match(
    text: str, rules: dict[str, Any], rule: dict[str, Any]
) -> _TitleConditionMatch:
    direct_matches = _matched_terms(text, _config_value(rules, rule["title_terms_ref"]))
    all_groups = list(rule.get("title_all_groups", []))
    if not all_groups:
        return _TitleConditionMatch(direct_matches, False)

    group_matches = [_matched_terms(text, list(group)) for group in all_groups]
    exclusions_ref = rule.get("title_all_groups_suffix_exclusions_ref")
    if exclusions_ref:
        exclusions = list(_config_value(rules, str(exclusions_ref)))
        group_matches = [
            [
                term
                for term in matches
                if not _has_excluded_group_suffix(text, term, rules, exclusions)
            ]
            for matches in group_matches
        ]
    if not all(group_matches):
        return _TitleConditionMatch(direct_matches, False)
    return _TitleConditionMatch(
        list(
            dict.fromkeys(
                [*direct_matches, *(term for matches in group_matches for term in matches)]
            )
        ),
        not direct_matches,
    )


def _split_paragraphs(value: str | None, *, field: str, section: str) -> list[_Paragraph]:
    if not value or not value.strip():
        return []
    raw_parts = re.split(r"\n+", _normalize(value).replace("\r", "\n"))
    result: list[_Paragraph] = []
    seen: set[str] = set()
    for raw in raw_parts:
        text = re.sub(r"^\s*(?:[-*•·]|\d+[.、)])\s*", "", raw).strip()
        key = re.sub(r"[^\w]+", "", text, flags=re.UNICODE).casefold()
        if not text or not key or key in seen:
            continue
        seen.add(key)
        result.append(_Paragraph(field, section, len(result) + 1, text))
    return result


def _paragraphs(
    description: str | None,
    responsibilities: str | None,
    requirements: str | None,
) -> tuple[list[_Paragraph], list[_Paragraph]]:
    responsibility_parts = _split_paragraphs(
        responsibilities, field="responsibilities", section="responsibilities"
    )
    requirement_parts = _split_paragraphs(
        requirements, field="requirements", section="requirements"
    )
    if responsibility_parts or requirement_parts:
        return responsibility_parts + requirement_parts, responsibility_parts
    return (
        _split_paragraphs(description, field="description", section="unstructured"),
        [],
    )


def _matching_groups(text: str, groups: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    matches: list[tuple[str, list[str]]] = []
    for group in groups:
        terms = _matched_terms(text, group.get("terms", []))
        if not terms:
            continue
        if group.get("require_any") and not _matched_terms(text, group["require_any"]):
            continue
        if group.get("exclude_any") and _matched_terms(text, group["exclude_any"]):
            continue
        matches.append((str(group["key"]), terms))
    return matches


def _group_reasons(
    groups: list[tuple[str, list[str]]],
    *,
    code: str,
    message: str,
    field: str,
    section: str,
    paragraph_index: int | None = None,
) -> list[MatchReason]:
    return [
        MatchReason(
            code=f"{code}.{key}",
            message=message,
            terms=terms,
            field=field,
            section=section,
            paragraph_index=paragraph_index,
        )
        for key, terms in groups
    ]


def _result(
    rules: dict[str, Any],
    band: Band,
    direction: str,
    reasons: list[MatchReason],
) -> MatchResult:
    return MatchResult(
        band=band,
        direction=direction,
        score=int(rules["scores"][band]),
        reasons=reasons,
        rule_version=str(rules["rule_version"]),
    )


def _experience_upper_bound(value: str | None) -> int | None:
    text = _normalize(value or "")
    if not text or any(term in text for term in ("不限", "无经验", "应届")):
        return None
    if re.search(r"\d+\s*(?:年)?以上", text):
        return None
    values = [int(item) for item in re.findall(r"\d+", text)]
    return max(values) if values else None


def _config_value(rules: dict[str, Any], reference: str) -> Any:
    value: Any = rules
    for part in reference.split("."):
        value = value[part]
    return value


def _direction_configs(rules: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(item["id"]): item for item in rules["profile"]["directions"]}


def direction_display_name(
    direction: str | None, rules: dict[str, Any] | None = None
) -> str | None:
    if direction is None:
        return None
    active_rules = rules or load_match_rules()
    config = _direction_configs(active_rules).get(direction)
    return str(config.get("display_name", direction)) if config else direction


@dataclass
class _ScoringContext:
    rules: dict[str, Any]
    title: str
    paragraphs: list[_Paragraph]
    responsibility_parts: list[_Paragraph]
    body: str
    combined: str
    city: str | None
    experience: str | None
    exclude_flags: list[str]
    is_agency: bool
    directions: dict[str, dict[str, Any]]
    title_reasons: dict[str, list[MatchReason]]
    jd_reasons: dict[str, dict[str, MatchReason]]


def _direction_groups(context: _ScoringContext, direction: str) -> list[dict[str, Any]]:
    config = context.directions[direction]
    reference = config.get("signal_groups_ref")
    return list(_config_value(context.rules, str(reference))) if reference else []


def _title_reasons(context: _ScoringContext, direction: str) -> list[MatchReason]:
    if direction not in context.title_reasons:
        config = context.directions[direction]
        context.title_reasons[direction] = _group_reasons(
            _matching_groups(context.title, _direction_groups(context, direction)),
            code=str(config["title_reason_code"]),
            message=str(config["title_reason_message"]),
            field="title",
            section="title",
        )
    return context.title_reasons[direction]


def _matches_generic_title(title: str, direction: dict[str, Any]) -> bool:
    return any(
        re.search(str(pattern), title, flags=re.IGNORECASE)
        for pattern in direction.get("generic_title_patterns", [])
    )


def _jd_reasons(context: _ScoringContext, direction: str) -> dict[str, MatchReason]:
    if direction in context.jd_reasons:
        return context.jd_reasons[direction]
    config = context.directions[direction]
    paragraphs = (
        context.responsibility_parts
        if _matches_generic_title(context.title, config)
        else context.paragraphs
    )
    reasons: dict[str, MatchReason] = {}
    for paragraph in paragraphs:
        matches = _matching_groups(paragraph.text, _direction_groups(context, direction))
        for reason in _group_reasons(
            matches,
            code=str(config["jd_reason_code"]),
            message=str(config["jd_reason_message"]),
            field=paragraph.field,
            section=paragraph.section,
            paragraph_index=paragraph.index,
        ):
            reasons.setdefault(reason.code, reason)
    context.jd_reasons[direction] = reasons
    return reasons


def _signal_strengths(context: _ScoringContext, direction: str) -> dict[str, str]:
    return {
        str(group["key"]): str(group.get("strength", "strong"))
        for group in _direction_groups(context, direction)
    }


def _reason_strength_counts(context: _ScoringContext, direction: str) -> tuple[int, int]:
    config = context.directions[direction]
    prefix = f"{config['jd_reason_code']}."
    strengths = _signal_strengths(context, direction)
    strong = 0
    weak = 0
    for code in _jd_reasons(context, direction):
        strength = strengths.get(code.removeprefix(prefix), "strong")
        if strength == "weak":
            weak += 1
        else:
            strong += 1
    return strong, weak


def _threshold(rules: dict[str, Any], config: dict[str, Any], name: str) -> int:
    reference = config.get(f"{name}_ref")
    return int(_config_value(rules, str(reference))) if reference else int(config[name])


def _output(
    context: _ScoringContext,
    rule: dict[str, Any],
    reasons: list[MatchReason],
    *,
    band: str | None = None,
) -> MatchResult:
    return _result(
        context.rules,
        band or str(rule["band"]),  # type: ignore[arg-type]
        str(rule["direction"]),
        reasons,
    )


def _evaluate_rule(context: _ScoringContext, rule: dict[str, Any]) -> MatchResult | None:
    if not rule.get("enabled", True):
        return None
    rule_type = str(rule["type"])

    if rule_type == "hard_exclude_title":
        terms = _matched_terms(context.title, _config_value(context.rules, rule["terms_ref"]))
        if terms:
            return _output(
                context,
                rule,
                [MatchReason(rule["reason_code"], rule["reason_message"], terms, "title")],
            )
        return None

    if rule_type == "hard_exclude_company":
        flags = sorted(
            set(context.exclude_flags) & set(_config_value(context.rules, rule["flags_ref"]))
        )
        if flags or context.is_agency:
            return _output(
                context,
                rule,
                [
                    MatchReason(
                        rule["reason_code"],
                        rule["reason_message"],
                        flags or ["is_agency"],
                        "company",
                    )
                ],
            )
        return None

    if rule_type == "hard_exclude_location":
        allowed = any(
            _contains(context.city or "", item)
            for item in _config_value(context.rules, rule["allowed_cities_ref"])
        )
        remote = _matched_terms(
            " ".join(value for value in (context.city, context.title) if value),
            _config_value(context.rules, rule["remote_terms_ref"]),
        )
        if not allowed and not remote:
            return _output(
                context,
                rule,
                [
                    MatchReason(
                        rule["reason_code"],
                        rule["reason_message"],
                        [context.city] if context.city else [],
                        "city",
                    )
                ],
            )
        return None

    if rule_type == "conditional_body_exclude":
        title_match = _title_condition_match(context.title, context.rules, rule)
        if not title_match.terms:
            return None
        for paragraph in context.paragraphs:
            terms = _matched_terms(
                paragraph.text, _config_value(context.rules, rule["body_terms_ref"])
            )
            if terms:
                return _output(
                    context,
                    rule,
                    [
                        MatchReason(
                            rule["reason_code"],
                            rule["reason_message"],
                            terms,
                            paragraph.field,
                            paragraph.section,
                            paragraph.index,
                        )
                    ],
                )
        return None

    if rule_type == "title_terms":
        terms = _matched_terms(context.title, _config_value(context.rules, rule["terms_ref"]))
        exclude_ref = rule.get("exclude_terms_ref")
        if exclude_ref and _matched_terms(context.title, _config_value(context.rules, exclude_ref)):
            terms = []
        if terms:
            return _output(
                context,
                rule,
                [MatchReason(rule["reason_code"], rule["reason_message"], terms, "title")],
            )
        return None

    if rule_type == "title_cap":
        terms = _matched_terms(context.title, _config_value(context.rules, rule["title_terms_ref"]))
        exclude_ref = rule.get("exclude_title_terms_ref")
        if exclude_ref and _matched_terms(context.title, _config_value(context.rules, exclude_ref)):
            terms = []
        if not terms:
            return None
        title_direction = str(rule["exception_title_direction"])
        upper = _experience_upper_bound(context.experience)
        max_years = int(_config_value(context.rules, rule["exception_experience_max_ref"]))
        hands_on_hits: list[tuple[_Paragraph, list[str]]] = []
        for paragraph in context.responsibility_parts:
            hits = _matched_terms(
                paragraph.text,
                _config_value(context.rules, rule["exception_responsibility_terms_ref"]),
            )
            if hits:
                hands_on_hits.append((paragraph, hits))
        if (
            _title_reasons(context, title_direction)
            and upper is not None
            and upper <= max_years
            and hands_on_hits
        ):
            paragraph, hits = hands_on_hits[0]
            reasons = _title_reasons(context, title_direction) + [
                MatchReason(
                    rule["reason_code"],
                    rule["exception_title_reason_message"],
                    terms,
                    "title",
                ),
                MatchReason(
                    rule["exception_reason_code"],
                    rule["exception_reason_message"],
                    hits,
                    paragraph.field,
                    paragraph.section,
                    paragraph.index,
                ),
            ]
            return _result(
                context.rules,
                str(rule["exception_band"]),  # type: ignore[arg-type]
                str(rule["exception_direction"]),
                reasons,
            )
        evidence = _matched_terms(
            context.combined, _config_value(context.rules, rule["evidence_terms_ref"])
        )
        return _output(
            context,
            rule,
            [
                MatchReason(rule["reason_code"], rule["reason_message"], terms, "title"),
                MatchReason(
                    rule["evidence_reason_code"],
                    rule["evidence_reason_message"],
                    evidence,
                    "description",
                ),
            ],
        )

    if rule_type == "title_direction":
        direction = str(rule["direction"])
        reasons = _title_reasons(context, direction)
        if reasons:
            config = context.directions[direction]
            return _result(
                context.rules,
                str(config["target_band"]),  # type: ignore[arg-type]
                direction,
                reasons,
            )
        return None

    if rule_type == "title_direction_cap":
        title_direction = str(rule["title_direction"])
        reasons = _title_reasons(context, title_direction)
        terms = _matched_terms(context.title, _config_value(context.rules, rule["title_terms_ref"]))
        if reasons and terms:
            return _output(
                context,
                rule,
                reasons
                + [MatchReason(rule["reason_code"], rule["reason_message"], terms, "title")],
            )
        return None

    if rule_type == "title_signal_promotion":
        title_match = _title_condition_match(context.title, context.rules, rule)
        groups = _matching_groups(context.body, list(rule.get("signal_groups", [])))
        if title_match.terms and len(groups) >= int(rule["signal_min"]):
            reasons = [
                MatchReason(rule["reason_code"], rule["reason_message"], terms, "description")
                for _key, terms in groups
            ]
            band = str(rule["band"])
            max_band = rule.get("title_all_groups_max_band")
            if (
                title_match.grouped_only
                and max_band
                and int(context.rules["scores"][band]) > int(context.rules["scores"][str(max_band)])
            ):
                band = str(max_band)
            return _output(context, rule, reasons, band=band)
        return None

    if rule_type == "jd_direction":
        direction = str(rule["direction"])
        config = context.directions[direction]
        strong, _weak = _reason_strength_counts(context, direction)
        minimum = _threshold(context.rules, config, "jd_strong_min")
        if strong >= minimum:
            return _result(
                context.rules,
                str(config["target_band"]),  # type: ignore[arg-type]
                direction,
                list(_jd_reasons(context, direction).values()),
            )
        return None

    if rule_type == "jd_strength_fallback":
        direction = str(rule["direction"])
        strong, weak = _reason_strength_counts(context, direction)
        if strong >= int(rule["strong_min"]) and weak >= int(rule["weak_min"]):
            return _result(
                context.rules,
                str(rule["band"]),  # type: ignore[arg-type]
                direction,
                list(_jd_reasons(context, direction).values()),
            )
        return None

    if rule_type == "responsibility_paragraph_signal":
        direction = str(rule["direction"])
        signal_key = str(rule["signal_key"])
        matches: list[tuple[_Paragraph, list[str]]] = []
        for paragraph in context.responsibility_parts:
            groups = dict(_matching_groups(paragraph.text, _direction_groups(context, direction)))
            if groups.get(signal_key):
                matches.append((paragraph, groups[signal_key]))
        if len(matches) >= _threshold(context.rules, rule, "paragraph_min"):
            reasons = [
                MatchReason(
                    rule["reason_code"],
                    rule["reason_message"],
                    terms,
                    paragraph.field,
                    paragraph.section,
                    paragraph.index,
                )
                for paragraph, terms in matches
            ]
            return _output(context, rule, reasons)
        return None

    if rule_type == "fallback":
        reasons: list[MatchReason] = []
        for direction in context.directions:
            if context.directions[direction].get("signal_groups_ref"):
                reasons.extend(_jd_reasons(context, direction).values())
        unstructured_direction = str(rule["unstructured_direction"])
        unstructured_config = context.directions[unstructured_direction]
        expected_code = f"{unstructured_config['jd_reason_code']}.{rule['unstructured_signal_key']}"
        unstructured_reasons = _jd_reasons(context, unstructured_direction)
        if (
            not context.responsibility_parts
            and unstructured_reasons
            and set(unstructured_reasons) == {expected_code}
        ):
            reasons.append(
                MatchReason(
                    rule["unstructured_reason_code"],
                    rule["unstructured_reason_message"],
                    [],
                    "description",
                    "unstructured",
                )
            )
        reasons.append(
            MatchReason(
                rule["reason_code"],
                rule["reason_message"],
                [],
                "description",
            )
        )
        return _output(context, rule, reasons)

    raise ValueError(f"unsupported match rule type: {rule_type}")


def score_job(
    *,
    source: str | None = None,
    title: str,
    description: str | None,
    responsibilities: str | None,
    requirements: str | None,
    city: str | None,
    experience: str | None,
    exclude_flags: list[str] | None,
    is_agency: bool | None,
    rules: dict[str, Any] | None = None,
) -> MatchResult:
    active_rules = rules or load_match_rules()
    normalized_title = _normalize(title)
    paragraphs, responsibility_parts = _paragraphs(description, responsibilities, requirements)
    body = "\n".join(paragraph.text for paragraph in paragraphs)
    combined = "\n".join(value for value in (normalized_title, body) if value)
    context = _ScoringContext(
        rules=active_rules,
        title=normalized_title,
        paragraphs=paragraphs,
        responsibility_parts=responsibility_parts,
        body=body,
        combined=combined,
        city=city,
        experience=experience,
        exclude_flags=exclude_flags or [],
        is_agency=bool(is_agency),
        directions=_direction_configs(active_rules),
        title_reasons={},
        jd_reasons={},
    )
    for rule in active_rules["profile"]["rules"]:
        result = _evaluate_rule(context, rule)
        if result is not None:
            return result
    raise ValueError("match profile must contain a terminating rule")


def apply_match_score(job: Job, *, stage: str = "ingest") -> bool:
    try:
        result = score_job(
            source=job.source,
            title=job.title,
            description=job.description,
            responsibilities=job.responsibilities,
            requirements=job.requirements,
            city=job.city,
            experience=job.experience,
            exclude_flags=job.exclude_flags_json,
            is_agency=job.is_agency,
        )
        values = _stored_values(result)
    # Ingest must survive any local rule/configuration failure (D-083 ANSWER).
    except Exception:  # noqa: BLE001
        logger.error("match_score.failed", extra={"stage": stage, "count": 1})
        values = _empty_values()
    changed = any(getattr(job, key) != value for key, value in values.items())
    if changed:
        for key, value in values.items():
            setattr(job, key, value)
        job.match_scored_at = datetime.now(UTC)
    return changed


def _stored_values(result: MatchResult) -> dict[str, Any]:
    return {
        "match_band": result.band,
        "match_direction": result.direction,
        "match_score": result.score,
        "match_reasons_json": [asdict(reason) for reason in result.reasons],
        "match_rule_version": result.rule_version,
    }


def _empty_values() -> dict[str, Any]:
    return {
        "match_band": None,
        "match_direction": None,
        "match_score": None,
        "match_reasons_json": None,
        "match_rule_version": None,
    }


def recompute_match_scores(session: Session, *, apply: bool = False) -> dict[str, Any]:
    jobs = list(session.scalars(select(Job).order_by(Job.id)))
    distribution: Counter[str] = Counter()
    changed = 0
    failures = 0
    now = datetime.now(UTC)
    for job in jobs:
        try:
            values = _stored_values(
                score_job(
                    source=job.source,
                    title=job.title,
                    description=job.description,
                    responsibilities=job.responsibilities,
                    requirements=job.requirements,
                    city=job.city,
                    experience=job.experience,
                    exclude_flags=job.exclude_flags_json,
                    is_agency=job.is_agency,
                )
            )
        # Full recomputation reports malformed legacy rows and can clear stale results.
        except Exception:  # noqa: BLE001
            failures += 1
            values = _empty_values()
        distribution[str(values["match_band"] or "unscored")] += 1
        if any(getattr(job, key) != value for key, value in values.items()):
            changed += 1
            if apply:
                for key, value in values.items():
                    setattr(job, key, value)
                job.match_scored_at = now
    if apply:
        session.commit()
    else:
        session.rollback()
    logger.info(
        "match_score.recomputed",
        extra={"stage": "apply" if apply else "preview", "count": len(jobs)},
    )
    return {
        "action": "apply" if apply else "preview",
        "processed": len(jobs),
        "changed": changed,
        "failures": failures,
        "bandDistribution": dict(sorted(distribution.items())),
    }
