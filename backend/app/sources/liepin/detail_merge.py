from dataclasses import replace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import Job
from app.sources.liepin.urls import list_id_from_detail_url
from app.sources.types import ParsedJob


def normalize_detail_identity(session: Session, parsed: ParsedJob) -> ParsedJob:
    if parsed.values.get("capture_method") != "dom":
        return parsed
    list_source_id = list_id_from_detail_url(parsed.values.get("canonical_url"))
    if not list_source_id or list_source_id == parsed.source_job_id:
        return parsed
    list_job = session.scalar(
        select(Job).where(Job.source == "liepin", Job.source_job_id == list_source_id)
    )
    return replace(parsed, source_job_id=list_source_id) if list_job is not None else parsed
