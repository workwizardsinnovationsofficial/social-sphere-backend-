import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.database import Collections, ensure_indexes_sync, get_db_manager
from app.core.security import hash_password, validate_password_strength
from app.enums.user import AuthProvider, UserRole, UserStatus
from app.utils.time import utc_now
from app.utils.validators import normalize_email


def create_admin(name: str, email: str, password: str) -> None:
    validate_password_strength(password)
    email_norm = normalize_email(email)
    db = get_db_manager().get_sync_db()
    ensure_indexes_sync(db)

    now = utc_now()
    existing = db[Collections.USERS].find_one({"email_normalized": email_norm})
    if existing is not None:
        db[Collections.USERS].update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
                    "role": UserRole.ADMIN,
                    "is_verified": True,
                    "verified_at": existing.get("verified_at") or now,
                    "status": UserStatus.ACTIVE,
                    "updated_at": now,
                }
            },
        )
        print(f"Promoted existing user '{email_norm}' to verified admin.")
        return

    res = db[Collections.USERS].insert_one(
        {
            "name": name.strip(),
            "email": email.strip(),
            "email_normalized": email_norm,
            "password_hash": hash_password(password),
            "role": UserRole.ADMIN,
            "status": UserStatus.ACTIVE,
            "is_verified": True,
            "verified_at": now,
            "avatar_url": None,
            "timezone": "UTC",
            "language": "en",
            "failed_login_attempts": 0,
            "locked_until": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    db[Collections.AUTH_IDENTITIES].insert_one(
        {
            "user_id": res.inserted_id,
            "provider": AuthProvider.LOCAL,
            "provider_user_id": email_norm,
            "email": email_norm,
            "email_verified": True,
            "profile_data": {},
            "created_at": now,
            "updated_at": now,
        }
    )
    print(f"Created verified administrator '{email_norm}' (id={res.inserted_id}).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision a SocialHub administrator account.")
    parser.add_argument("--name", required=True, help="Administrator display name")
    parser.add_argument("--email", required=True, help="Administrator email address")
    parser.add_argument("--password", required=False, help="Password (prompted if omitted)")
    args = parser.parse_args()

    password = args.password or getpass.getpass("Admin password: ")
    create_admin(args.name, args.email, password)


if __name__ == "__main__":
    main()
