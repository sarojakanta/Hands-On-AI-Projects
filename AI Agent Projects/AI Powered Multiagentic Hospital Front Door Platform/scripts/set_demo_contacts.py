"""Set every patient's mobile number and e-mail to the demo contacts (administrator tool).

Usage:
    python scripts/set_demo_contacts.py                      # +919966697165 / sarojakanta16@gmail.com
    python scripts/set_demo_contacts.py --phone 98xxxxxxxx --email someone@example.com
    python scripts/set_demo_contacts.py --dry-run             # show what would change

A copy of the database is saved in data/backups/ first. Applies pending migrations (family members
may share a number since migration 0002). The change is audited; contact details are not printed.
"""
import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.database.init import init_database  # noqa: E402
from app.database.session import session_scope  # noqa: E402
from app.models import Patient  # noqa: E402
from app.security.audit import audit  # noqa: E402
from app.services.patient_service import normalize_phone, validate_email  # noqa: E402


def backup() -> Path | None:
    url = get_settings().database_url
    if not url.startswith("sqlite:///"):
        print("Not SQLite: take a database backup with your usual tool first.")
        return None
    src = Path(url.removeprefix("sqlite:///"))
    src = src if src.is_absolute() else ROOT / src
    dest = ROOT / "data" / "backups" / f"{src.stem}_{datetime.now():%Y%m%d_%H%M%S}.db"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(src) as a, sqlite3.connect(dest) as b:
        a.backup(b)  # consistent copy even while the app is running
    return dest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--phone", default="+919966697165")
    ap.add_argument("--email", default="sarojakanta16@gmail.com")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    phone, email = normalize_phone(args.phone), validate_email(args.email)
    init_database()  # makes sure the shared-number migration is applied
    if not args.dry_run:
        saved = backup()
        if saved:
            print(f"Backup: {saved.relative_to(ROOT)}")
    with session_scope() as db:
        patients = list(db.scalars(select(Patient)))
        changed = [p for p in patients if p.phone != phone or p.email != email]
        print(f"Patients: {len(patients)}, to update: {len(changed)}")
        for p in changed:
            print(f"  {p.full_name}")
            if not args.dry_run:
                p.phone, p.email = phone, email
        if args.dry_run:
            db.rollback()
            print("Dry run: nothing changed.")
            return 0
    audit("patient_contacts_bulk_updated", actor_type="system", actor_id="script:set_demo_contacts",
          resource_type="patient", details={"patients": len(changed)})
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
