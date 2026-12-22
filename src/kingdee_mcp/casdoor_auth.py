"""Casdoor resource server. Never pass the caller's access token to ERP."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import jwt

from .auth import AuthError, OperatorContext
from .light_tools import ToolDefinition
from .site_config import SITE

WHOAMI = "kingdee_whoami"


async def whoami(args: dict, context: OperatorContext) -> dict:
    return {"authenticated": True, "operator": context.operator,
            "account_url": SITE.origin + "/mcp/account",
            "kingdee_bound": bool(context.kingdee_username),
            "data_center": context.center_id or None,
            "access": "write" if "write" in context.allowed_tools else
                      "read" if context.kingdee_username else "identity-only"}


IDENTITY = ToolDefinition(WHOAMI, "Show authenticated identity and ERP binding status.",
                          {"type": "object", "properties": {}, "additionalProperties": False}, whoami)


class CasdoorAuth:
    def __init__(self, issuer: str, resource: str, client_id: str, bindings: str):
        origin = urlsplit(issuer)
        target = urlsplit(resource)
        if (origin.scheme != "https" or not origin.netloc or origin.path or
                origin.query or origin.fragment or origin.username or not client_id or
                not target.hostname or target.username or target.query or target.fragment or
                (target.scheme != "https" and not (
                    target.scheme == "http" and target.hostname == "127.0.0.1"))):
            raise ValueError("Invalid Casdoor issuer, client or MCP resource")
        self.issuer, self.resource, self.client_id = issuer, resource, client_id
        self.bindings = Path(bindings)
        self.store = None
        self.centers = None
        self.metadata_path = "/.well-known/oauth-protected-resource" + target.path
        self.metadata_url = f"{target.scheme}://{target.netloc}{self.metadata_path}"
        self.keys = {}
        self.expires = self.retry = 0.0
        self.lock = threading.Lock()

    def metadata(self):
        return {"resource": self.resource, "authorization_servers": [self.resource if self.store else self.issuer],
                "bearer_methods_supported": ["header"], "scopes_supported": ["openid"]}

    def _key(self, kid):
        if not isinstance(kid, str) or not kid or len(kid) > 256:
            raise AuthError("Invalid signing key")
        with self.lock:
            now = time.monotonic()
            if self.expires <= now or kid not in self.keys:
                if now < self.retry:
                    raise AuthError("Signing key unavailable")
                self.retry = now + 15
                response = httpx.get(self.issuer + "/.well-known/jwks", timeout=5,
                                     trust_env=False, follow_redirects=False)
                response.raise_for_status()
                self.keys = {k["kid"]: jwt.PyJWK.from_dict(k).key for k in response.json()["keys"]
                             if k.get("kty") == "RSA" and k.get("alg") == "RS256"
                             and k.get("use") == "sig" and k.get("kid")}
                self.expires = now + 300
            return self.keys[kid]

    def authenticate(self, header: str) -> OperatorContext:
        try:
            scheme, _, token = header.partition(" ")
            if scheme.lower() != "bearer" or not token or len(token) > 32768:
                raise AuthError("Missing access token")
            head = jwt.get_unverified_header(token)
            if head.get("alg") != "RS256":
                raise AuthError("Unexpected signing algorithm")
            claims = jwt.decode(token, self._key(head.get("kid")), algorithms=["RS256"],
                                issuer=self.issuer, audience=self.resource,
                                options={"require": ["sub", "iss", "aud", "iat", "exp", "azp", "tokenType"]})
            sub = claims["sub"]
            if (not isinstance(sub, str) or not sub.strip() or len(sub) > 128 or
                    claims["tokenType"] != "access-token" or claims["azp"] != self.client_id or
                    claims["aud"] not in (self.resource, [self.resource]) or
                    claims.get("owner") != SITE.organization or claims.get("isForbidden") or claims.get("isDeleted")):
                raise AuthError("Invalid Casdoor principal")
            if self.centers:
                return self.centers.store.select(sub)
            # Single-center compatibility when no registry is configured.
            records = json.loads(self.bindings.read_text(encoding="utf-8"))
            tools = {WHOAMI}
            username = ""
            uid = 0
            if sub in records:
                record = records[sub]
                if record.get("enabled") is not True:
                    raise AuthError("Binding disabled")
                username = record["kingdee_username"]
                if not isinstance(username, str) or not username.strip() or record.get("role") != "read":
                    raise AuthError("Invalid binding")
                tools.add("read")
            elif self.store and (binding := self.store.lookup(sub)):
                username, uid = binding
                if not username or uid <= 0:
                    raise AuthError("Invalid stored binding")
                tools.add("read")
            return OperatorContext(sub, username, frozenset(tools), expected_user_id=uid)
        except (ValueError, KeyError, TypeError, AttributeError, OSError, jwt.PyJWTError,
                httpx.HTTPError, AuthError) as exc:
            raise AuthError("Casdoor access token or binding rejected") from exc
