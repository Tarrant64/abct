import tempfile
from pathlib import Path
import pytest

import database
import db_migrations


@pytest.mark.asyncio
async def test_schema_migrations_ledger_is_idempotent():
    with tempfile.TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "mig.db"
        async with database.connect_db(db_file) as db:
            await db.execute("CREATE TABLE sessions (token TEXT PRIMARY KEY, expires_at TEXT)")
            await db.execute("CREATE TABLE cache (key TEXT PRIMARY KEY, expires_at TEXT)")
            await db.commit()

            first = await db_migrations.run_registered_migrations(db)
            assert "0001" in first

            # Second run is a clean no-op
            second = await db_migrations.run_registered_migrations(db)
            assert second == []

            cur = await db.execute("SELECT version, name FROM schema_migrations")
            rows = await cur.fetchall()
            assert len(rows) == len(db_migrations.MIGRATIONS)


def test_routers_services_middleware_use_connect_db():
    b_root = Path(__file__).resolve().parents[2] / "backend"
    offenders = []
    for sub in ("routers", "services", "middleware"):
        for f in sorted((b_root / sub).rglob("*.py")):
            if "__pycache__" in f.parts:
                continue
            txt = f.read_text()
            if "aiosqlite.connect(DATABASE_PATH)" in txt or "aiosqlite.connect(str(DATABASE_PATH))" in txt:
                offenders.append(str(f.relative_to(b_root)))
    assert offenders == [], f"Found unpooled raw DATABASE_PATH connects: {offenders}"
