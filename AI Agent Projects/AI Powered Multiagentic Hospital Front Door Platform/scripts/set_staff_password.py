"""Set the password of staff accounts (administrator command-line tool).

Usage:
    python scripts/set_staff_password.py asha.verma@greenfield-hospital.example   # prompts for the new password
    python scripts/set_staff_password.py --all --from-env                         # all accounts = DEMO_STAFF_PASSWORD

The password is hashed with scrypt; failed-login counters and lockouts are cleared. The change is
audited (without the password). Passwords are never printed.
"""
import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, select  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.database.session import session_scope  # noqa: E402
from app.models import Staff  # noqa: E402
from app.security.audit import audit  # noqa: E402
from app.security.authentication import hash_password  # noqa: E402

MIN_LENGTH = 10


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("email", nargs="?", help="staff e-mail address")
    ap.add_argument("--all", action="store_true", help="apply to every staff account")
    ap.add_argument("--from-env", action="store_true", help="use DEMO_STAFF_PASSWORD from .env instead of a prompt")
    args = ap.parse_args()
    if not args.all and not args.email:
        ap.error("give an e-mail address or --all")
    if args.from_env:
        password = get_settings().demo_staff_password.get_secret_value()
        if not password:
            print("DEMO_STAFF_PASSWORD is empty in .env")
            return 1
    else:
        password = getpass.getpass("New password: ")
        if password != getpass.getpass("Repeat password: "):
            print("The passwords do not match.")
            return 1
    if len(password) < MIN_LENGTH:
        print(f"Use at least {MIN_LENGTH} characters.")
        return 1
    hashed = hash_password(password)
    with session_scope() as db:
        stmt = select(Staff) if args.all else select(Staff).where(func.lower(Staff.email) == args.email.lower())
        accounts = list(db.scalars(stmt))
        if not accounts:
            print("No matching staff account.")
            return 1
        for s in accounts:
            s.password_hash, s.failed_logins, s.locked_until = hashed, 0, None
        names = [s.email for s in accounts]
        ids = [s.id for s in accounts]
    for staff_id in ids:
        audit("staff_password_set", actor_type="system", actor_id="cli", resource_type="staff", resource_id=staff_id)
    print("Password updated for: " + ", ".join(names))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
