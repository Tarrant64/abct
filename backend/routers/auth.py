"""
Authentication Router - Session-based authentication for ABCT

Provides endpoints for:
- User login (username/password) with session tokens
- Token verification
- Session logout
- Password management

Default credentials (Finding #9):
- Username: admin
- Password: satoshi (hashed in database)
- These defaults are intentional for first-run setup on a home-network appliance.
  The user should change the password after initial login via the Security page.
  The defaults are NOT exposed via API (see Finding #3 removal in /auth/status).

Build: v1769653325
"""

import os
import sys
import secrets
import bcrypt
from datetime import datetime, timedelta
from typing import Optional
from fastapi import APIRouter, Body, Cookie, HTTPException, Depends, Response, Header
from pydantic import BaseModel
import aiosqlite
from starlette.requests import Request as StarletteRequest
from config import DATABASE_PATH

# Rate limiting for login endpoint (brute-force protection, Finding #4)
try:
    from middleware.rate_limit import limiter
    _RATE_LIMITING_AVAILABLE = True
except ImportError:
    _RATE_LIMITING_AVAILABLE = False

# Initialize auth_utils with session store
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import auth_utils
from auth_utils import SESSION_COOKIE_NAME, extract_session_token
from database import connect_db, create_session, get_session, delete_session, cleanup_expired_sessions, renew_session

router = APIRouter(prefix="/auth", tags=["authentication"])

# Session timeout configuration
# Short-lived session (no "remember me"): 8 hours
SESSION_TIMEOUT_SHORT_MINUTES = 480  # 8 hours
# Long-lived session ("remember me" / default): 30 days
# For a personal dashboard, long sessions reduce re-login friction.
# Sessions are still invalidatable via logout and DB-backed for persistence.
SESSION_TIMEOUT_LONG_MINUTES = 43200  # 30 days
# Default to long-lived sessions (remember me is the default behavior)
SESSION_TIMEOUT_MINUTES = SESSION_TIMEOUT_LONG_MINUTES


class LoginRequest(BaseModel):
    """Login request model"""
    username: str
    password: str


class LoginResponse(BaseModel):
    """Login response model"""
    success: bool
    token: Optional[str] = None
    message: Optional[str] = None
    should_change_password: bool = False


class LogoutRequest(BaseModel):
    """Optional JSON body for legacy logout callers"""
    token: Optional[str] = None


class ChangePasswordRequest(BaseModel):
    """Change password request model"""
    current_password: str
    new_password: str


def _set_session_cookie(request: StarletteRequest, response: Response, token: str) -> None:
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TIMEOUT_MINUTES * 60,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


class TokenVerifyResponse(BaseModel):
    """Token verification response"""
    valid: bool
    username: Optional[str] = None
    is_demo: Optional[bool] = None


