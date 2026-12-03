"""Manage CTV users from the server's shell, e.g. after forgetting the admin password.

    python -m ctv.usercli list
    python -m ctv.usercli add NAME [--admin]
    python -m ctv.usercli passwd NAME
    python -m ctv.usercli admin NAME on|off
    python -m ctv.usercli delete NAME

Docker:  docker compose exec ctv python -m ctv.usercli passwd NAME
The password is asked for interactively (or read from the CTV_PASSWORD environment variable).
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

from . import auth
from .config import config
from .db import DB


def _password() -> str:
    if pw := os.environ.get("CTV_PASSWORD"):
        return pw
    pw = getpass.getpass("New password: ")
    if pw != getpass.getpass("Repeat it: "):
        sys.exit("Passwords differ")
    return pw


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m ctv.usercli", description="Manage CTV users")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    a = sub.add_parser("add"); a.add_argument("name"); a.add_argument("--admin", action="store_true")
    sub.add_parser("passwd").add_argument("name")
    ad = sub.add_parser("admin"); ad.add_argument("name"); ad.add_argument("on", choices=["on", "off"])
    sub.add_parser("delete").add_argument("name")
    args = ap.parse_args(argv)

    config.data_dir.mkdir(parents=True, exist_ok=True)
    db = DB(config.db_path)
    if args.cmd == "list":
        for u in db.all("SELECT * FROM users ORDER BY username"):
            print(f"{u['username']:<24} {'admin' if u['is_admin'] else 'user':<6} last sign-in: {u['last_login'] or 'never'}")
        return
    try:
        if args.cmd == "add":
            u = auth.create_user(db, args.name, _password(), args.admin)
            print(f"Added {u['username']}{' (admin)' if u['is_admin'] else ''}")
            return
        u = auth.find_user(db, args.name)
        if not u:
            sys.exit(f"No user {args.name}")
        if args.cmd == "passwd":
            auth.set_password(db, u["id"], _password())
            print(f"Password changed; {u['username']} is signed out everywhere")
        elif args.cmd == "admin":
            auth.set_admin(db, u["id"], args.on == "on")
            print(f"{u['username']} is {'now' if args.on == 'on' else 'no longer'} an admin")
        elif args.cmd == "delete":
            from .api.users import delete_private_videos
            from .events import EventBus
            from .pipeline import JobManager
            if u["is_admin"] and not db.one("SELECT 1 FROM users WHERE is_admin=1 AND id<>?", [u["id"]]):
                raise auth.AuthError("CTV needs at least one admin")
            n = delete_private_videos(JobManager(config, db, EventBus()), db, u["id"])
            auth.delete_user(db, u["id"])
            print(f"Deleted {u['username']} and {n} private video(s)")
    except auth.AuthError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
