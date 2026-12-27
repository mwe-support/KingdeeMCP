"""Local administrator interface. Never expose this as an MCP tool."""
import argparse
import json
import os
import sqlite3
from . import ha_store
import httpx
from pathlib import Path

from .centers import CenterBindings, load_centers
from .auth import AuthError
from .kingdee_client import KingdeeWebAPIClient
from .kingdee_session import account_matches
from .site_config import SITE


def pilot(store, subject, name):
    cfg = store.centers["sandbox"].config
    if name:
        try:
            res = httpx.post(KingdeeWebAPIClient(cfg).url("login"),
                             json={"parameters":[cfg.acct_id,name,cfg.app_id,cfg.app_secret,cfg.lcid]},
                             timeout=10, trust_env=False, follow_redirects=False)
            res.raise_for_status()
            data = res.json()
            identity = data["Context"]
            uid = int(identity["UserId"])
            if (data.get("LoginResultType") != 1 or uid <= 0 or
                    not account_matches(identity, cfg.acct_id, required=True)):
                raise ValueError()
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("sandbox authorization not verified") from None
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if name:
            if db.execute("SELECT 1 FROM test_grants WHERE issuer=? AND center_id=? AND (username=? OR uid=? OR subject=?)",
                          (store.issuer,"sandbox",name,uid,subject)).fetchone():
                raise ValueError("pilot account already assigned")
            db.execute("INSERT INTO test_grants VALUES(?,?,?,?,?,?)",
                       (store.issuer,subject,"sandbox",cfg.acct_id,name,uid))
        else:
            db.execute("DELETE FROM test_grants WHERE issuer=? AND subject=? AND center_id=?",
                       (store.issuer,subject,"sandbox"))
            db.execute("""UPDATE bindings SET enabled=0,binding_version=binding_version+1
                        WHERE issuer=? AND subject=? AND center_id=?""",(store.issuer,subject,"sandbox"))


def main():
    parser = argparse.ArgumentParser(description="Manage per-employee Kingdee MCP bindings")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    grant = commands.add_parser("pilot")
    grant.add_argument("--subject", required=True)
    grant.add_argument("--account", required=True, choices=[*sorted(SITE.pilots), "revoke"])
    default = commands.add_parser("default")
    default.add_argument("--subject", required=True)
    default.add_argument("--center", required=True)
    edit = commands.add_parser("set")
    edit.add_argument("--subject", required=True)
    edit.add_argument("--center", required=True)
    edit.add_argument("--version", type=int, required=True)
    edit.add_argument("--role", choices=["read", "write", "disabled"], required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("requires a local system administrator")
    os.umask(0o077)
    root = Path("/etc/kingdee-mcp-new")
    db = Path("/var/lib/kingdee-mcp-new/bindings.sqlite3")
    issuer = SITE.issuer
    with (ha_store.connect() if ha_store.enabled() else sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as conn:
        if not ha_store.enabled() and conn.execute("PRAGMA user_version").fetchone()[0] != 2:
            parser.error("start the P2 service before using this command")
        if args.action == "list":
            if not ha_store.enabled(): conn.row_factory = sqlite3.Row
            for row in conn.execute("""SELECT subject,center_id,username,profile,enabled,binding_version
                                       FROM bindings WHERE issuer=? ORDER BY center_id,subject""", (issuer,)):
                print(json.dumps(dict(row), ensure_ascii=False))
            return
    centers = load_centers(root / "centers.json", root / "centers")
    store = CenterBindings(db, issuer, centers)
    try:
        if args.action == "pilot":
            pilot(store, args.subject, None if args.account=="revoke" else args.account)
            print("Updated sandbox access; user must verify credentials before binding.")
            return
        if args.action == "default":
            store.set_default(args.subject, args.center)
            print(json.dumps({"default_center":args.center}))
            return
        version = store.change_role(args.subject, args.center, args.role, args.version)
    except (ValueError, AuthError) as exc:
        parser.error(str(exc))
    print(json.dumps({"role": args.role, "version": version}))


if __name__ == "__main__":
    main()
