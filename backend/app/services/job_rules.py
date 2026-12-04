from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config_bundle import config_bundle
from app.models.job import Company, Job


@dataclass(frozen=True)
class RuleResult:
    flags: list[str]
    evidence: dict[str, list[dict[str, str]]]
    rule_version: str


def _path() -> Path:
    return config_bundle().config_dir / "rules.toml"


@lru_cache(maxsize=1)
def load_rules() -> dict[str, Any]:
    return deepcopy(config_bundle().company_rules)


def _contains(text: str, term: str) -> bool:
    return term.casefold() in text.casefold()


def _word(text: str, term: str) -> bool:
    return (
        re.search(rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])", text, re.IGNORECASE)
        is not None
    )


def _title_phrase(text: str, phrase: str) -> bool:
    compact_text = re.sub(r"[\s\-_–—]+", "", unicodedata.normalize("NFKC", text)).casefold()
    compact_phrase = re.sub(r"[\s\-_–—]+", "", unicodedata.normalize("NFKC", phrase)).casefold()
    if compact_phrase.startswith("od"):
        return re.search(rf"(?<![a-z0-9_]){re.escape(compact_phrase)}", compact_text) is not None
    return compact_phrase in compact_text


def classify_job(
    *, company_names: Iterable[str | None], title: str | None = None, body: str | None
) -> RuleResult:
    rules = load_rules()
    names = [name.strip() for name in company_names if name and name.strip()]
    job_title = title or ""
    content = body or ""
    evidence: dict[str, list[dict[str, str]]] = {}

    for flag in ("outsourcing", "staffing_agency", "outsourcing_suspect"):
        section = rules.get(flag, {})
        scannable_title = job_title
        for phrase in section.get("title_ignore_phrases", []):
            scannable_title = re.sub(re.escape(phrase), "", scannable_title, flags=re.IGNORECASE)
        for term in section.get("company_terms", []):
            if any(_contains(name, term) for name in names):
                evidence.setdefault(flag, []).append({"term": term, "source": "company"})
        for term in section.get("title_terms", []):
            if _contains(scannable_title, term):
                evidence.setdefault(flag, []).append({"term": term, "source": "title"})
        for phrase in section.get("title_phrases", []):
            if _title_phrase(scannable_title, phrase):
                evidence.setdefault(flag, []).append({"term": phrase, "source": "title"})
        for term in section.get("body_terms", []):
            if _contains(content, term):
                evidence.setdefault(flag, []).append({"term": term, "source": "body"})
        for term in section.get("body_ascii_words", []):
            if _word(content, term):
                evidence.setdefault(flag, []).append({"term": term, "source": "body"})

    return RuleResult(
        flags=sorted(evidence),
        evidence=evidence,
        rule_version=str(rules["rule_version"]),
    )


def apply_job_rules(job: Job, company: Company | None = None) -> bool:
    result = classify_job(
        company_names=(
            job.company,
            company.name if company else None,
            company.brand_name if company else None,
        ),
        title=job.title,
        body="\n".join(
            value for value in (job.description, job.responsibilities, job.requirements) if value
        ),
    )
    changed = (
        job.exclude_flags_json != result.flags
        or job.flag_evidence_json != result.evidence
        or job.rule_version != result.rule_version
    )
    job.exclude_flags_json = result.flags
    job.flag_evidence_json = result.evidence
    job.rule_version = result.rule_version
    return changed


def reclassify_jobs(session: Session) -> dict[str, int]:
    changed = 0
    jobs = list(session.scalars(select(Job)))
    companies = {
        company.id: company
        for company in session.scalars(
            select(Company).where(
                Company.id.in_({job.company_id for job in jobs if job.company_id})
            )
        )
    }
    for job in jobs:
        if apply_job_rules(job, companies.get(job.company_id)):
            changed += 1
    session.commit()
    return {"processed": len(jobs), "changed": changed}
