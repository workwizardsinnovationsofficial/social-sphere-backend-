import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings
from app.core.database import get_db_manager
from app.core.redis import get_redis_manager


def main() -> None:
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    mongo_ok = db.command("ping").get("ok") == 1
    redis_ok = bool(get_redis_manager().get_sync_client().ping())
    print(f"Database '{settings.active_database_name}': {'OK' if mongo_ok else 'FAILED'}")
    print(f"Redis: {'OK' if redis_ok else 'FAILED'}")
    print("Configured integrations:", settings.integration_status)


if __name__ == "__main__":
    main()
