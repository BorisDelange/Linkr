"""Certificate trust for the HTTPS Linkr opens to git forges (LFS, forge APIs)."""

import ssl
import sys
from functools import cache


@cache
def forge_verify() -> ssl.SSLContext | bool:
    """The `verify` every httpx client talking to a git forge passes.

    On Windows, the system certificate store, through truststore: a hospital
    network inspects TLS with its own CA, which the store carries and certifi's
    bundle does not, so every LFS download failed there while git itself (schannel)
    cloned fine. Elsewhere httpx's own default, unchanged. Never disables
    verification."""
    if sys.platform != "win32":
        return True
    import truststore

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
