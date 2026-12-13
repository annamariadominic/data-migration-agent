"""The generic profiler: pure Python, on the contract's paths and the design sample (T11)."""

from dma.profile.models import (
    CandidateKey,
    Embedded,
    PathProfile,
    PatternCount,
    Profile,
    SampleProfile,
    ScalarEncoding,
    ValueCount,
)
from dma.profile.profiler import (
    PROFILER_VERSION,
    VALIDATION_EDGE_CASES,
    ContractPath,
    design_sample,
    pattern_of,
    profile_id,
    profile_records,
    scalar_encoding,
    validation_sample,
)

__all__ = [
    "PROFILER_VERSION",
    "VALIDATION_EDGE_CASES",
    "CandidateKey",
    "ContractPath",
    "Embedded",
    "PathProfile",
    "PatternCount",
    "Profile",
    "SampleProfile",
    "ScalarEncoding",
    "ValueCount",
    "design_sample",
    "pattern_of",
    "profile_id",
    "profile_records",
    "scalar_encoding",
    "validation_sample",
]
