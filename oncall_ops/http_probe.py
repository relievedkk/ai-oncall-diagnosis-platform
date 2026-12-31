"""Small synchronous transport for operational HTTP checks."""

from urllib.parse import urlsplit
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
)

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def open_check(request: Request, timeout: float, *, local_only: bool = True):
    """Open one HTTP(S) request without ever following redirects.

    Local credentials must never travel through a machine-wide proxy. Remote
    probes can still use the configured proxy. Build only the required handler
    so a plain HTTP check never loads the OS certificate store. HTTPS uses
    Python's default certificate and hostname verification.
    """
    parsed = urlsplit(request.full_url)
    local = parsed.hostname in LOCAL_HOSTS
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (local_only and not local)
    ):
        raise ValueError("Invalid operational HTTP endpoint")
    opener = OpenerDirector()
    if not local:
        opener.add_handler(ProxyHandler())
    opener.add_handler(HTTPSHandler() if parsed.scheme == "https" else HTTPHandler())
    # 3xx responses take the same HTTPError path as other non-2xx responses.
    opener.add_handler(HTTPDefaultErrorHandler())
    opener.add_handler(HTTPErrorProcessor())
    return opener.open(request, timeout=timeout)
