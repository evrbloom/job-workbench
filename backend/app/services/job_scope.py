from __future__ import annotations

from app.models.job import Job
from app.services.scope import scope_service

JOB_DESCRIPTION_MIN_LENGTH = 20


def has_job_description(job: Job) -> bool:
    if hasattr(job, "usable_detail"):
        return bool(job.usable_detail)
    return bool(job.description and len(job.description.strip()) >= JOB_DESCRIPTION_MIN_LENGTH)


def has_preferred_location(job: Job) -> bool:
    """Return whether a job is in Xi'an or explicitly supports remote work."""

    return scope_service.is_allowed_location(job)


def is_non_agency_job(job: Job) -> bool:
    """Apply the shared outsourcing/headhunter exclusion used by JD automation."""

    return scope_service.is_non_agency(job)
