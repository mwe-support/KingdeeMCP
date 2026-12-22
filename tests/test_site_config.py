import json

import pytest

from kingdee_mcp.site_config import load_site


def policy(tmp_path, **overrides):
    settings = {"origin": "https://example.test", "issuer": "https://issuer.test",
                "organization": "org", **overrides}
    path = tmp_path / "site.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    return load_site(path)


def test_no_implicit_pilot(tmp_path):
    assert not policy(tmp_path).pilots
    assert policy(tmp_path, sandbox_accounts=["test-user"]).pilots == {"test-user"}
    assert policy(tmp_path, origin="https://example.test:8443").origin == "https://example.test:8443"


@pytest.mark.parametrize("invalid", [
    {"issuer":"http://test.example"}, {"origin":"https://example.test/path"},
    {"origin":"https://example.test?query=1"}, {"origin":"https://user@example.test"},
    {"organization":""}, {"sandbox_accounts":"all"}, {"sandbox_accounts":[""]},
])
def test_invalid_policy(tmp_path, invalid):
    with pytest.raises(ValueError):
        policy(tmp_path, **invalid)
