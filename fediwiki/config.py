"""Settings, read once at start from config.toml (see config.example.toml).

Each can also be given as an environment variable, FEDIWIKI_<KEY>, which wins over the file.
FEDIWIKI_CONFIG points at a different file.
"""

from __future__ import annotations

import os
import re
import secrets
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CONFIG_PATH = Path(os.environ.get("FEDIWIKI_CONFIG", "config.toml"))

DEFAULTS: dict[str, Any] = {
    # the site
    "name": "Fediwiki",
    "main_wiki": "",              # a subwiki here to show on the front page
    "contact": "",                # an address for reports and takedown requests
    "open_signups": True,
    "captcha": True,
    # limits
    "subwiki_creation": "members",   # or "admins"
    "subwikis_per_day": 3,
    "adoption_days": 90,          # days without any of a subwiki's moderators before others can offer to run it
    "newcomer_edits": 3,          # accepted edits to a subwiki before someone is trusted there
    "edits_per_10_minutes": 30,
    "guest_pages_per_minute": 60,   # for each network that isn't logged in; 0: any number
    "max_page_kb": 500,
    "upload_max_mb": 5,
    "restore_max_mb": 200,
    # the server
    "base_url": "http://localhost:8000",
    "host": "127.0.0.1",
    "port": 8000,
    "db": "fediwiki.db",
    "secret": "",
    "proxy_headers": False,
    "wiki_subdomains": False,     # each subwiki also at its own address, like philosophy.example.org
    "allow_private": False,       # federate with http:// and private addresses (testing only)
    "delivery": True,             # run the background worker
    "retry_base": 30.0,           # seconds before the first delivery retry
    "resend_after": 3600.0,       # seconds without an answer before an edit is sent again
}


def _parse(key: str, value: Any, default: Any) -> Any:
    try:
        if isinstance(default, bool):
            if isinstance(value, str):
                low = value.strip().lower()
                if low not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                    raise ValueError
                return low in ("1", "true", "yes", "on")
            if not isinstance(value, (bool, int)):
                raise ValueError
            return bool(value)
        if isinstance(default, (int, float)):
            number = type(default)(value)
            if number < 0:
                raise ValueError
            return number
    except (TypeError, ValueError):
        raise SystemExit(f"fediwiki: {key} has a value it can't use: {value!r}") from None
    text = str(value).strip()
    if key == "base_url":
        text = text.rstrip("/")
        if not re.fullmatch(r"https?://[^/\s]+", text):
            raise SystemExit("fediwiki: base_url must be an address like https://wiki.example.com")
    if key == "subwiki_creation" and text not in ("members", "admins"):
        raise SystemExit('fediwiki: subwiki_creation must be "members" or "admins"')
    return text


class Settings:
    name: str
    main_wiki: str
    contact: str
    open_signups: bool
    captcha: bool
    subwiki_creation: str
    subwikis_per_day: int
    adoption_days: int
    newcomer_edits: int
    edits_per_10_minutes: int
    guest_pages_per_minute: int
    max_page_kb: int
    upload_max_mb: int
    restore_max_mb: int
    base_url: str
    host: str
    port: int
    db: str
    secret: str
    proxy_headers: bool
    wiki_subdomains: bool
    allow_private: bool
    delivery: bool
    retry_base: float
    resend_after: float

    def __init__(self) -> None:
        try:
            with CONFIG_PATH.open("rb") as f:
                file = tomllib.load(f)
        except FileNotFoundError:
            file = {}
        except tomllib.TOMLDecodeError as e:
            raise SystemExit(f"fediwiki: cannot read {CONFIG_PATH}: {e}") from None
        unknown = set(file) - set(DEFAULTS)
        if unknown:
            raise SystemExit(f"fediwiki: {CONFIG_PATH} has settings it doesn't know: {', '.join(sorted(unknown))}")
        for key, default in DEFAULTS.items():
            raw = os.environ.get("FEDIWIKI_" + key.upper()) or file.get(key, default)
            setattr(self, key, _parse(key, raw, default))
        self.secret_is_random = not self.secret
        if not self.secret:
            self.secret = secrets.token_hex(32)

    @property
    def domain(self) -> str:
        """The part of addresses after the @, with the port if it isn't the usual one."""
        return urlsplit(self.base_url).netloc.lower()

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def max_source_bytes(self) -> int:
        return self.max_page_kb * 1000


settings = Settings()
