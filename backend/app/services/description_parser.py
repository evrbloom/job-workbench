from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

RESPONSIBILITY_HEADINGS = (
    "职位描述",
    "岗位描述",
    "工作描述",
    "工作职责",
    "岗位职责",
    "职位职责",
    "工作内容",
    "职责描述",
    "Job Description",
    "Responsibilities",
    "Duties",
)

REQUIREMENT_HEADINGS = (
    "职位要求",
    "岗位要求",
    "任职要求",
    "任职资格",
    "任职条件",
    "资格要求",
    "基本要求",
    "加分项",
    "Minimum qualifications",
    "Preferred qualifications",
    "Qualifications",
    "Requirements",
)

_RESPONSIBILITY_PATTERN = "|".join(
    re.escape(value) for value in sorted(RESPONSIBILITY_HEADINGS, key=len, reverse=True)
)
_REQUIREMENT_PATTERN = "|".join(
    re.escape(value) for value in sorted(REQUIREMENT_HEADINGS, key=len, reverse=True)
)
_HEADING_PATTERN = re.compile(
    rf"(?P<responsibility>{_RESPONSIBILITY_PATTERN})\s*[:：]?|"
    rf"(?P<requirement>{_REQUIREMENT_PATTERN})\s*[:：]?",
    flags=re.IGNORECASE,
)
_BOSS_WATERMARK_PATTERN = re.compile(r"(?:来自)?BOSS直聘|kanzhun", flags=re.IGNORECASE)


@dataclass(frozen=True)
class ParsedDescription:
    description: str
    responsibilities: str | None
    requirements: str | None


def clean_description(value: str) -> str:
    cleaned = unicodedata.normalize("NFKC", value)
    cleaned = _BOSS_WATERMARK_PATTERN.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"[\t\f\v\u00a0 ]+", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _join_sections(sections: list[str]) -> str | None:
    values = [section.strip() for section in sections if section.strip()]
    return "\n\n".join(values) or None


def split_job_description(value: str | None) -> ParsedDescription | None:
    if not value:
        return None

    description = clean_description(value)
    matches = list(_HEADING_PATTERN.finditer(description))
    if not matches:
        return ParsedDescription(description, None, None)

    responsibilities: list[str] = []
    requirements: list[str] = []
    prefix = description[: matches[0].start()].strip(" :：\n")
    if prefix:
        responsibilities.append(prefix)

    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(description)
        body = description[match.end() : end].strip(" :：\n")
        if not body:
            continue
        if match.group("responsibility"):
            responsibilities.append(body)
        else:
            heading = match.group("requirement") or ""
            if re.search(r"加分项|Preferred qualifications", heading, flags=re.IGNORECASE):
                body = f"{heading}:\n{body}"
            requirements.append(body)

    return ParsedDescription(
        description=description,
        responsibilities=_join_sections(responsibilities),
        requirements=_join_sections(requirements),
    )
