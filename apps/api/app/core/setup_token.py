"""The optional proof that whoever creates the first administrator was told to.

Before any account exists, the setup page answers anyone who reaches it. A deployment
where others can reach it first sets LINKR_SETUP_TOKEN, which that page then asks for.
"""

import secrets

from app.config import settings


def _configured() -> str:
    return settings.setup_token.strip()


def required() -> bool:
    return bool(_configured())


def matches(candidate: str | None) -> bool:
    """True when no token is configured: there is nothing to prove."""
    if not required():
        return True
    return secrets.compare_digest((candidate or "").strip().encode("utf-8", "surrogatepass"), _configured().encode())
