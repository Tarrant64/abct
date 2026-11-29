import tempfile
from pathlib import Path
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import auth_utils
import database
import routers.auth as auth_router


def _build_test_app(db_path: Path, monkeypatch) -> FastAPI:
    monkeypatch.setenv("ABCT_REQUIRE_AUTH", "true")
    monkeypatch.setattr(database, "DATABASE_PATH", db_path)
    monkeypatch.setattr(auth_router, "DATABASE_PATH", db_path)
    monkeypatch.setattr(database, "_last_session_cleanup", None)

    app = FastAPI()
    app.include_router(auth_router.router)

    @app.get("/protected")
    async def protected_route(user_id: int = Depends(auth_utils.verify_session)):
        return {"user_id": user_id}

    @app.get("/sse")
    async def sse_route(user_id: int = Depends(auth_utils.verify_session_sse)):
        return {"user_id": user_id}

    return app


def test_login_issues_httponly_cookie_and_logout_revokes_session(monkeypatch):
    import asyncio

    with tempfile.TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "auth.db"
        app = _build_test_app(db_file, monkeypatch)
        asyncio.run(auth_router.init_auth_tables())

        client = TestClient(app)

        # Unauthenticated rejected
        assert client.get("/protected").status_code == 401

        # Login over HTTPS proxy sets HttpOnly + Secure + SameSite=lax cookie AND returns JSON token
        res = client.post(
            "/auth/login",
            json={"username": "demo", "password": "demo"},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True
        token = body["token"]
        assert token

        set_cookie = res.headers.get("set-cookie", "")
        assert "abct_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie
        assert "Secure" in set_cookie

        # Cookie alone authenticates /protected, /sse (no query leak!), and /auth/verify
        assert client.get("/protected", cookies={"abct_session": token}).status_code == 200
        assert client.get("/sse", cookies={"abct_session": token}).status_code == 200
        v = client.get("/auth/verify", cookies={"abct_session": token}).json()
        assert v["valid"] is True and v["username"] == "demo"

        # Logout via cookie deletes DB session so even Bearer reuse fails immediately
        out = client.post("/auth/logout", cookies={"abct_session": token})
        assert out.status_code == 200
        assert client.get("/protected", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_mobile_bearer_login_and_header_logout_revokes_session(monkeypatch):
    import asyncio

    with tempfile.TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "mobile_auth.db"
        app = _build_test_app(db_file, monkeypatch)
        asyncio.run(auth_router.init_auth_tables())

        client = TestClient(app)
        res = client.post("/auth/login", json={"username": "demo", "password": "demo"})
        token = res.json()["token"]
        client.cookies.clear()

        # Legacy Bearer upgrade on /auth/verify issues HttpOnly cookie
        up = client.get("/auth/verify", headers={"Authorization": f"Bearer {token}"})
        assert up.json()["valid"] is True
        assert "abct_session=" in up.headers.get("set-cookie", "")
        client.cookies.clear()

        # Mobile logout sends Authorization: Bearer (previously ignored by /auth/logout!)
        out = client.post("/auth/logout", headers={"Authorization": f"Bearer {token}"})
        assert out.status_code == 200
        assert client.get("/protected", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_frontend_login_pages_do_not_persist_token_or_hardcode_admin_password():
    fe = Path(__file__).resolve().parents[2] / "frontend"
    for rel in ("login.html", "v2/login.html"):
        txt = (fe / rel).read_text()
        assert "localStorage.setItem('abct_token'" not in txt
        assert "'satoshi'" not in txt
