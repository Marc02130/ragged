"""Installer-only: create the OPERATOR_ACCOUNT_EMAIL user and bind it to the server keys.

    docker compose exec api python -m app.bootstrap_operator [--adopt-existing]

The password is prompted for on a TTY, or read from the first line of stdin.
"""

from __future__ import annotations

import argparse
import getpass
import sys

from app import db
from app.operator import OperatorBootstrapError, bootstrap


def _read_password() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("Operator password: ")
    if getpass.getpass("Repeat password: ") != first:
        raise OperatorBootstrapError("passwords do not match")
    return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.bootstrap_operator", description=__doc__)
    parser.add_argument(
        "--adopt-existing",
        action="store_true",
        help="bind an account that already uses OPERATOR_ACCOUNT_EMAIL; "
        "its password is replaced and its sessions are ended",
    )
    args = parser.parse_args(argv)
    try:
        password = _read_password()
        with db.SessionLocal() as session:
            user = bootstrap(session, password, adopt_existing=args.adopt_existing)
    except OperatorBootstrapError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"operator account bound: {user.email} ({user.id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
