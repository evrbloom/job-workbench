"""Current execution identity CHECK; numbered migrations keep independent frozen DDL."""

STANDALONE_CLAIM_KIND_CHECK = (
    "(kind = 'standalone_jd' AND candidate_policy IS NOT NULL AND (candidate_policy = 'site_standalone_v2' OR "
    "(candidate_policy = 'boss_standalone_v2' AND site = 'boss'))) OR "
    "(kind = 'flow_start_intent' AND candidate_policy IS NULL)"
)