async def init_auth_tables():
    """Initialize authentication tables in database"""
    import logging
    logger = logging.getLogger(__name__)

    async with connect_db() as db:
        # Users table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                password_changed BOOLEAN DEFAULT 0,
                is_demo BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.commit()

        # Sessions table (database-backed sessions for multi-process safety)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                is_demo BOOLEAN DEFAULT 0,
                expires_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id)
            )
        """)
        await db.commit()
        logger.info("Sessions table initialized")

        # Add password_changed column if it doesn't exist (migration)
        try:
            await db.execute("ALTER TABLE users ADD COLUMN password_changed BOOLEAN DEFAULT 0")
            await db.commit()
            logger.info("Added password_changed column to users table")
        except Exception:
            # Column already exists
            pass

        # Add is_demo column if it doesn't exist (migration)
        try:
            await db.execute("ALTER TABLE users ADD COLUMN is_demo BOOLEAN DEFAULT 0")
            await db.commit()
            logger.info("Added is_demo column to users table")
        except Exception:
            # Column already exists
            pass

        # Check if admin user exists
        async with db.execute("SELECT COUNT(*) FROM users WHERE username = 'admin'") as cursor:
            count = await cursor.fetchone()

        logger.info(f"Admin user check: {count[0]} users found with username 'admin'")

        if count[0] == 0:
            # Create default admin user
            default_password = os.getenv("ABCT_ADMIN_PASSWORD", "satoshi")
            logger.info(f"Creating default admin user with password from env (using default: {'satoshi'})")
            password_hash = bcrypt.hashpw(default_password.encode('utf-8'), bcrypt.gensalt())

            await db.execute(
                "INSERT INTO users (username, password_hash, is_demo) VALUES (?, ?, ?)",
                ("admin", password_hash.decode('utf-8'), 0)
            )
            await db.commit()
            logger.info("Default admin user created successfully")
        else:
            logger.info("Admin user already exists, skipping creation")

        # Check if demo user exists
        async with db.execute("SELECT COUNT(*) FROM users WHERE username = 'demo'") as cursor:
            count = await cursor.fetchone()

        logger.info(f"Demo user check: {count[0]} users found with username 'demo'")

        if count[0] == 0:
            # Create demo user (username: demo, password: demo)
            logger.info("Creating demo user account")
            password_hash = bcrypt.hashpw("demo".encode('utf-8'), bcrypt.gensalt())

            await db.execute(
                "INSERT INTO users (username, password_hash, password_changed, is_demo) VALUES (?, ?, ?, ?)",
                ("demo", password_hash.decode('utf-8'), 1, 1)  # password_changed=1, is_demo=1
            )
            await db.commit()
            logger.info("Demo user created successfully (username: demo, password: demo)")
        else:
            # Ensure existing demo user has is_demo flag set
            await db.execute(
                "UPDATE users SET is_demo = 1 WHERE username = 'demo'",
            )
            await db.commit()
            logger.info("Demo user already exists, ensured is_demo flag is set")


async def verify_password(username: str, password: str) -> bool:
    """
    Verify username and password against database.

    Args:
        username: Username to verify
        password: Plain-text password to verify

    Returns:
        True if credentials are valid, False otherwise
    """
    async with connect_db() as db:
        async with db.execute(
            "SELECT password_hash FROM users WHERE username = ?",
            (username,)
        ) as cursor:
            row = await cursor.fetchone()

    if not row:
        return False

    stored_hash = row[0].encode('utf-8')
    return bcrypt.checkpw(password.encode('utf-8'), stored_hash)


async def update_password(username: str, new_password: str) -> bool:
    """
    Update user password in database.

    Args:
        username: Username to update
        new_password: New plain-text password

    Returns:
        True if update succeeded, False otherwise
    """
    password_hash = bcrypt.hashpw(new_password.encode('utf-8'), bcrypt.gensalt())

    async with connect_db() as db:
        await db.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE username = ?",
            (password_hash.decode('utf-8'), datetime.utcnow(), username)
        )
        await db.commit()

    return True


def create_session_token() -> str:
    """Generate a secure random session token"""
    return secrets.token_urlsafe(32)


# Rate limit: 5 login attempts per minute per IP (brute-force protection, Finding #4)
if _RATE_LIMITING_AVAILABLE:
    _login_limit = limiter.limit("5/minute")
else:
    _login_limit = lambda f: f  # noqa: E731 — no-op if slowapi unavailable


@router.post("/login", response_model=LoginResponse)
@_login_limit
async def login(request: StarletteRequest, response: Response, login_data: LoginRequest):
    """
    Login endpoint - authenticate user and create session.

    Rate-limited to 5 attempts per minute per IP to prevent brute-force attacks
    (Security audit Finding #4). Uses slowapi limiter when available.

    Args:
        request: Starlette request (used by slowapi for rate limiting; slowapi requires this exact parameter name)
        response: Response slowapi injects rate-limit headers into (headers_enabled=True requires this exact parameter name)
        login_data: Login credentials (username, password)

    Returns:
        LoginResponse with success status and session token
    """
    # Force expired-session cleanup on explicit login events
    await cleanup_expired_sessions(force=True)

    # Verify credentials
    if not await verify_password(login_data.username, login_data.password):
        return LoginResponse(
            success=False,
            message="Invalid username or password"
        )

    # Get user details including ID and is_demo
    is_demo = False
    user_id = None
    async with connect_db() as db:
        async with db.execute(
            "SELECT id, is_demo FROM users WHERE username = ?",
            (login_data.username,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                user_id = row[0]
                if row[1]:  # is_demo is True/1
                    is_demo = True

    # Create session token, store in database, and issue HttpOnly browser cookie
    token = create_session_token()
    await create_session(token, login_data.username, user_id, is_demo, SESSION_TIMEOUT_MINUTES)
    _set_session_cookie(request, response, token)

    return LoginResponse(
        success=True,
        token=token,
        message="Login successful",
        should_change_password=False  # Never prompt for password change
    )


@router.get("/verify", response_model=TokenVerifyResponse)
async def verify_token(
    request: StarletteRequest,
    response: Response,
    token: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
):
    """Verify session token validity from Bearer header, HttpOnly cookie, or query parameter."""
    q_tok = token[7:].strip() if (token and token.startswith("Bearer ")) else token
    resolved = extract_session_token(authorization, session_cookie, query_token=q_tok)
    if not resolved:
        return TokenVerifyResponse(valid=False)
    token = resolved

    # Check if token exists and is valid in database
    session_data = await get_session(token)
    if not session_data:
        return TokenVerifyResponse(valid=False)

    # Check if session is expired
    expires_at = datetime.fromisoformat(session_data['expires_at'])
    if expires_at < datetime.utcnow():
        await delete_session(token)
        return TokenVerifyResponse(valid=False)

    # Sliding window session renewal: extend session expiry on each successful
    # verification so active users never get logged out unexpectedly.
    # Only renew if the session has less than half its lifetime remaining,
    # to avoid writing to DB on every single page load.
    remaining = (expires_at - datetime.utcnow()).total_seconds() / 60
    if remaining < SESSION_TIMEOUT_MINUTES / 2:
        await renew_session(token, SESSION_TIMEOUT_MINUTES)
        _set_session_cookie(request, response, token)
    elif not session_cookie:
        # Seamless upgrade: browser had a valid legacy localStorage token -> issue HttpOnly cookie now
        _set_session_cookie(request, response, token)

    return TokenVerifyResponse(
        valid=True,
        username=session_data['username'],
        is_demo=bool(session_data.get('is_demo'))
    )


@router.post("/logout")
async def logout(
    response: Response,
    token: Optional[str] = None,
    body: Optional[LogoutRequest] = Body(None),
    authorization: Optional[str] = Header(None),
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
):
    """Invalidate session token from Bearer header, HttpOnly cookie, JSON body, or query parameter."""
    body_tok = body.token if body else None
    resolved = extract_session_token(authorization, session_cookie, query_token=(token or body_tok))
    if resolved:
        await delete_session(resolved)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"success": True, "message": "Logged out successfully"}


@router.post("/change-password")
async def change_password(
    request: ChangePasswordRequest,
    authorization: Optional[str] = Header(None),
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
):
    """Change password endpoint - accepts Bearer header or HttpOnly session cookie."""
    token = extract_session_token(authorization, session_cookie)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    session_data = await get_session(token)

    if not session_data:
        raise HTTPException(status_code=401, detail="Invalid or expired session")

    username = session_data['username']

    # Verify current password
    if not await verify_password(username, request.current_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    # Validate new password
    if len(request.new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters")

    if request.new_password == request.current_password:
        raise HTTPException(status_code=400, detail="New password must be different from current password")

    # Update password
    password_hash = bcrypt.hashpw(request.new_password.encode('utf-8'), bcrypt.gensalt())

    async with connect_db() as db:
        await db.execute(
            "UPDATE users SET password_hash = ?, password_changed = 1, updated_at = ? WHERE username = ?",
            (password_hash.decode('utf-8'), datetime.utcnow(), username)
        )
        await db.commit()

    return {"success": True, "message": "Password changed successfully"}


@router.get("/status")
async def auth_status():
    """
    Get authentication system status.

    Returns:
        Status information about auth system
    """
    await cleanup_expired_sessions()

    # Check user count and active sessions in database
    user_count = 0
    session_count = 0
    try:
        async with connect_db() as db:
            # Count users
            async with db.execute("SELECT COUNT(*) FROM users") as cursor:
                row = await cursor.fetchone()
                user_count = row[0] if row else 0

            # Count active sessions
            async with db.execute("SELECT COUNT(*) FROM sessions") as cursor:
                row = await cursor.fetchone()
                session_count = row[0] if row else 0
    except Exception as e:
        # Do not leak exception text from an unauthenticated endpoint.
        import logging
        logging.getLogger(__name__).error(f"auth/status database check failed: {type(e).__name__}", exc_info=True)
        user_count = "unavailable"

    # Security: Do not expose default credentials or demo account details via API.
    # Previously returned default_credentials and demo_account fields here,
    # which disclosed plaintext passwords. Removed per OWASP audit (Finding #3).
    return {
        "enabled": True,
        "active_sessions": session_count,
        "session_timeout_minutes": SESSION_TIMEOUT_MINUTES,
        "users_in_database": user_count
    }


@router.get("/demo-status")
async def get_demo_status(authorization: Optional[str] = Header(None)):
    """
    Get demo mode status for current user.

    Args:
        authorization: Authorization header value (Bearer token)

    Returns:
        Demo mode status
    """
    if not authorization or not authorization.startswith("Bearer "):
        return {
            "authenticated": False,
            "is_demo": False
        }

    token = authorization[7:]
    session_data = await get_session(token)

    if not session_data:
        return {
            "authenticated": False,
            "is_demo": False
        }

    is_demo = session_data.get('is_demo', False)

    return {
        "authenticated": True,
        "username": session_data['username'],
        "is_demo": is_demo,
        "message": "Demo mode active - all data is fake" if is_demo else "Normal mode - using real data"
    }


# Note: Auth tables are initialized via startup event in main.py
# Do not initialize here during import to avoid asyncio issues
