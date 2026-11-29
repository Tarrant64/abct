import re
import tempfile
from pathlib import Path
import pytest

import database


@pytest.mark.asyncio
async def test_connect_db_applies_busy_timeout_and_pragmas():
    with tempfile.TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "test.db"
        async with database.connect_db(db_file) as db:
            cur = await db.execute("PRAGMA busy_timeout")
            row = await cur.fetchone()
            assert row[0] == 30000

            cur = await db.execute("PRAGMA synchronous")
            row = await cur.fetchone()
            assert row[0] == 1  # NORMAL

            cur = await db.execute("PRAGMA temp_store")
            row = await cur.fetchone()
            assert row[0] == 2  # MEMORY


@pytest.mark.asyncio
async def test_cleanup_expired_sessions_throttled_monotonically(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "sessions.db"
        monkeypatch.setattr(database, "DATABASE_PATH", db_file)
        monkeypatch.setattr(database, "_last_session_cleanup", None)
        async with database.connect_db(db_file) as db:
            await db.execute(
                "CREATE TABLE sessions (token TEXT PRIMARY KEY, expires_at TEXT)"
            )
            await db.execute(
                "INSERT INTO sessions VALUES ('old', '2000-01-01T00:00:00'), ('fresh', '2999-01-01T00:00:00')"
            )
            await db.commit()

        await database.cleanup_expired_sessions()
        async with database.connect_db(db_file) as db:
            cur = await db.execute("SELECT token FROM sessions")
            tokens = [r[0] for r in await cur.fetchall()]
            assert tokens == ["fresh"]

            # Insert another expired row; immediate second call must be throttled (no DB write)
            await db.execute("INSERT INTO sessions VALUES ('old2', '2000-01-01T00:00:00')")
            await db.commit()

        await database.cleanup_expired_sessions()
        async with database.connect_db(db_file) as db:
            cur = await db.execute("SELECT COUNT(*) FROM sessions WHERE token = 'old2'")
            assert (await cur.fetchone())[0] == 1

        # Forced cleanup bypasses throttle (used on login)
        await database.cleanup_expired_sessions(force=True)
        async with database.connect_db(db_file) as db:
            cur = await db.execute("SELECT COUNT(*) FROM sessions WHERE token = 'old2'")
            assert (await cur.fetchone())[0] == 0


def test_nginx_configs_preserve_security_headers_and_avoid_unhashed_immutable():
    root = Path(__file__).resolve().parents[2] / "abct-docker"
    for name in ("nginx.conf", "nginx-ssl.conf"):
        txt = (root / name).read_text()
        assert 'immutable' not in txt, f"{name} must not set immutable on unhashed JS/CSS"
        # Every location block that uses add_header must repeat X-Frame-Options & X-Content-Type-Options
        for m in re.finditer(r"location\s+[^{]+\{([^}]+)\}", txt, re.S):
            body = m.group(1)
            if "add_header" in body:
                assert 'X-Frame-Options "DENY"' in body, f"{name} location dropped X-Frame-Options"
                assert 'X-Content-Type-Options "nosniff"' in body, f"{name} location dropped X-Content-Type-Options"


def test_docker_compose_works_standalone_and_uvicorn_runs_non_root():
    root = Path(__file__).resolve().parents[2] / "abct-docker"
    dc = (root / "docker-compose.yml").read_text()
    assert "8080}:80" in dc
    assert "external: true" not in dc
    assert (root / "docker-compose.unraid.yml").exists()

    sup = (root / "supervisord.conf").read_text()
    assert "user=abct" in sup

    dockerfile = (root / "Dockerfile").read_text()
    assert "useradd --system" in dockerfile and "abct" in dockerfile
