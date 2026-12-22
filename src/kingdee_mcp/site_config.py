"""Trusted site policy shared by the service and local administration tool."""
import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Site:
    origin: str
    issuer: str
    organization: str
    pilots: frozenset[str]


def _origin(value):
    if not isinstance(value, str) or not value.isascii() or any(c.isspace() for c in value):
        raise ValueError("Expected HTTPS origin")
    parsed = urlsplit(value)
    if not parsed.hostname or parsed.scheme != "https" or parsed.username is not None:
        raise ValueError("Expected HTTPS origin without userinfo")
    expected = "https://" + parsed.hostname
    if parsed.port:
        expected += ":" + str(parsed.port)
    if value != expected or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for c in parsed.hostname):
        raise ValueError("Expected canonical HTTPS origin without path")
    return value


def load_site(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    org = data["organization"]
    pilots = data.get("sandbox_accounts", [])
    if not isinstance(org, str) or not org.strip() or org != org.strip():
        raise ValueError("Invalid Casdoor organization")
    if not isinstance(pilots, list) or not all(isinstance(p, str) and p and p.strip() == p for p in pilots):
        raise ValueError("Invalid sandbox account list")
    return Site(_origin(data["origin"]), _origin(data["issuer"]), org, frozenset(pilots))


# Never infer a trusted origin from request headers. No pilot grants by default.
SITE_PATH = os.getenv("MCP_SITE_CONFIG")
SITE = load_site(Path(SITE_PATH)) if SITE_PATH else Site(
    "https://erp.example.com", "https://sso.example.com", "example-org", frozenset())
