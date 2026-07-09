"""Human-facing booking reference codes.

Codes are derived from a UUID so they are unique under concurrent issuance
and across process restarts (the database outlives the process, so a
restart-reset counter would repeat codes already stored).
"""
import uuid


def next_reference_code() -> str:
    return f"CW-{uuid.uuid4().hex.upper()}"
