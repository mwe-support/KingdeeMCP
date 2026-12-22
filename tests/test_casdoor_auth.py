import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from kingdee_mcp.auth import AuthError
from kingdee_mcp.casdoor_auth import CasdoorAuth, WHOAMI


@pytest.fixture
def auth(tmp_path):
    path = tmp_path / "bindings.json"
    path.write_text("{}")
    verifier = CasdoorAuth("https://issuer.test", "https://example.test/mcp", "client", str(path))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier.keys = {"test": key.public_key()}
    verifier.expires = time.monotonic() + 120

    def header(**changes):
        now = int(time.time())
        claims = dict(iss=verifier.issuer, sub="employee", azp="client", aud=[verifier.resource],
                      owner="example-org", tokenType="access-token", iat=now, exp=now + 300)
        claims.update(changes)
        return "Bearer " + jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"})

    return verifier, header


@pytest.mark.parametrize("change", [
    {"iss": "https://elsewhere.test"}, {"azp": "production"}, {"aud": "another-service"},
    {"exp": 1}, {"tokenType": "id-token"}, {"tokenType": "refresh-token"},
    {"owner": "built-in"}, {"isForbidden": True}, {"sub": ""},
])
def test_wrong_identity_rejected(auth, change):
    verifier, header = auth
    with pytest.raises(AuthError):
        verifier.authenticate(header(**change))


def test_identity_and_explicit_binding(auth):
    verifier, header = auth
    bearer = header(kingdee_username="admin", role="write")
    ctx = verifier.authenticate(bearer)
    assert ctx.allowed_tools == {WHOAMI} and not ctx.kingdee_username
    verifier.bindings.write_text(json.dumps({
        "employee": {"enabled": True, "kingdee_username": "reader", "role": "read"}}))
    ctx = verifier.authenticate(bearer)
    assert ctx.kingdee_username == "reader" and ctx.allowed_tools == {WHOAMI, "read"}
    verifier.bindings.write_text('{"employee":{"enabled":false}}')
    with pytest.raises(AuthError):
        verifier.authenticate(bearer)


def test_invalid_signature(auth):
    verifier, header = auth
    verifier.keys["test"] = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    with pytest.raises(AuthError):
        verifier.authenticate(header())


def test_directory_denies_unexpired_tokens_and_cached_context(auth, monkeypatch, tmp_path):
    import hashlib
    from types import SimpleNamespace
    from kingdee_mcp.centers import CenterBindings
    verifier, header = auth
    center = SimpleNamespace(config=SimpleNamespace(acct_id="prod"), self_binding=True,
                             environment="production", ceiling="write", name="Prod")
    db = CenterBindings(tmp_path/"staff.db",verifier.issuer,{"production":center})
    verifier.centers = SimpleNamespace(store=db)
    db.add("employee","shared-user",12)
    db.add("colleague","shared-user",12)
    deny = tmp_path/"revoked.json"
    deny.write_text("{}")
    monkeypatch.setenv("MCP_DIRECTORY_REVOCATIONS",str(deny))
    token = header()
    old = verifier.authenticate(token)
    assert "write" in old.allowed_tools
    deny.write_text(json.dumps({hashlib.sha256(b"employee").hexdigest():1}))
    with pytest.raises(AuthError):
        verifier.authenticate(token)
    with pytest.raises(AuthError):
        db.check(old)
    with pytest.raises(AuthError):
        db.visible("employee")
    with pytest.raises(AuthError):
        db.update_account("employee","production","rebind",1,"x",22)
    assert verifier.authenticate(header(sub="colleague")).expected_user_id == 12
    deny.unlink()
    with pytest.raises(AuthError):
        verifier.authenticate(header(sub="colleague"))


def test_codex_discovery_precedes_get_rejection(monkeypatch, tmp_path):
    import threading
    import httpx
    from kingdee_mcp.mcp_lite import KingdeeLiteApplication, create_http_server

    base = "https://erp.example.com/mcp"
    for key, value in {
        "MCP_AUTH_MODE": "casdoor", "MCP_AUTH_ISSUER_URL": "https://issuer.test",
        "MCP_RESOURCE_SERVER_URL": base, "MCP_OAUTH_CLIENT_ID": "test",
        "MCP_OAUTH_BINDINGS": str(tmp_path / "bindings.json"),
        "MCP_BINDING_DB": str(tmp_path / "test.sqlite3"),
    }.items():
        monkeypatch.setenv(key, value)
    app = KingdeeLiteApplication()
    server = create_http_server("127.0.0.1", 0, app)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
            for method in ("GET", "POST"):
                r = client.request(method, "/mcp")
                assert r.status_code == 401
                assert base + "/resource-metadata" in r.headers["WWW-Authenticate"]
            for path in ("/mcp/resource-metadata", "/mcp/.well-known/oauth-protected-resource"):
                assert client.get(path).json()["resource"] == base
            r = client.get("/mcp/bind")
            assert r.status_code == 303 and "code_challenge_method=S256" in r.headers["location"]
            assert r.headers["referrer-policy"] == "no-referrer"
            assert "form-action 'self' http://127.0.0.1:18321/callback;" in r.headers["content-security-policy"]
            discovery = client.get("/mcp/.well-known/openid-configuration").json()
            assert discovery["issuer"] == base
            assert discovery["authorization_endpoint"] == base + "/oauth/authorize"
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
        app.close()
