"""Token ``type`` values issued by EmpowerX Node (HS256 access JWTs)."""

from __future__ import annotations

ADMIN_ACCESS_TOKEN_TYPE = "admin_access"

# User-triggered DICOM submit (POST /radiology/dicom/analyze)
# and findings poll (GET /radiology/findings/{id}) — facility-scoped JWTs.
ANALYZE_ALLOWED_TOKEN_TYPES: frozenset[str] = frozenset(
    {
        "technician_access",
        "facility_access",
    }
)

FINDINGS_POLL_ALLOWED_TOKEN_TYPES: frozenset[str] = ANALYZE_ALLOWED_TOKEN_TYPES

# GET /radiology/llm-settings — Hub UI + Super Admin
LLM_SETTINGS_READ_TOKEN_TYPES: frozenset[str] = frozenset(
    {
        "technician_access",
        "facility_access",
        ADMIN_ACCESS_TOKEN_TYPE,
    }
)

# PUT /radiology/llm-settings — Super Admin only
LLM_SETTINGS_WRITE_TOKEN_TYPES: frozenset[str] = frozenset(
    {
        ADMIN_ACCESS_TOKEN_TYPE,
    }
)

# Any access JWT Node might forward (verify when Authorization is present)
ALL_ACCESS_TOKEN_TYPES: frozenset[str] = frozenset(
    {
        "technician_access",
        "facility_access",
        "specialist_access",
        ADMIN_ACCESS_TOKEN_TYPE,
        "access",  # legacy
    }
)
