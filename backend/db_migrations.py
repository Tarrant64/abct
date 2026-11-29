"""Sequential, idempotent SQLite schema migration ledger for ABCT."""
import logging
from datetime import datetime
from typing import Callable, Awaitable, List, Tuple

import aiosqlite

logger = logging.getLogger(__name__)

MigrationFn = Callable[[aiosqlite.Connection], Awaitable[None]]


async def _m0001_baseline_indexes(db: aiosqlite.Connection) -> None:
    """Ensure hot-path session expiry and cache prefix lookup indexes exist."""
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cache_expires_at ON cache(expires_at)"
    )


MIGRATIONS: List[Tuple[str, str, MigrationFn]] = [
    ("0001", "session_and_cache_expiry_indexes", _m0001_baseline_indexes),
]


async def run_registered_migrations(db: aiosqlite.Connection) -> List[str]:
    """Create/upgrade schema_migrations ledger and apply any unapplied migrations in order."""
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    cur = await db.execute("PRAGMA table_info(schema_migrations)")
    cols = {row[1] for row in await cur.fetchall()}
    if "name" not in cols:
        await db.execute("ALTER TABLE schema_migrations ADD COLUMN name TEXT NOT NULL DEFAULT ''")
        cols.add("name")
    if "applied_at" not in cols:
        await db.execute("ALTER TABLE schema_migrations ADD COLUMN applied_at TEXT NOT NULL DEFAULT ''")
        cols.add("applied_at")
    await db.commit()

    cur = await db.execute("SELECT version, name FROM schema_migrations")
    rows = await cur.fetchall()
    applied_versions = set()
    applied_names = set()
    for ver, nm in rows:
        if ver is not None:
            s = str(ver)
            applied_versions.add(s)
            if s.isdigit():
                applied_versions.add(s.zfill(4))
        if nm:
            applied_names.add(str(nm))

    has_filename = "filename" in cols
    newly_applied: List[str] = []
    for version, name, fn in MIGRATIONS:
        if version in applied_versions or name in applied_names:
            continue
        await fn(db)
        now = datetime.utcnow().isoformat()
        if has_filename:
            await db.execute(
                "INSERT INTO schema_migrations (version, filename, name, applied_at) VALUES (?, ?, ?, ?)",
                (version, f"{version}_{name}.py", name, now),
            )
        else:
            await db.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, now),
            )
        await db.commit()
        newly_applied.append(version)
        logger.info("Applied schema migration %s (%s)", version, name)

    return newly_applied
