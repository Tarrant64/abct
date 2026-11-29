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
    """Create schema_migrations ledger if absent and apply any unapplied migrations in order."""
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    cur = await db.execute("SELECT version FROM schema_migrations")
    applied = {row[0] for row in await cur.fetchall()}

    newly_applied: List[str] = []
    for version, name, fn in MIGRATIONS:
        if version in applied:
            continue
        await fn(db)
        await db.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (version, name, datetime.utcnow().isoformat()),
        )
        await db.commit()
        newly_applied.append(version)
        logger.info("Applied schema migration %s (%s)", version, name)

    return newly_applied
