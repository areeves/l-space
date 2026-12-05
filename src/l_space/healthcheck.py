"""``python -m l_space.healthcheck``: exit 0 if this container's app answers ``/health``.

The runtime image has no curl, and the app refuses any ``Host`` it was not configured for
(``L_SPACE_ALLOWED_HOSTS``), so the check sends a Host the app accepts rather than ``127.0.0.1``.
"""

import sys
import urllib.error
import urllib.request

from l_space.core.settings import Settings

PORT = 8000


def host_header(settings: Settings) -> str:
    """A ``Host`` the app's allowed-hosts list accepts (any, when the list is empty)."""
    if not settings.allowed_hosts:
        return "localhost"
    host = settings.allowed_hosts[0]
    # "*.example.com" matches a subdomain only; "*" would be a wildcard for everything.
    return "health" + host[1:] if host.startswith("*.") else "localhost" if host == "*" else host


def check(settings: Settings, port: int = PORT, timeout: float = 3.0) -> bool:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/health", headers={"Host": host_header(settings)}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def main() -> None:
    sys.exit(0 if check(Settings()) else 1)


if __name__ == "__main__":
    main()
