"""TLS settings for outbound HTTPS (webhook sink, OpenSky fetcher).

Corporate networks often inspect TLS with their own root CA, which the OS trusts but
Python's bundled ``certifi`` CAs do not ("self-signed certificate in certificate chain").
We therefore verify against the operating-system trust store via ``truststore`` - the same
approach pip uses - unless an explicit CA bundle is configured.
"""

from __future__ import annotations

import os
import ssl
from functools import lru_cache


@lru_cache(maxsize=1)
def outbound_ssl_context() -> ssl.SSLContext:
    """CA bundle from ``SIM_CA_BUNDLE`` / ``SSL_CERT_FILE`` if set, else the OS trust store."""
    cafile = os.getenv("SIM_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
    if cafile:
        return ssl.create_default_context(cafile=cafile)
    try:
        import truststore
    except ImportError:  # pragma: no cover - truststore is a declared dependency
        return ssl.create_default_context()
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
