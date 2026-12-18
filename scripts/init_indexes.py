import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings
from app.core.database import ensure_indexes_sync, get_db_manager


def main() -> None:
    settings = get_settings()
    db_mgr = get_db_manager()
    db = db_mgr.get_sync_db()
    ensure_indexes_sync(db)
    print(f"Ensured indexes on database '{settings.active_database_name}'.")
    db_mgr.close_sync()


if __name__ == "__main__":
    main()
