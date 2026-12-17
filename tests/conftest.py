import os
import re
import tempfile

# Set before fediwiki is imported anywhere.
_tmp = tempfile.mkdtemp(prefix="fediwiki-test-")
os.environ.update({
    "FEDIWIKI_CONFIG": os.path.join(_tmp, "none.toml"),
    "FEDIWIKI_DB": os.path.join(_tmp, "test.db"),
    "FEDIWIKI_BASE_URL": "http://testserver",
    "FEDIWIKI_SECRET": "test-secret",
    "FEDIWIKI_DELIVERY": "0",
    "FEDIWIKI_CAPTCHA": "0",
    "FEDIWIKI_GUEST_PAGES_PER_MINUTE": "0",
    "FEDIWIKI_SUBWIKIS_PER_DAY": "100",
})

import pytest  # noqa: E402


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf token in page"
    return m.group(1)


@pytest.fixture(autouse=True)
def _reset_limits():
    from fediwiki import ratelimit
    for limiter in vars(ratelimit).values():
        if isinstance(limiter, ratelimit.Limiter):
            limiter.clear()


@pytest.fixture
def make_client():
    from fastapi.testclient import TestClient
    from fediwiki.app import app
    clients = []

    def factory():
        c = TestClient(app, follow_redirects=False)
        c.__enter__()
        clients.append(c)
        return c
    yield factory
    for c in clients:
        c.__exit__(None, None, None)
