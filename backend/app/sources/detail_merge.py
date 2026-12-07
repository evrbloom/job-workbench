from collections.abc import Callable

from sqlalchemy.orm import Session

from app.sources.liepin.detail_merge import normalize_detail_identity as normalize_liepin_detail
from app.sources.types import ParsedJob, SiteSource

DetailNormalizer = Callable[[Session, ParsedJob], ParsedJob]
_NORMALIZERS: dict[SiteSource, DetailNormalizer] = {"liepin": normalize_liepin_detail}


def normalize_detail_identity(session: Session, source: SiteSource, parsed: ParsedJob) -> ParsedJob:
    normalizer = _NORMALIZERS.get(source)
    return normalizer(session, parsed) if normalizer else parsed
