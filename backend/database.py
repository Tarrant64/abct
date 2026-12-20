import aiosqlite
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from config import DATABASE_PATH, DATA_DIR, BALANCE_ANOMALY_PCT_THRESHOLD
from typing import Optional
from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

SQLITE_BUSY_TIMEOUT_MS = 30000


async def configure_sqlite_connection(db: aiosqlite.Connection, enforce_fk: bool = False) -> aiosqlite.Connection:
    """Apply standard concurrency and durability pragmas to every SQLite connection."""
    await db.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    await db.execute("PRAGMA synchronous=NORMAL")
    await db.execute("PRAGMA temp_store=MEMORY")
    if enforce_fk:
        await db.execute("PRAGMA foreign_keys=ON")
    return db


@asynccontextmanager
async def connect_db(db_path=None, row_factory=None, enforce_fk: bool = False):
    """Open a SQLite connection with busy_timeout, NORMAL sync, and optional row_factory."""
    target = DATABASE_PATH if db_path is None else db_path
    async with aiosqlite.connect(target, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0) as db:
        if row_factory is not None:
            db.row_factory = row_factory
        await configure_sqlite_connection(db, enforce_fk=enforce_fk)
        yield db


# ============================================================================
# API KEY ENCRYPTION
# ============================================================================

_fernet: Optional[Fernet] = None
ENCRYPTION_KEY_FILE = DATA_DIR / ".encryption_key"


def restrict_file_permissions(path) -> None:
    """Restrict a file to owner-only access (0600).

    Used for anything under DATA_DIR that holds credentials: the encryption key
    and the portfolio database (which stores encrypted API keys at rest).
    Missing files and platforms without POSIX modes are ignored.
    """
    try:
        target = Path(path)
        if target.exists():
            os.chmod(str(target), 0o600)
    except OSError as e:
        logger.warning("Could not restrict permissions on %s: %s", path, e)


def init_encryption():
    """Initialize Fernet encryption for API key storage.

    Key source priority:
    1. ABCT_ENCRYPTION_KEY environment variable
    2. Existing key file at DATA_DIR/.encryption_key
    3. Auto-generate new key and save to file
    """
    global _fernet

    # Check env var first
    env_key = os.environ.get("ABCT_ENCRYPTION_KEY")
    if env_key:
        _fernet = Fernet(env_key.encode() if isinstance(env_key, str) else env_key)
        logger.info("Encryption initialized from ABCT_ENCRYPTION_KEY environment variable")
        return

    # Check for existing key file
    if ENCRYPTION_KEY_FILE.exists():
        key = ENCRYPTION_KEY_FILE.read_bytes().strip()
        _fernet = Fernet(key)
        logger.info("Encryption initialized from key file")
        return

    # Generate new key
    key = Fernet.generate_key()
    ENCRYPTION_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    ENCRYPTION_KEY_FILE.write_bytes(key)
    restrict_file_permissions(ENCRYPTION_KEY_FILE)
    _fernet = Fernet(key)
    logger.info("Generated new encryption key and saved to %s", ENCRYPTION_KEY_FILE)


def _encrypt_value(plaintext: Optional[str]) -> Optional[str]:
    """Encrypt a value for database storage.

    Returns None for None/empty input.
    Returns 'enc:<fernet_token>' for valid input.
    Falls back to plaintext if encryption not initialized.
    """
    if not plaintext:
        return plaintext
    if _fernet is None:
        logger.warning("Encryption not initialized, storing value as plaintext")
        return plaintext
    token = _fernet.encrypt(plaintext.encode('utf-8'))
    return "enc:" + token.decode('utf-8')


def _decrypt_value(stored: Optional[str]) -> Optional[str]:
    """Decrypt a value from database storage.

    Handles both encrypted ('enc:' prefix) and plaintext values.
    Returns None for None/empty input.

    Fails CLOSED: an 'enc:' value that cannot be decrypted returns None rather
    than the raw ciphertext. Returning ciphertext would hand callers a string
    that looks like a credential, which then gets used as a signing secret and
    surfaces as a confusing auth failure instead of "wrong/missing key".
    Callers treat a falsy credential as "not configured", which is the correct
    outcome when the key is wrong or the row is corrupt.
    """
    if not stored:
        return stored
    if not stored.startswith("enc:"):
        return stored  # Plaintext (pre-migration or env var)
    if _fernet is None:
        logger.error(
            "Encryption not initialized (init_encryption() never ran or the key "
            "is unavailable) - cannot decrypt stored credential; treating as unset"
        )
        return None
    try:
        token = stored[4:]  # Strip 'enc:' prefix
        return _fernet.decrypt(token.encode('utf-8')).decode('utf-8')
    except InvalidToken:
        logger.error(
            "Failed to decrypt stored credential - wrong encryption key or corrupt "
            "value; treating as unset (re-enter the credential to fix)"
        )
        return None
    except Exception as e:
        logger.error("Unexpected error decrypting stored credential: %s", e)
        return None


async def migrate_encrypt_api_keys():
    """One-time migration: encrypt any plaintext API keys in the database.

    Scans all api_settings rows. Any value in api_key, api_secret, or
    api_passphrase that does NOT start with 'enc:' is encrypted in-place.
    Idempotent - safe to run multiple times.
    """
    if _fernet is None:
        logger.warning("Encryption not initialized, skipping API key migration")
        return

    migrated = 0
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT user_id, api_name, api_key, api_secret, api_passphrase FROM api_settings")
        rows = await cursor.fetchall()

        for row in rows:
            updates = {}

            for field in ('api_key', 'api_secret', 'api_passphrase'):
                value = row[field]
                if value and not value.startswith("enc:"):
                    updates[field] = _encrypt_value(value)

            if updates:
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                values = list(updates.values()) + [row['user_id'], row['api_name']]
                await db.execute(
                    f"UPDATE api_settings SET {set_clause} WHERE user_id = ? AND api_name = ?",
                    values
                )
                migrated += 1

        if migrated > 0:
            await db.commit()
            logger.info("Encrypted API keys for %d api_settings row(s)", migrated)
        else:
            logger.info("API key encryption migration: no plaintext keys found (already migrated)")


# ============================================================================
# MULTI-USER CONTEXT
# ============================================================================

# Global context for current user (set by auth middleware)
_current_user_id: Optional[int] = None


def set_current_user_id(user_id: Optional[int]):
    """Set the current user ID from auth context."""
    global _current_user_id
    _current_user_id = user_id


def get_current_user_id() -> Optional[int]:
    """Get the current user ID from context.

    Returns:
        User ID if authenticated, None otherwise
    """
    return _current_user_id


async def get_user_id_by_username(username: str) -> Optional[int]:
    """Get user ID by username.

    Args:
        username: Username to look up

    Returns:
        User ID if found, None otherwise
    """
    async with connect_db() as db:
        cursor = await db.execute(
            "SELECT id FROM users WHERE username = ?",
            (username,)
        )
        row = await cursor.fetchone()
        return row[0] if row else None


async def get_username_by_user_id(user_id: int) -> Optional[str]:
    """Get username by user ID.

    Args:
        user_id: User ID to look up

    Returns:
        Username if found, None otherwise
    """
    async with connect_db() as db:
        cursor = await db.execute(
            "SELECT username FROM users WHERE id = ?",
            (user_id,)
        )
        row = await cursor.fetchone()
        return row[0] if row else None


async def get_all_users():
    """Get all users.

    Returns:
        List of user dictionaries
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, username, is_demo FROM users ORDER BY id"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def _check_column_exists(db, table_name: str, column_name: str) -> bool:
    """Check if a column exists in a table."""
    cursor = await db.execute(f"PRAGMA table_info({table_name})")
    columns = await cursor.fetchall()
    return any(col[1] == column_name for col in columns)


async def _migrate_add_user_id_columns(db):
    """Migration: Add user_id columns to existing tables without it.

    This function handles migrating from single-user to multi-user architecture.
    It adds user_id columns to tables that need them and assigns existing records
    to the admin user.
    """
    import logging
    logger = logging.getLogger(__name__)

    # Tables that need user_id column
    tables_needing_user_id = [
        'wallets',
        'balances',
        'native_assets',
        'cache',
        'portfolio_snapshots',
        'custom_tokens',
        'api_settings',
        'security_settings',
        'nft_collections',
        'nft_image_cache',
    ]

    # Get or create admin user
    cursor = await db.execute("SELECT id FROM users WHERE username = 'admin'")
    admin = await cursor.fetchone()

    if not admin:
        # Create admin user if it doesn't exist
        import bcrypt
        import os
        default_password = os.getenv("ABCT_ADMIN_PASSWORD", "satoshi")
        password_hash = bcrypt.hashpw(default_password.encode('utf-8'), bcrypt.gensalt())

        cursor = await db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            ("admin", password_hash.decode('utf-8'))
        )
        await db.commit()
        admin_id = cursor.lastrowid
        logger.info(f"Created admin user during migration (ID: {admin_id})")
    else:
        admin_id = admin[0]

    # Process each table
    for table_name in tables_needing_user_id:
        try:
            # Check if table exists
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,)
            )
            if not await cursor.fetchone():
                continue  # Table doesn't exist yet

            # Check if user_id column exists
            if await _check_column_exists(db, table_name, 'user_id'):
                continue  # Already has user_id

            # Add user_id column
            logger.info(f"Adding user_id column to {table_name}")
            await db.execute(f"""
                ALTER TABLE {table_name}
                ADD COLUMN user_id INTEGER REFERENCES users(id)
            """)

            # Update existing records to admin user
            await db.execute(f"""
                UPDATE {table_name}
                SET user_id = ?
                WHERE user_id IS NULL
            """, (admin_id,))

            # Create index
            await db.execute(f"""
                CREATE INDEX IF NOT EXISTS idx_{table_name}_user_id
                ON {table_name}(user_id)
            """)

            await db.commit()
            logger.info(f"Successfully migrated {table_name}")

        except Exception as e:
            logger.warning(f"Migration warning for {table_name}: {e}")
            # Continue with other tables


async def init_db():
    """Initialize the SQLite database with required tables."""
    async with connect_db() as db:
        # Enable WAL mode for better concurrent read performance
        await db.execute("PRAGMA journal_mode=WAL")

        # The database stores encrypted API credentials, so it must not be
        # world-readable. SQLite creates the -wal/-shm sidecars with the main
        # file's mode, so restrict all three (WAL is enabled just above).
        restrict_file_permissions(DATABASE_PATH)
        for sidecar in ("-wal", "-shm"):
            restrict_file_permissions(str(DATABASE_PATH) + sidecar)

        await db.execute("PRAGMA synchronous=NORMAL")
        await db.execute("PRAGMA cache_size=-64000")  # 64MB page cache
        await db.execute("PRAGMA wal_autocheckpoint=1000")  # Checkpoint every ~4MB
        await db.execute("PRAGMA temp_store=MEMORY")  # Temp tables in RAM

        # Users table (created by auth system, but ensure it exists)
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

        # Migration: Add is_demo column if it doesn't exist
        try:
            await db.execute("ALTER TABLE users ADD COLUMN is_demo BOOLEAN DEFAULT 0")
            await db.commit()
        except Exception:
            # Column already exists
            pass

        # ===== IMPORTANT: Run user_id migration BEFORE creating indexes =====
        # This ensures old databases get user_id columns added before we try to index them
        await _migrate_add_user_id_columns(db)

        # Wallets table - address + blockchain + user is unique
        await db.execute("""
            CREATE TABLE IF NOT EXISTS wallets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                address TEXT NOT NULL,
                blockchain TEXT NOT NULL,
                label TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, address, blockchain)
            )
        """)

        # Create index on user_id for wallets
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_wallets_user_id
            ON wallets(user_id)
        """)

        # Composite index for common wallet queries filtered by blockchain
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_wallets_user_blockchain
            ON wallets(user_id, blockchain)
        """)

        # Balances table (native currency)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS balances (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wallet_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                amount TEXT NOT NULL,
                unit TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                FOREIGN KEY (wallet_id) REFERENCES wallets(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Native assets table (tokens, NFTs)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS native_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wallet_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                asset_id TEXT NOT NULL,
                policy_id TEXT,
                asset_name TEXT,
                quantity TEXT NOT NULL,
                decimals INTEGER DEFAULT 0,
                ignored INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                FOREIGN KEY (wallet_id) REFERENCES wallets(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Cache table for API responses (user-specific)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                UNIQUE(user_id, key),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Cross-process advisory locks (ABCT-BGSYNC-20260919). SQLite-backed
        # so it works correctly even if the app is ever run with more than
        # one worker process sharing this DB file -- see
        # try_acquire_scheduler_lock/release_scheduler_lock below.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS scheduler_locks (
                lock_name TEXT PRIMARY KEY,
                holder TEXT NOT NULL,
                acquired_at TIMESTAMP NOT NULL,
                expires_at TIMESTAMP NOT NULL
            )
        """)

        # Balance anomaly log (ABCT-BALANCE-GUARD-20260919). Persisted, not
        # log-only: a container restart during an incident destroys stdout
        # history (this is exactly what happened investigating the vault
        # incident this table exists because of), so an anomaly that only
        # ever existed in logs would not survive the next one.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS balance_anomalies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wallet_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                blockchain TEXT,
                unit TEXT NOT NULL,
                old_value TEXT NOT NULL,
                new_value TEXT NOT NULL,
                pct_change REAL NOT NULL,
                detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_balance_anomalies_wallet
            ON balance_anomalies(wallet_id, detected_at)
        """)

        # Stake-key rediscovery additions log (ABCT-STAKE-REDISCOVERY-20260919).
        # Persisted per the same lesson as balance_anomalies: log-only records
        # do not survive a container restart during an incident.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS stake_rediscovery_additions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                stake_address TEXT NOT NULL,
                address TEXT NOT NULL,
                wallet_id INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_stake_rediscovery_user
            ON stake_rediscovery_additions(user_id, added_at)
        """)

        # Create indexes for multi-user performance
        await db.execute("CREATE INDEX IF NOT EXISTS idx_balances_user_id ON balances(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_balances_wallet_id ON balances(wallet_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_native_assets_user_id ON native_assets(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_native_assets_wallet_id ON native_assets(wallet_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_native_assets_policy_id ON native_assets(policy_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_user_key ON cache(user_id, key)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache(expires_at)")

        # Portfolio snapshots table for historical tracking (per user)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                snapshot_date DATE NOT NULL,
                snapshot_time TIMESTAMP NOT NULL,
                total_value_usd REAL NOT NULL,
                ada_amount REAL DEFAULT 0,
                ada_price REAL DEFAULT 0,
                btc_amount REAL DEFAULT 0,
                btc_price REAL DEFAULT 0,
                eth_amount REAL DEFAULT 0,
                eth_price REAL DEFAULT 0,
                staking_value_usd REAL DEFAULT 0,
                defi_value_usd REAL DEFAULT 0,
                exchange_value_usd REAL DEFAULT 0,
                nft_value_usd REAL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, snapshot_date)
            )
        """)

        # Create index on user_id for portfolio_snapshots
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_portfolio_snapshots_user_id
            ON portfolio_snapshots(user_id)
        """)

        # Dashboard layouts table for DashV2 widget persistence
        await db.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_layouts (
                user_id INTEGER PRIMARY KEY,
                layout_data TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # NFT collection floor prices - stores historical floor price data
        await db.execute("""
            CREATE TABLE IF NOT EXISTS nft_floor_prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                policy_id TEXT NOT NULL,
                collection_name TEXT,
                floor_price_ada REAL,
                listings INTEGER DEFAULT 0,
                supply INTEGER,
                verified INTEGER DEFAULT 0,
                source TEXT,
                fetched_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(policy_id, fetched_at)
            )
        """)

        # Index for efficient lookups
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_nft_floor_prices_policy
            ON nft_floor_prices(policy_id)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_nft_floor_prices_fetched
            ON nft_floor_prices(fetched_at)
        """)

        # Custom tokens table for manual token tracking (per user)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS custom_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                policy_id TEXT NOT NULL,
                asset_name TEXT,
                ticker TEXT,
                blockchain TEXT NOT NULL,
                quantity TEXT NOT NULL,
                decimals INTEGER DEFAULT 0,
                label TEXT,
                token_name TEXT,
                price_usd REAL,
                last_price_update TIMESTAMP,
                include_in_total INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, policy_id, asset_name)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_custom_tokens_user_id
            ON custom_tokens(user_id)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_custom_tokens_blockchain
            ON custom_tokens(blockchain)
        """)

        # Manual stocks/ETF holdings for offline portfolio tracking (WQ-0382).
        # Deliberately its own table (not custom_tokens): quantities are
        # user-entered, prices come from the keyless stock engine (services/
        # stock_data.py), and nothing here touches a chain.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS manual_stocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                symbol TEXT NOT NULL,
                name TEXT,
                quantity REAL NOT NULL,
                cost_basis REAL,
                asset_class TEXT DEFAULT 'stock',
                price_usd REAL,
                prev_close_usd REAL,
                change_pct REAL,
                price_source TEXT,
                last_price_update TIMESTAMP,
                include_in_total INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, symbol)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_manual_stocks_user_id
            ON manual_stocks(user_id)
        """)

        # One price observation per symbol per trading day (the 3 scheduled
        # intraday runs update the same day's row; the 16:05 ET run lands the
        # close). Kept per-symbol, not per-user: the price is global.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS stock_price_history (
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume REAL,
                last_price REAL,
                source TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (symbol, trade_date)
            )
        """)

        # Token metadata cache - stores decimals and other token info
        await db.execute("""
            CREATE TABLE IF NOT EXISTS token_metadata (
                asset_id TEXT PRIMARY KEY,
                policy_id TEXT,
                asset_name TEXT,
                ticker TEXT,
                name TEXT,
                decimals INTEGER DEFAULT 0,
                logo_url TEXT,
                track_for_pricing INTEGER DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Add track_for_pricing column if it doesn't exist (migration)
        try:
            await db.execute("ALTER TABLE token_metadata ADD COLUMN track_for_pricing INTEGER DEFAULT 0")
        except Exception:
            pass  # Column already exists

        # Add Solana columns to portfolio_snapshots if they don't exist (migration)
        try:
            await db.execute("ALTER TABLE portfolio_snapshots ADD COLUMN sol_amount REAL DEFAULT 0")
        except Exception:
            pass  # Column already exists

        try:
            await db.execute("ALTER TABLE portfolio_snapshots ADD COLUMN sol_price REAL DEFAULT 0")
        except Exception:
            pass  # Column already exists

        # Add tracked tokens value column (migration)
        try:
            await db.execute("ALTER TABLE portfolio_snapshots ADD COLUMN tracked_tokens_value_usd REAL DEFAULT 0")
        except Exception:
            pass  # Column already exists

        # Migration: Change UNIQUE constraint from (user_id, snapshot_date) to (user_id, snapshot_time)
        # This allows multiple snapshots per day for hourly tracking
        try:
            # Check if the old constraint exists by looking at the table schema
            cursor = await db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='portfolio_snapshots'")
            schema = await cursor.fetchone()

            if schema and 'UNIQUE(user_id, snapshot_date)' in schema[0]:
                logger.info("Migrating portfolio_snapshots to support hourly snapshots...")

                # Create new table with updated constraint
                await db.execute("""
                    CREATE TABLE IF NOT EXISTS portfolio_snapshots_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER REFERENCES users(id),
                        snapshot_date DATE NOT NULL,
                        snapshot_time TIMESTAMP NOT NULL,
                        total_value_usd REAL NOT NULL,
                        ada_amount REAL DEFAULT 0,
                        ada_price REAL DEFAULT 0,
                        btc_amount REAL DEFAULT 0,
                        btc_price REAL DEFAULT 0,
                        eth_amount REAL DEFAULT 0,
                        eth_price REAL DEFAULT 0,
                        sol_amount REAL DEFAULT 0,
                        sol_price REAL DEFAULT 0,
                        staking_value_usd REAL DEFAULT 0,
                        defi_value_usd REAL DEFAULT 0,
                        exchange_value_usd REAL DEFAULT 0,
                        nft_value_usd REAL DEFAULT 0,
                        tracked_tokens_value_usd REAL DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, snapshot_time)
                    )
                """)

                # Copy existing data using explicit column names (SELECT * would
                # corrupt data if old table has different column order from migrations)
                await db.execute("""
                    INSERT INTO portfolio_snapshots_new (
                        id, user_id, snapshot_date, snapshot_time, total_value_usd,
                        ada_amount, ada_price, btc_amount, btc_price,
                        eth_amount, eth_price, staking_value_usd, defi_value_usd,
                        exchange_value_usd, nft_value_usd, created_at
                    )
                    SELECT id, user_id, snapshot_date, snapshot_time, total_value_usd,
                           ada_amount, ada_price, btc_amount, btc_price,
                           eth_amount, eth_price, staking_value_usd, defi_value_usd,
                           exchange_value_usd, nft_value_usd, created_at
                    FROM portfolio_snapshots
                """)

                # Drop old table and rename new one
                await db.execute("DROP TABLE portfolio_snapshots")
                await db.execute("ALTER TABLE portfolio_snapshots_new RENAME TO portfolio_snapshots")

                # Recreate index
                await db.execute("""
                    CREATE INDEX IF NOT EXISTS idx_portfolio_snapshots_user_id
                    ON portfolio_snapshots(user_id)
                """)

                await db.commit()
                logger.info("Successfully migrated portfolio_snapshots for hourly support")
        except Exception as e:
            logger.warning(f"Portfolio snapshots migration warning: {e}")
            # Migration failed, table might already be migrated or doesn't exist yet
            pass

        # API settings table - stores enabled APIs and their keys (system-wide)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_settings (
                user_id INTEGER NOT NULL,
                api_name TEXT NOT NULL,
                api_key TEXT,
                api_secret TEXT,
                api_passphrase TEXT,
                enabled INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                PRIMARY KEY (user_id, api_name),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Add api_secret and api_passphrase columns if they don't exist (migration)
        try:
            await db.execute("ALTER TABLE api_settings ADD COLUMN api_secret TEXT")
        except Exception:
            pass  # Column already exists
        try:
            await db.execute("ALTER TABLE api_settings ADD COLUMN api_passphrase TEXT")
        except Exception:
            pass  # Column already exists

        # Add API health check columns (migration)
        for col in ('last_test_status', 'last_test_message', 'last_tested_at'):
            try:
                await db.execute(f"ALTER TABLE api_settings ADD COLUMN {col} TEXT")
            except Exception:
                pass  # Column already exists

        # Add ada_handle column to wallets (migration for ADA Handle support)
        try:
            await db.execute("ALTER TABLE wallets ADD COLUMN ada_handle TEXT")
        except Exception:
            pass  # Column already exists

        # ABCT-CARDANO-ACCOUNT-LEVEL-20260919: stake_address groups payment
        # addresses that belong to the same Cardano stake key/account (a
        # hardware wallet reports the whole account, not one address -- see
        # the task notes). Resolved lazily and cached forever once set (a
        # payment address's stake credential never changes). label_is_auto
        # marks a label this app generated itself (e.g. stake rediscovery's
        # "Discovered (...)") vs one the user typed, so canonical-wallet
        # selection within a stake group can prefer the user's own label.
        try:
            await db.execute("ALTER TABLE wallets ADD COLUMN stake_address TEXT")
        except Exception:
            pass  # Column already exists
        try:
            await db.execute("ALTER TABLE wallets ADD COLUMN label_is_auto INTEGER DEFAULT 0")
        except Exception:
            pass  # Column already exists

        # WQ-0384: free-text custodian/description for a manual stock holding
        # ("Fidelity", "Wells", ...) shown in the Stocks tabs.
        try:
            await db.execute("ALTER TABLE manual_stocks ADD COLUMN description TEXT")
        except Exception:
            pass  # Column already exists
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_wallets_stake_address
            ON wallets(user_id, stake_address)
        """)

        # API usage tracking table - stores API call counts per period (legacy aggregated view)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_name TEXT NOT NULL,
                period_start TIMESTAMP NOT NULL,
                period_end TIMESTAMP NOT NULL,
                call_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(api_name, period_start)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_api_usage_api_period
            ON api_usage(api_name, period_start)
        """)

        # API call log - stores individual call timestamps for rolling window tracking
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_call_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_name TEXT NOT NULL,
                timestamp TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_api_call_log_api_time
            ON api_call_log(api_name, timestamp)
        """)

        # Migration table for permanent flags (survives cache clears)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS migrations (
                migration_key TEXT PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migration: Clear api_call_log and start fresh (one-time cleanup)
        # Previous migration backfilled from broken api_usage table (calendar day counts)
        # This caused inflated counts (e.g., 138/100). Start fresh with rolling window.
        # FLAG MOVED TO migrations TABLE to survive cache clears
        try:
            # Check if cleanup flag exists in migrations table
            cursor = await db.execute("""
                SELECT migration_key FROM migrations
                WHERE migration_key = 'api_call_log_cleanup_v1'
            """)
            cleanup_done = await cursor.fetchone()

            if not cleanup_done:
                # Get count before clearing
                cursor = await db.execute("SELECT COUNT(*) FROM api_call_log")
                log_count = (await cursor.fetchone())[0]

                if log_count > 0:
                    # Clear all entries and start fresh
                    await db.execute("DELETE FROM api_call_log")
                    print(f"[Migration] Cleared {log_count} incorrect API call log entries. Starting fresh with rolling window tracking.")

                # Set migration flag in permanent migrations table
                await db.execute("""
                    INSERT INTO migrations (migration_key)
                    VALUES ('api_call_log_cleanup_v1')
                """)
                await db.commit()
        except Exception as e:
            # Migration failed, but don't block startup
            print(f"[Migration] API call log cleanup failed: {e}")
            pass

        # API rate limits table - stores custom rate limits for APIs
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_rate_limits (
                api_name TEXT PRIMARY KEY,
                requests_limit INTEGER NOT NULL,
                period_seconds INTEGER NOT NULL DEFAULT 86400,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # User settings table for storing per-user configuration (demo flags, preferences, etc.)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER NOT NULL,
                setting_key TEXT NOT NULL,
                setting_value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                PRIMARY KEY (user_id, setting_key),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Security settings table for SSL/HTTPS configuration (system-wide)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS security_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                ssl_mode TEXT DEFAULT 'http',
                cert_path TEXT,
                key_path TEXT,
                cert_type TEXT,
                cert_expires_at TIMESTAMP,
                pending_mode TEXT,
                restart_required INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
            )
        """)

        # NFT Scheduler state table - tracks scheduler status (single row)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS nft_scheduler_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER DEFAULT 0,
                started_at TIMESTAMP,
                last_update TIMESTAMP,
                total_updates INTEGER DEFAULT 0,
                successful_updates INTEGER DEFAULT 0,
                failed_updates INTEGER DEFAULT 0,
                last_error TEXT,
                rate_limited_until TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Insert default row if not exists
        await db.execute("""
            INSERT OR IGNORE INTO nft_scheduler_state (id, enabled)
            VALUES (1, 0)
        """)

        # NFT Scheduler collections - tracks which NFT collections to monitor
        await db.execute("""
            CREATE TABLE IF NOT EXISTS nft_scheduler_collections (
                policy_id TEXT PRIMARY KEY,
                collection_name TEXT,
                priority INTEGER DEFAULT 0,
                last_updated TIMESTAMP,
                update_count INTEGER DEFAULT 0,
                last_floor_price REAL,
                supply INTEGER,
                holders INTEGER,
                listings INTEGER,
                volume_24h REAL,
                volume_7d REAL,
                volume_30d REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_nft_scheduler_collections_priority
            ON nft_scheduler_collections(priority DESC, last_updated ASC)
        """)

        # NFT Scheduler API calls - tracks API usage for rate limiting
        await db.execute("""
            CREATE TABLE IF NOT EXISTS nft_scheduler_api_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                endpoint TEXT NOT NULL,
                policy_id TEXT,
                status_code INTEGER,
                called_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_nft_scheduler_api_calls_date
            ON nft_scheduler_api_calls(called_at)
        """)

        # Hidden tokens table - stores spam/unwanted tokens filtered by users
        await db.execute("""
            CREATE TABLE IF NOT EXISTS hidden_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                blockchain TEXT NOT NULL,
                token_address TEXT NOT NULL,
                token_symbol TEXT,
                token_name TEXT,
                reason TEXT DEFAULT 'spam',
                hidden_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                UNIQUE(user_id, blockchain, token_address),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_hidden_tokens_user
            ON hidden_tokens(user_id)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_hidden_tokens_blockchain
            ON hidden_tokens(user_id, blockchain)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_hidden_tokens_lookup
            ON hidden_tokens(user_id, blockchain, token_address)
        """)

        # Startup task throttling - prevents redundant API calls during frequent restarts
        await db.execute("""
            CREATE TABLE IF NOT EXISTS startup_tasks (
                task_name TEXT PRIMARY KEY,
                service_name TEXT NOT NULL,
                last_run TIMESTAMP NOT NULL,
                run_type TEXT DEFAULT 'auto',
                cooldown_minutes INTEGER DEFAULT 30,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_startup_tasks_service
            ON startup_tasks(service_name)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_startup_tasks_last_run
            ON startup_tasks(last_run)
        """)

        # Service rate limit tracking - manages rate limit recovery
        await db.execute("""
            CREATE TABLE IF NOT EXISTS service_rate_limits (
                service_name TEXT PRIMARY KEY,
                is_rate_limited INTEGER DEFAULT 0,
                rate_limited_until TIMESTAMP,
                rate_limit_count INTEGER DEFAULT 0,
                last_rate_limit TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_service_rate_limits_status
            ON service_rate_limits(is_rate_limited)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_service_rate_limits_until
            ON service_rate_limits(rate_limited_until)
        """)

        # V2 balance history — daily on-chain balance snapshots
        await db.execute("""
            CREATE TABLE IF NOT EXISTS balance_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                wallet_id INTEGER NOT NULL,
                blockchain TEXT NOT NULL,
                balance_date TEXT NOT NULL,
                native_amount REAL DEFAULT 0,
                native_symbol TEXT,
                native_price_usd REAL DEFAULT 0,
                native_value_usd REAL DEFAULT 0,
                token_value_usd REAL DEFAULT 0,
                total_value_usd REAL DEFAULT 0,
                data_source TEXT,
                metadata TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, wallet_id, balance_date)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_balance_history_user_date
            ON balance_history(user_id, balance_date)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_balance_history_wallet
            ON balance_history(user_id, wallet_id, balance_date)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_balance_history_user_date_blockchain
            ON balance_history(user_id, balance_date, blockchain)
        """)

        # V2 balance history collection jobs
        await db.execute("""
            CREATE TABLE IF NOT EXISTS balance_history_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                wallet_id INTEGER,
                blockchain TEXT,
                status TEXT DEFAULT 'running',
                progress INTEGER DEFAULT 0,
                step TEXT,
                total_items INTEGER DEFAULT 0,
                processed_items INTEGER DEFAULT 0,
                error_message TEXT,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_balance_history_jobs_user
            ON balance_history_jobs(user_id, started_at DESC)
        """)

        # ============================================================================
        # WALLET SOURCES REGISTRY (V2 per-wallet history)
        # ============================================================================
        # Unifies on-chain wallets and off-chain "virtual wallets" (exchanges,
        # staking, DeFi, NFTs) under one registry for per-wallet balance tracking.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS wallet_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                source_type TEXT NOT NULL,
                source_key TEXT NOT NULL,
                chain TEXT,
                label TEXT,
                wallet_id INTEGER,
                is_active INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, source_type, source_key)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_wallet_sources_user
            ON wallet_sources(user_id, is_active)
        """)

        # ============================================================================
        # WALLET DAILY BALANCES (V2 per-wallet history)
        # ============================================================================
        # Stores daily USD balance for each wallet source. Portfolio total is
        # SUM(value_usd) across all sources for a given date.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS wallet_daily_balances (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                source_id INTEGER NOT NULL REFERENCES wallet_sources(id),
                date TEXT NOT NULL,
                value_usd REAL NOT NULL DEFAULT 0,
                metadata TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(source_id, date)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_wdb_user_date
            ON wallet_daily_balances(user_id, date)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_wdb_source_date
            ON wallet_daily_balances(source_id, date)
        """)

        # ============================================================================
        # ON-CHAIN TRANSACTION HISTORY (V1 chain-specific fetchers)
        # ============================================================================
        await db.execute("""
            CREATE TABLE IF NOT EXISTS transaction_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                wallet_id INTEGER NOT NULL,
                blockchain TEXT NOT NULL,
                tx_hash TEXT NOT NULL,
                tx_time TIMESTAMP,
                direction TEXT,
                amount TEXT,
                token_symbol TEXT,
                token_name TEXT,
                from_address TEXT,
                to_address TEXT,
                fee TEXT,
                status TEXT DEFAULT 'confirmed',
                metadata TEXT,
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, wallet_id, blockchain, tx_hash, token_symbol),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (wallet_id) REFERENCES wallets(id) ON DELETE CASCADE
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_txhist_user
            ON transaction_history(user_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_txhist_wallet
            ON transaction_history(wallet_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_txhist_time
            ON transaction_history(tx_time DESC)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_txhist_blockchain
            ON transaction_history(user_id, blockchain)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_txhist_user_status_direction
            ON transaction_history(user_id, status, direction)
        """)

        # ============================================================================
        # EXCHANGE TRANSACTIONS (CEX full history: buys, sells, sends, receives, etc.)
        # ============================================================================
        await db.execute("""
            CREATE TABLE IF NOT EXISTS exchange_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                exchange TEXT NOT NULL,
                tx_id TEXT NOT NULL,
                tx_type TEXT NOT NULL,
                status TEXT DEFAULT 'completed',
                tx_time TIMESTAMP NOT NULL,
                amount TEXT,
                token_symbol TEXT,
                native_amount TEXT,
                native_currency TEXT DEFAULT 'USD',
                fee TEXT,
                fee_currency TEXT,
                from_address TEXT,
                to_address TEXT,
                network_hash TEXT,
                metadata TEXT,
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, exchange, tx_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exchange_tx_user
            ON exchange_transactions(user_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exchange_tx_time
            ON exchange_transactions(tx_time DESC)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exchange_tx_exchange
            ON exchange_transactions(exchange)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exchange_tx_type
            ON exchange_transactions(tx_type)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exchange_tx_token
            ON exchange_transactions(token_symbol)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exchange_tx_user_status
            ON exchange_transactions(user_id, status)
        """)

        # P&L: Cost basis lots
        await db.execute("""
            CREATE TABLE IF NOT EXISTS cost_basis_lots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_symbol TEXT NOT NULL,
                acquisition_date TIMESTAMP NOT NULL,
                acquisition_type TEXT NOT NULL DEFAULT 'buy',
                acquisition_source TEXT,
                quantity REAL NOT NULL,
                cost_per_unit_usd REAL NOT NULL DEFAULT 0,
                remaining_quantity REAL NOT NULL,
                tx_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_cost_basis_user_token
            ON cost_basis_lots(user_id, token_symbol)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_cost_basis_date
            ON cost_basis_lots(acquisition_date)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_cost_basis_user_token_remaining
            ON cost_basis_lots(user_id, token_symbol, remaining_quantity)
            WHERE remaining_quantity > 0
        """)

        # P&L: Realized gains
        await db.execute("""
            CREATE TABLE IF NOT EXISTS realized_gains (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_symbol TEXT NOT NULL,
                disposal_date TIMESTAMP NOT NULL,
                disposal_type TEXT NOT NULL DEFAULT 'sell',
                quantity REAL NOT NULL,
                proceeds_usd REAL NOT NULL DEFAULT 0,
                cost_basis_usd REAL NOT NULL DEFAULT 0,
                gain_loss_usd REAL NOT NULL DEFAULT 0,
                holding_period TEXT,
                lot_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (lot_id) REFERENCES cost_basis_lots(id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_realized_gains_user_token
            ON realized_gains(user_id, token_symbol)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_realized_gains_date
            ON realized_gains(disposal_date DESC)
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_realized_gains_user_token_date
            ON realized_gains(user_id, token_symbol, disposal_date DESC)
        """)

        # P&L: Asset P&L summary (materialized view for fast reads)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS asset_pnl_summary (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_symbol TEXT NOT NULL,
                total_invested_usd REAL NOT NULL DEFAULT 0,
                current_value_usd REAL NOT NULL DEFAULT 0,
                unrealized_gain_usd REAL NOT NULL DEFAULT 0,
                realized_gain_usd REAL NOT NULL DEFAULT 0,
                avg_cost_basis_usd REAL NOT NULL DEFAULT 0,
                total_quantity REAL NOT NULL DEFAULT 0,
                last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, token_symbol),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_pnl_summary_user
            ON asset_pnl_summary(user_id)
        """)

        # Portfolio positions: quantity-first store (never expires, only overwritten)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS portfolio_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                quantity REAL NOT NULL DEFAULT 0,
                source_type TEXT NOT NULL,
                source_detail TEXT DEFAULT '',
                chain TEXT DEFAULT '',
                last_price_usd REAL DEFAULT 0,
                last_value_usd REAL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, symbol, source_type, source_detail),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_pp_user
            ON portfolio_positions(user_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_pp_user_source
            ON portfolio_positions(user_id, source_type)
        """)

        await db.commit()

        # Apply tracked sequential migrations (indexes, future schema updates)
        from db_migrations import run_registered_migrations
        await run_registered_migrations(db)

        # Update query planner statistics after schema/index creation
        await db.execute("ANALYZE")

async def get_db():
    """Get database connection configured with busy_timeout and WAL-friendly pragmas."""
    db = await aiosqlite.connect(DATABASE_PATH, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
    db.row_factory = aiosqlite.Row
    await configure_sqlite_connection(db)
    return db

async def save_wallet(address: str, blockchain: str, label: str = None, user_id: int = None,
                       is_auto_label: bool = False):
    """Save or update a wallet in the database.

    Args:
        address: Wallet address
        blockchain: Blockchain name (cardano, bitcoin, ethereum, etc.)
        label: Optional label for the wallet
        user_id: User ID (defaults to current user from context)
        is_auto_label: True if `label` was generated by ABCT itself (e.g.
            stake-key rediscovery's "Discovered (...)") rather than typed by
            the user -- used by canonical-wallet-per-stake-key selection
            (ABCT-CARDANO-ACCOUNT-LEVEL-20260919) to prefer a user's own
            label over an auto-generated one. Only applied on INSERT; an
            existing wallet's label_is_auto is left as whatever it already
            was, since save_wallet() is also used for plain re-labeling.
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        # Check if wallet already exists for this user
        cursor = await db.execute(
            "SELECT id, label FROM wallets WHERE user_id = ? AND address = ? AND blockchain = ?",
            (user_id, address, blockchain)
        )
        existing = await cursor.fetchone()

        if existing:
            # Update existing wallet
            new_label = label if label else existing['label']
            await db.execute(
                "UPDATE wallets SET label = ?, updated_at = ? WHERE id = ?",
                (new_label, datetime.now(), existing['id'])
            )
        else:
            # Insert new wallet
            await db.execute(
                "INSERT INTO wallets (user_id, address, blockchain, label, label_is_auto, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, address, blockchain, label, 1 if is_auto_label else 0, datetime.now())
            )
        await db.commit()

async def get_all_wallets(user_id: int = None):
    """Get all wallets for a user.

    Args:
        user_id: User ID (defaults to current user from context)

    Returns:
        List of wallet records
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute(
                "SELECT * FROM wallets WHERE user_id = ? ORDER BY blockchain, id",
                (user_id,)
            )
        else:
            # Fallback for backward compatibility during migration
            cursor = await db.execute("SELECT * FROM wallets ORDER BY blockchain, id")
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def _has_users_table(db: aiosqlite.Connection) -> bool:
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users' LIMIT 1"
    )
    return (await cursor.fetchone()) is not None


async def get_wallets_due_for_bgsync(bucket: int, bucket_count: int, skip_recent_minutes: int):
    """Wallets due for a background balance sync this cycle (ABCT-BGSYNC-20260919).

    Explicitly queries across ALL non-demo users -- deliberately does NOT go through
    get_all_wallets()'s get_current_user_id() fallback, since that's a
    process-global mutable (not a per-request contextvar) and this is a
    background job with no request context to scope to. Demo accounts
    (users.is_demo = 1 or username = 'demo') are always excluded so synthetic
    addresses never hit external blockchain RPCs.

    A wallet is due when (wallet_id % bucket_count) == bucket AND its most
    recent balances row (if any) is older than skip_recent_minutes -- a
    wallet with no balances row yet (never synced) is always due.
    """
    cutoff = datetime.now() - timedelta(minutes=skip_recent_minutes)
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if await _has_users_table(db):
            cursor = await db.execute("""
                SELECT w.*
                FROM wallets w
                LEFT JOIN users u ON u.id = w.user_id
                WHERE (w.id % ?) = ?
                AND COALESCE(u.is_demo, 0) = 0
                AND LOWER(COALESCE(u.username, '')) != 'demo'
                AND NOT EXISTS (
                    SELECT 1 FROM balances b
                    WHERE b.wallet_id = w.id
                    AND b.updated_at > ?
                )
                ORDER BY w.id
            """, (bucket_count, bucket, cutoff))
        else:
            cursor = await db.execute("""
                SELECT w.*
                FROM wallets w
                WHERE (w.id % ?) = ?
                AND NOT EXISTS (
                    SELECT 1 FROM balances b
                    WHERE b.wallet_id = w.id
                    AND b.updated_at > ?
                )
                ORDER BY w.id
            """, (bucket_count, bucket, cutoff))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def count_wallets_in_bucket(bucket: int, bucket_count: int) -> int:
    """Total non-demo wallets in a given bgsync bucket, regardless of recency --
    used alongside get_wallets_due_for_bgsync() to report an accurate
    skipped-as-recent count for cycle observability (ABCT-BGSYNC-20260919)."""
    async with connect_db() as db:
        if await _has_users_table(db):
            cursor = await db.execute("""
                SELECT COUNT(*)
                FROM wallets w
                LEFT JOIN users u ON u.id = w.user_id
                WHERE (w.id % ?) = ?
                AND COALESCE(u.is_demo, 0) = 0
                AND LOWER(COALESCE(u.username, '')) != 'demo'
            """, (bucket_count, bucket))
        else:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM wallets WHERE (id % ?) = ?", (bucket_count, bucket)
            )
        row = await cursor.fetchone()
        return row[0] if row else 0


async def get_all_cardano_wallets() -> list:
    """Every registered Cardano wallet across every user
    (ABCT-STAKE-REDISCOVERY-20260919) -- explicit, not routed through
    get_all_wallets()'s get_current_user_id() fallback, for the same reason
    get_wallets_due_for_bgsync() isn't: this is a background job with no
    request context, and that fallback is process-global mutable state."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM wallets WHERE blockchain = 'cardano' ORDER BY user_id, id"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def set_wallet_stake_address(wallet_id: int, stake_address: str) -> None:
    """Persist a resolved stake key onto a wallet row
    (ABCT-CARDANO-ACCOUNT-LEVEL-20260919). A payment address's stake
    credential never changes, so once set this never needs re-resolving --
    callers should check the existing value before calling this again."""
    async with connect_db() as db:
        await db.execute(
            "UPDATE wallets SET stake_address = ? WHERE id = ?",
            (stake_address, wallet_id),
        )
        await db.commit()


async def get_stake_group_wallets(user_id: int, stake_address: str) -> list:
    """Every wallet row sharing this (user, stake_address) group, ordered so
    the FIRST row is always the canonical one (ABCT-CARDANO-ACCOUNT-LEVEL-
    20260919):
      1. Prefer a user-set label over an auto-generated one
         (label_is_auto = 0 first).
      2. Among those, prefer a row that actually HAS a label over one with
         none -- most of a stake group's addresses are typically unlabeled
         (only the one the user actually named, e.g. "vault", isn't), and
         label_is_auto = 0 alone doesn't distinguish "unlabeled" from
         "user-labeled".
      3. Tiebreak on lowest wallet id.
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT * FROM wallets
            WHERE user_id = ? AND stake_address = ?
            ORDER BY
                COALESCE(label_is_auto, 0) ASC,
                CASE WHEN label IS NOT NULL AND label != '' THEN 0 ELSE 1 END ASC,
                id ASC
        """, (user_id, stake_address))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def get_wallet_by_address(address: str, blockchain: str = None, user_id: int = None):
    """Get a wallet by its address for a specific user.

    Args:
        address: Wallet address
        blockchain: Optional blockchain filter
        user_id: User ID (defaults to current user from context)

    Returns:
        Wallet record or None
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            if blockchain:
                cursor = await db.execute(
                    "SELECT * FROM wallets WHERE user_id = ? AND address = ? AND blockchain = ?",
                    (user_id, address, blockchain)
                )
            else:
                cursor = await db.execute(
                    "SELECT * FROM wallets WHERE user_id = ? AND address = ?",
                    (user_id, address)
                )
        else:
            # Fallback for backward compatibility during migration
            if blockchain:
                cursor = await db.execute(
                    "SELECT * FROM wallets WHERE address = ? AND blockchain = ?",
                    (address, blockchain)
                )
            else:
                cursor = await db.execute("SELECT * FROM wallets WHERE address = ?", (address,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_wallets_by_address(address: str):
    """Get all wallets with a given address (across all blockchains)."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM wallets WHERE address = ?", (address,))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def update_wallet_ada_handle(wallet_id: int, ada_handle: Optional[str]):
    """Update the ADA Handle for a wallet.

    Args:
        wallet_id: Wallet ID
        ada_handle: The handle text (e.g., '$chriscata') or None to clear
    """
    async with connect_db() as db:
        await db.execute(
            "UPDATE wallets SET ada_handle = ?, updated_at = ? WHERE id = ?",
            (ada_handle, datetime.now(), wallet_id)
        )
        await db.commit()


async def save_balance(wallet_id: int, amount: str, unit: str, user_id: int = None):
    """Save or update the balance for a wallet.

    ABCT-BALANCE-ATOMIC-20260919: replaces any existing balance row(s) for
    this wallet_id and inserts the new one on a single connection/single
    commit, so a concurrent reader (get_wallet_balance, get_wallet_balances_bulk)
    can never observe a transient state where this wallet has zero balance
    rows. Callers should no longer call clear_wallet_balances() separately
    before this -- that used to run on its own connection/commit, leaving
    exactly that zero-row window open between the two commits.

    ABCT-BALANCE-GUARD-20260919: also compares the incoming value against
    whatever was previously stored and flags (logs + persists) a change past
    BALANCE_ANOMALY_PCT_THRESHOLD. This NEVER blocks or alters the write --
    see the guard's own docstring/config comment for why a large legitimate
    change must look identical to a bug from here and must still be saved.
    """
    previous_amount = None
    async with connect_db() as db:
        # Get user_id from wallet if not provided
        if user_id is None:
            cursor = await db.execute("SELECT user_id FROM wallets WHERE id = ?", (wallet_id,))
            row = await cursor.fetchone()
            if row:
                user_id = row[0]
            else:
                raise ValueError(f"Wallet {wallet_id} not found")

        # Read whatever is currently stored BEFORE clearing it -- this is the
        # anomaly guard's "before" value. Read-only, does not affect the
        # atomicity of the clear+insert below.
        cursor = await db.execute(
            "SELECT amount FROM balances WHERE wallet_id = ?", (wallet_id,)
        )
        prev_row = await cursor.fetchone()
        if prev_row is not None:
            previous_amount = prev_row[0]

        # Clear any existing row(s) for this wallet first -- same connection,
        # not yet committed, so this and the insert below are atomic together.
        await db.execute("DELETE FROM balances WHERE wallet_id = ?", (wallet_id,))

        await db.execute("""
            INSERT INTO balances (wallet_id, user_id, amount, unit, updated_at)
            VALUES (?, ?, ?, ?, ?)
        """, (wallet_id, user_id, amount, unit, datetime.now()))
        await db.commit()

    # Anomaly check happens AFTER the write has already committed -- alert,
    # never block. A failure in here must never look like a failed save.
    try:
        await _check_balance_anomaly(wallet_id, user_id, unit, previous_amount, amount)
    except Exception as e:
        logger.warning(f"Balance anomaly check failed for wallet {wallet_id} (write already saved): {e}")


async def _check_balance_anomaly(wallet_id: int, user_id: int, unit: str,
                                  previous_amount, new_amount) -> None:
    """Flag a large change in a wallet's balance (ABCT-BALANCE-GUARD-20260919).

    Skips: no previous value (first-ever write for this wallet), or previous
    value of exactly 0 (a wallet going from empty to funded is not an
    anomaly, it's the normal first-funding case -- and the percentage of a
    0 -> N change is undefined/infinite anyway).
    """
    if previous_amount is None:
        return
    try:
        old_val = float(previous_amount)
        new_val = float(new_amount)
    except (TypeError, ValueError):
        return
    if old_val == 0:
        return

    pct_change = (new_val - old_val) / old_val
    if abs(pct_change) < BALANCE_ANOMALY_PCT_THRESHOLD:
        return

    blockchain = None
    async with connect_db() as db:
        cursor = await db.execute("SELECT blockchain FROM wallets WHERE id = ?", (wallet_id,))
        row = await cursor.fetchone()
        if row:
            blockchain = row[0]

        await db.execute("""
            INSERT INTO balance_anomalies
                (wallet_id, user_id, blockchain, unit, old_value, new_value, pct_change, detected_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (wallet_id, user_id, blockchain, unit, str(previous_amount), str(new_amount),
              pct_change, datetime.now()))
        await db.commit()

    logger.warning(
        f"Balance anomaly: wallet {wallet_id} ({blockchain}) {unit} changed "
        f"{old_val} -> {new_val} ({pct_change:+.1%}) -- write was NOT blocked, "
        f"flagged for review only."
    )


async def get_recent_balance_anomalies(user_id: int, limit: int = 20) -> list:
    """Recent balance anomalies for a user, newest first (ABCT-BALANCE-GUARD-
    20260919) -- so a flagged change is discoverable via an API call rather
    than requiring a direct DB query."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT ba.*, w.label, w.address
            FROM balance_anomalies ba
            LEFT JOIN wallets w ON w.id = ba.wallet_id
            WHERE ba.user_id = ?
            ORDER BY ba.detected_at DESC
            LIMIT ?
        """, (user_id, limit))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def record_stake_rediscovery_addition(user_id: int, stake_address: str,
                                             address: str, wallet_id: int) -> None:
    """Persist one auto-added address (ABCT-STAKE-REDISCOVERY-20260919)."""
    async with connect_db() as db:
        await db.execute("""
            INSERT INTO stake_rediscovery_additions
                (user_id, stake_address, address, wallet_id, added_at)
            VALUES (?, ?, ?, ?, ?)
        """, (user_id, stake_address, address, wallet_id, datetime.now()))
        await db.commit()


async def get_recent_stake_rediscovery_additions(user_id: int, limit: int = 50) -> list:
    """Recent auto-added addresses for a user, newest first."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT * FROM stake_rediscovery_additions
            WHERE user_id = ?
            ORDER BY added_at DESC
            LIMIT ?
        """, (user_id, limit))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def clear_wallet_balances(wallet_id: int):
    """Clear existing balances for a wallet.

    ABCT-BALANCE-ATOMIC-20260919: no longer called before save_balance() --
    save_balance() now clears+inserts atomically on its own. Kept for any
    external/ad-hoc use (e.g. wallet deletion flows) that genuinely wants to
    clear balances without immediately writing a new one; flagged to the
    team rather than removed since nothing in this codebase calls it as of
    this change (all former call sites were the redundant pre-save clear).
    """
    async with connect_db() as db:
        await db.execute("DELETE FROM balances WHERE wallet_id = ?", (wallet_id,))
        await db.commit()


async def try_acquire_scheduler_lock(lock_name: str, holder: str, ttl_seconds: int) -> bool:
    """Attempt to acquire a cross-process advisory lock (ABCT-BGSYNC-20260919).

    Backed by the scheduler_locks table so it works correctly across
    multiple OS processes sharing this SQLite file (e.g. if the app were
    ever run with more than one uvicorn/gunicorn worker) -- an in-memory
    guard (a plain asyncio.Lock or APScheduler's max_instances=1) only
    protects against overlap *within* one process.

    Atomic: the UPDATE only fires if no row exists yet, or the existing
    row's lease has expired (a crashed holder self-heals after ttl_seconds
    instead of blocking forever). Returns True iff this call is the one
    that ends up holding the lock afterward.
    """
    now = datetime.now()
    expires_at = now + timedelta(seconds=ttl_seconds)
    async with connect_db() as db:
        await db.execute("""
            INSERT INTO scheduler_locks (lock_name, holder, acquired_at, expires_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(lock_name) DO UPDATE SET
                holder = excluded.holder,
                acquired_at = excluded.acquired_at,
                expires_at = excluded.expires_at
            WHERE scheduler_locks.expires_at < excluded.acquired_at
        """, (lock_name, holder, now, expires_at))
        await db.commit()

        cursor = await db.execute(
            "SELECT holder FROM scheduler_locks WHERE lock_name = ?", (lock_name,)
        )
        row = await cursor.fetchone()
        return bool(row) and row[0] == holder


async def release_scheduler_lock(lock_name: str, holder: str) -> None:
    """Release a lock acquired via try_acquire_scheduler_lock, but only if
    this holder still owns it (a no-op if the lease already expired and was
    stolen by someone else -- never release a lock we don't actually hold)."""
    async with connect_db() as db:
        await db.execute(
            "DELETE FROM scheduler_locks WHERE lock_name = ? AND holder = ?",
            (lock_name, holder),
        )
        await db.commit()


async def save_native_assets(wallet_id: int, assets: list, user_id: int = None):
    """Save native assets for a wallet.

    Cardano rows arriving with decimals 0/None take the authoritative metadata decimals
    (registry / Blockfrost / Koios, exact policy+name) when the metadata cache has them,
    so a wallet refresh can't re-introduce a stored 0 (see services/cardano_token_meta).
    """
    try:
        from services.cardano_token_meta import fill_asset_decimals
        await fill_asset_decimals(assets)
    except Exception as e:  # metadata is an enhancement; never block saving balances
        logging.getLogger(__name__).debug(f"decimals fill skipped: {e}")
    async with connect_db() as db:
        # Get user_id from wallet if not provided
        if user_id is None:
            cursor = await db.execute("SELECT user_id FROM wallets WHERE id = ?", (wallet_id,))
            row = await cursor.fetchone()
            if row:
                user_id = row[0]
            else:
                raise ValueError(f"Wallet {wallet_id} not found")

        # Clear existing assets
        await db.execute("DELETE FROM native_assets WHERE wallet_id = ?", (wallet_id,))

        # Insert new assets
        for asset in assets:
            await db.execute("""
                INSERT INTO native_assets (wallet_id, user_id, asset_id, policy_id, asset_name, quantity, decimals, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                wallet_id,
                user_id,
                asset.get('asset_id', ''),
                asset.get('policy_id', ''),
                asset.get('asset_name', ''),
                asset.get('quantity', '0'),
                asset.get('decimals', 0),
                datetime.now()
            ))
        await db.commit()

async def get_wallet_assets(wallet_id: int):
    """Get all native assets for a wallet, excluding hidden spam tokens."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT na.*
            FROM native_assets na
            JOIN wallets w ON na.wallet_id = w.id
            LEFT JOIN hidden_tokens ht ON (
                na.user_id = ht.user_id
                AND w.blockchain = ht.blockchain
                AND (na.policy_id = ht.token_address OR na.asset_id = ht.token_address)
            )
            WHERE na.wallet_id = ?
            AND ht.id IS NULL
            ORDER BY na.asset_name
        """, (wallet_id,))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

async def get_wallet_balance(wallet_id: int):
    """Get the latest balance for a wallet."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM balances WHERE wallet_id = ? ORDER BY updated_at DESC LIMIT 1",
            (wallet_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_wallet_balances_bulk(wallet_ids: list):
    """Get the latest balance row for each wallet in a single query.

    Batched equivalent of calling get_wallet_balance() per wallet
    (id DESC breaks updated_at ties, which the single-row query leaves
    to SQLite's sort order).

    Returns:
        Dict mapping wallet_id -> balance row dict. Wallets with no
        balance rows are absent from the dict.
    """
    if not wallet_ids:
        return {}
    placeholders = ",".join("?" * len(wallet_ids))
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"""
            SELECT * FROM (
                SELECT b.*, ROW_NUMBER() OVER (
                    PARTITION BY b.wallet_id
                    ORDER BY b.updated_at DESC, b.id DESC
                ) AS rn
                FROM balances b
                WHERE b.wallet_id IN ({placeholders})
            )
            WHERE rn = 1
        """, list(wallet_ids))
        rows = await cursor.fetchall()
        result = {}
        for row in rows:
            record = dict(row)
            record.pop('rn', None)
            result[record['wallet_id']] = record
        return result


async def get_wallet_asset_counts_bulk(wallet_ids: list):
    """Count non-hidden native assets per wallet in a single query.

    Batched equivalent of len(get_wallet_assets(wallet_id)) — same
    hidden_tokens exclusion join.

    Returns:
        Dict mapping wallet_id -> asset count. Wallets with no assets
        are absent from the dict (treat missing as 0).
    """
    if not wallet_ids:
        return {}
    placeholders = ",".join("?" * len(wallet_ids))
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"""
            SELECT na.wallet_id, COUNT(*) AS asset_count
            FROM native_assets na
            JOIN wallets w ON na.wallet_id = w.id
            LEFT JOIN hidden_tokens ht ON (
                na.user_id = ht.user_id
                AND w.blockchain = ht.blockchain
                AND (na.policy_id = ht.token_address OR na.asset_id = ht.token_address)
            )
            WHERE na.wallet_id IN ({placeholders})
            AND ht.id IS NULL
            GROUP BY na.wallet_id
        """, list(wallet_ids))
        rows = await cursor.fetchall()
        return {row['wallet_id']: row['asset_count'] for row in rows}


async def update_wallet_label(address: str, label: str, blockchain: str = None):
    """Update the label for a wallet.

    If blockchain is provided, updates only the wallet for that chain.
    If not, updates all wallets with that address.
    """
    async with connect_db() as db:
        if blockchain:
            await db.execute("""
                UPDATE wallets SET label = ?, updated_at = ?
                WHERE address = ? AND blockchain = ?
            """, (label, datetime.now(), address, blockchain))
        else:
            await db.execute("""
                UPDATE wallets SET label = ?, updated_at = ?
                WHERE address = ?
            """, (label, datetime.now(), address))
        await db.commit()


async def update_wallet_label_for_user(wallet_id: int, user_id: int, label: str) -> int:
    """Set a wallet's label only if the wallet belongs to `user_id`.

    Returns the number of rows updated: 0 means the wallet does not exist OR is
    not this user's (callers answer 404 for both, so ids cannot be probed).
    """
    async with connect_db() as db:
        cursor = await db.execute(
            "UPDATE wallets SET label = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (label, datetime.now(), wallet_id, user_id),
        )
        await db.commit()
        return cursor.rowcount


async def update_wallet_label_by_address_for_user(address: str, user_id: int, label: str) -> int:
    """Like update_wallet_label(), but scoped to one user's wallets."""
    async with connect_db() as db:
        cursor = await db.execute(
            "UPDATE wallets SET label = ?, updated_at = ? WHERE address = ? AND user_id = ?",
            (label, datetime.now(), address, user_id),
        )
        await db.commit()
        return cursor.rowcount


async def delete_wallet(wallet_id: int):
    """Delete a wallet and all its associated data."""
    async with connect_db() as db:
        # Delete associated balances
        await db.execute("DELETE FROM balances WHERE wallet_id = ?", (wallet_id,))
        # Delete associated native assets
        await db.execute("DELETE FROM native_assets WHERE wallet_id = ?", (wallet_id,))
        # Delete the wallet
        await db.execute("DELETE FROM wallets WHERE id = ?", (wallet_id,))
        await db.commit()


# Cache functions
async def get_cache(key: str, user_id: Optional[int] = None):
    """Get a value from the cache if not expired.

    Args:
        key: Cache key
        user_id: User ID for user-specific cache, None for system-wide cache
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute(
                "SELECT value, expires_at FROM cache WHERE user_id = ? AND key = ?",
                (user_id, key)
            )
        else:
            cursor = await db.execute(
                "SELECT value, expires_at FROM cache WHERE user_id IS NULL AND key = ? ORDER BY id DESC LIMIT 1",
                (key,)
            )
        row = await cursor.fetchone()
        if row:
            expires_at = datetime.fromisoformat(row['expires_at'])
            if datetime.now() < expires_at:
                import json
                return json.loads(row['value'])
        return None


async def get_stale_cache(key: str, user_id: Optional[int] = None):
    """Get cached value even if expired (stale fallback).

    Returns (data, expires_at_iso) tuple, or (None, None) if no row exists.
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute(
                "SELECT value, expires_at FROM cache WHERE user_id = ? AND key = ?",
                (user_id, key)
            )
        else:
            cursor = await db.execute(
                "SELECT value, expires_at FROM cache WHERE user_id IS NULL AND key = ? ORDER BY id DESC LIMIT 1",
                (key,)
            )
        row = await cursor.fetchone()
        if row:
            import json
            return json.loads(row['value']), row['expires_at']
        return None, None


async def set_cache(key: str, value, ttl_seconds: int = 300, user_id: Optional[int] = None):
    """Set a value in the cache with TTL.

    Args:
        key: Cache key
        value: Value to cache (will be JSON serialized)
        ttl_seconds: Time to live in seconds
        user_id: User ID for user-specific cache, None for system-wide cache
    """
    import json
    expires_at = datetime.now() + timedelta(seconds=ttl_seconds)
    payload = json.dumps(value)
    async with connect_db() as db:
        if user_id is None:
            # SQLite treats NULLs as distinct in UNIQUE(user_id, key), so the
            # ON CONFLICT upsert below never fires for system-wide entries and
            # every write used to INSERT a new row, while get_cache() read the
            # oldest one. Update in place instead; insert only when absent.
            # (Updating every matching row also heals legacy duplicates.)
            cursor = await db.execute(
                "UPDATE cache SET value = ?, expires_at = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE user_id IS NULL AND key = ?",
                (payload, expires_at.isoformat(), key)
            )
            if cursor.rowcount == 0:
                await db.execute(
                    "INSERT INTO cache (user_id, key, value, expires_at) VALUES (NULL, ?, ?, ?)",
                    (key, payload, expires_at.isoformat())
                )
        else:
            await db.execute("""
                INSERT INTO cache (user_id, key, value, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, key) DO UPDATE SET
                    value = excluded.value,
                    expires_at = excluded.expires_at
            """, (user_id, key, payload, expires_at.isoformat()))
        await db.commit()


async def clear_cache(key_pattern: str = None, user_id: Optional[int] = None):
    """Clear cache entries. If pattern provided, only clear matching keys.

    Args:
        key_pattern: Optional pattern to match keys (uses LIKE)
        user_id: User ID to clear cache for, None clears system-wide cache, omit to clear all
    """
    async with connect_db() as db:
        if user_id is not None:
            # Clear user-specific cache
            if key_pattern:
                await db.execute("DELETE FROM cache WHERE user_id = ? AND key LIKE ?", (user_id, f"%{key_pattern}%"))
            else:
                await db.execute("DELETE FROM cache WHERE user_id = ?", (user_id,))
        elif key_pattern:
            # Clear all caches matching pattern
            await db.execute("DELETE FROM cache WHERE key LIKE ?", (f"%{key_pattern}%",))
        else:
            # Clear all caches
            await db.execute("DELETE FROM cache")
        await db.commit()


async def get_cache_status():
    """Get status of all cache entries."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT key, expires_at FROM cache ORDER BY key"
        )
        rows = await cursor.fetchall()
        now = datetime.now()
        return [
            {
                'key': row['key'],
                'expires_at': row['expires_at'],
                'expired': datetime.fromisoformat(row['expires_at']) < now
            }
            for row in rows
        ]


# Portfolio snapshot functions
async def save_portfolio_snapshot(snapshot_data: dict, user_id: int = None):
    """Save a portfolio snapshot for a user.

    Now supports hourly snapshots - uses snapshot_time as unique identifier.

    Args:
        snapshot_data: Snapshot data dictionary
        user_id: User ID (defaults to current user from context)
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        await db.execute("""
            INSERT INTO portfolio_snapshots (
                user_id, snapshot_date, snapshot_time, total_value_usd,
                ada_amount, ada_price, btc_amount, btc_price, eth_amount, eth_price,
                sol_amount, sol_price, matic_price,
                staking_value_usd, defi_value_usd, exchange_value_usd, nft_value_usd,
                tracked_tokens_value_usd,
                exchange_btc_amount, exchange_eth_amount, exchange_ada_amount,
                exchange_sol_amount, exchange_matic_amount,
                exchange_other_json, tracked_tokens_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, snapshot_time) DO UPDATE SET
                total_value_usd = excluded.total_value_usd,
                ada_amount = excluded.ada_amount,
                ada_price = excluded.ada_price,
                btc_amount = excluded.btc_amount,
                btc_price = excluded.btc_price,
                eth_amount = excluded.eth_amount,
                eth_price = excluded.eth_price,
                sol_amount = excluded.sol_amount,
                sol_price = excluded.sol_price,
                matic_price = excluded.matic_price,
                staking_value_usd = excluded.staking_value_usd,
                defi_value_usd = excluded.defi_value_usd,
                exchange_value_usd = excluded.exchange_value_usd,
                nft_value_usd = excluded.nft_value_usd,
                tracked_tokens_value_usd = excluded.tracked_tokens_value_usd,
                exchange_btc_amount = excluded.exchange_btc_amount,
                exchange_eth_amount = excluded.exchange_eth_amount,
                exchange_ada_amount = excluded.exchange_ada_amount,
                exchange_sol_amount = excluded.exchange_sol_amount,
                exchange_matic_amount = excluded.exchange_matic_amount,
                exchange_other_json = excluded.exchange_other_json,
                tracked_tokens_json = excluded.tracked_tokens_json
        """, (
            user_id,
            snapshot_data['snapshot_date'],
            snapshot_data['snapshot_time'],
            snapshot_data['total_value_usd'],
            snapshot_data.get('ada_amount', 0),
            snapshot_data.get('ada_price', 0),
            snapshot_data.get('btc_amount', 0),
            snapshot_data.get('btc_price', 0),
            snapshot_data.get('eth_amount', 0),
            snapshot_data.get('eth_price', 0),
            snapshot_data.get('sol_amount', 0),
            snapshot_data.get('sol_price', 0),
            snapshot_data.get('matic_price', 0),
            snapshot_data.get('staking_value_usd', 0),
            snapshot_data.get('defi_value_usd', 0),
            snapshot_data.get('exchange_value_usd', 0),
            snapshot_data.get('nft_value_usd', 0),
            snapshot_data.get('tracked_tokens_value_usd', 0),
            snapshot_data.get('exchange_btc_amount', 0),
            snapshot_data.get('exchange_eth_amount', 0),
            snapshot_data.get('exchange_ada_amount', 0),
            snapshot_data.get('exchange_sol_amount', 0),
            snapshot_data.get('exchange_matic_amount', 0),
            snapshot_data.get('exchange_other_json', '{}'),
            snapshot_data.get('tracked_tokens_json', '{}')
        ))
        await db.commit()


async def get_portfolio_history(days: int = 7, user_id: int = None, hourly: bool = False) -> list:
    """Get portfolio snapshots for a user.

    Args:
        days: Number of days of history to retrieve
        user_id: User ID (defaults to current user from context)
        hourly: If True, return all snapshots (hourly). If False, return one per day.

    Returns:
        List of snapshot records
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row

        if hourly:
            # Return all snapshots within the time range (for hourly charts)
            if user_id is not None:
                cursor = await db.execute("""
                    SELECT snapshot_date, total_value_usd, snapshot_time,
                           ada_amount, ada_price, btc_amount, btc_price, eth_amount, eth_price,
                           sol_amount, sol_price, COALESCE(matic_price, 0) as matic_price,
                           staking_value_usd, defi_value_usd, exchange_value_usd, nft_value_usd,
                           COALESCE(tracked_tokens_value_usd, 0) as tracked_tokens_value_usd,
                           COALESCE(exchange_btc_amount, 0) as exchange_btc_amount,
                           COALESCE(exchange_eth_amount, 0) as exchange_eth_amount,
                           COALESCE(exchange_ada_amount, 0) as exchange_ada_amount,
                           COALESCE(exchange_sol_amount, 0) as exchange_sol_amount,
                           COALESCE(exchange_matic_amount, 0) as exchange_matic_amount,
                           COALESCE(exchange_other_json, '{}') as exchange_other_json,
                           COALESCE(tracked_tokens_json, '{}') as tracked_tokens_json
                    FROM portfolio_snapshots
                    WHERE user_id = ? AND snapshot_time >= datetime('now', ?)
                    ORDER BY snapshot_time ASC
                """, (user_id, f'-{days} days'))
            else:
                cursor = await db.execute("""
                    SELECT snapshot_date, total_value_usd, snapshot_time,
                           ada_amount, ada_price, btc_amount, btc_price, eth_amount, eth_price,
                           sol_amount, sol_price, COALESCE(matic_price, 0) as matic_price,
                           staking_value_usd, defi_value_usd, exchange_value_usd, nft_value_usd,
                           COALESCE(tracked_tokens_value_usd, 0) as tracked_tokens_value_usd,
                           COALESCE(exchange_btc_amount, 0) as exchange_btc_amount,
                           COALESCE(exchange_eth_amount, 0) as exchange_eth_amount,
                           COALESCE(exchange_ada_amount, 0) as exchange_ada_amount,
                           COALESCE(exchange_sol_amount, 0) as exchange_sol_amount,
                           COALESCE(exchange_matic_amount, 0) as exchange_matic_amount,
                           COALESCE(exchange_other_json, '{}') as exchange_other_json,
                           COALESCE(tracked_tokens_json, '{}') as tracked_tokens_json
                    FROM portfolio_snapshots
                    WHERE snapshot_time >= datetime('now', ?)
                    ORDER BY snapshot_time ASC
                """, (f'-{days} days',))
        else:
            # Return one snapshot per day (for daily charts) - get the latest one for each day
            if user_id is not None:
                cursor = await db.execute("""
                    SELECT snapshot_date, total_value_usd, snapshot_time,
                           ada_amount, ada_price, btc_amount, btc_price, eth_amount, eth_price,
                           sol_amount, sol_price, COALESCE(matic_price, 0) as matic_price,
                           staking_value_usd, defi_value_usd, exchange_value_usd, nft_value_usd,
                           COALESCE(tracked_tokens_value_usd, 0) as tracked_tokens_value_usd,
                           COALESCE(exchange_btc_amount, 0) as exchange_btc_amount,
                           COALESCE(exchange_eth_amount, 0) as exchange_eth_amount,
                           COALESCE(exchange_ada_amount, 0) as exchange_ada_amount,
                           COALESCE(exchange_sol_amount, 0) as exchange_sol_amount,
                           COALESCE(exchange_matic_amount, 0) as exchange_matic_amount,
                           COALESCE(exchange_other_json, '{}') as exchange_other_json,
                           COALESCE(tracked_tokens_json, '{}') as tracked_tokens_json
                    FROM portfolio_snapshots
                    WHERE user_id = ? AND snapshot_date >= date('now', ?)
                    AND id IN (
                        SELECT id FROM portfolio_snapshots ps2
                        WHERE ps2.user_id = portfolio_snapshots.user_id
                        AND ps2.snapshot_date = portfolio_snapshots.snapshot_date
                        ORDER BY ps2.snapshot_time DESC
                        LIMIT 1
                    )
                    ORDER BY snapshot_date ASC
                """, (user_id, f'-{days} days'))
            else:
                cursor = await db.execute("""
                    SELECT snapshot_date, total_value_usd, snapshot_time,
                           ada_amount, ada_price, btc_amount, btc_price, eth_amount, eth_price,
                           sol_amount, sol_price, COALESCE(matic_price, 0) as matic_price,
                           staking_value_usd, defi_value_usd, exchange_value_usd, nft_value_usd,
                           COALESCE(tracked_tokens_value_usd, 0) as tracked_tokens_value_usd,
                           COALESCE(exchange_btc_amount, 0) as exchange_btc_amount,
                           COALESCE(exchange_eth_amount, 0) as exchange_eth_amount,
                           COALESCE(exchange_ada_amount, 0) as exchange_ada_amount,
                           COALESCE(exchange_sol_amount, 0) as exchange_sol_amount,
                           COALESCE(exchange_matic_amount, 0) as exchange_matic_amount,
                           COALESCE(exchange_other_json, '{}') as exchange_other_json,
                           COALESCE(tracked_tokens_json, '{}') as tracked_tokens_json
                    FROM portfolio_snapshots
                    WHERE snapshot_date >= date('now', ?)
                    AND id IN (
                        SELECT id FROM portfolio_snapshots ps2
                        WHERE ps2.snapshot_date = portfolio_snapshots.snapshot_date
                        ORDER BY ps2.snapshot_time DESC
                        LIMIT 1
                    )
                    ORDER BY snapshot_date ASC
                """, (f'-{days} days',))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def get_latest_snapshot_date(user_id: int = None) -> str:
    """Get the date of the most recent snapshot."""
    async with connect_db() as db:
        if user_id is not None:
            cursor = await db.execute(
                "SELECT snapshot_date FROM portfolio_snapshots WHERE user_id = ? ORDER BY snapshot_date DESC LIMIT 1",
                (user_id,)
            )
        else:
            cursor = await db.execute(
                "SELECT snapshot_date FROM portfolio_snapshots ORDER BY snapshot_date DESC LIMIT 1"
            )
        row = await cursor.fetchone()
        return row[0] if row else None


async def get_latest_snapshot_time(user_id: int = None) -> str:
    """Get the timestamp of the most recent snapshot."""
    async with connect_db() as db:
        if user_id is not None:
            cursor = await db.execute(
                "SELECT snapshot_time FROM portfolio_snapshots WHERE user_id = ? ORDER BY snapshot_date DESC LIMIT 1",
                (user_id,)
            )
        else:
            cursor = await db.execute(
                "SELECT snapshot_time FROM portfolio_snapshots ORDER BY snapshot_date DESC LIMIT 1"
            )
        row = await cursor.fetchone()
        return row[0] if row else None


# NFT floor price functions
async def save_nft_floor_price(price_data: dict):
    """Save an NFT collection floor price record."""
    async with connect_db() as db:
        await db.execute("""
            INSERT INTO nft_floor_prices (
                policy_id, collection_name, floor_price_ada, listings,
                supply, verified, source, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            price_data['policy_id'],
            price_data.get('collection_name'),
            price_data.get('floor_price_ada'),
            price_data.get('listings', 0),
            price_data.get('supply'),
            1 if price_data.get('verified') else 0,
            price_data.get('source'),
            price_data.get('fetched_at', datetime.now().isoformat())
        ))
        await db.commit()


async def get_latest_nft_floor_price(policy_id: str) -> dict:
    """Get the most recent floor price for a collection."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT * FROM nft_floor_prices
            WHERE policy_id = ?
            ORDER BY fetched_at DESC
            LIMIT 1
        """, (policy_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_all_nft_floor_prices() -> list:
    """Get latest floor price for all collections."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        # Get the most recent price for each policy_id
        cursor = await db.execute("""
            SELECT policy_id, collection_name, floor_price_ada, listings,
                   supply, verified, source, fetched_at
            FROM nft_floor_prices
            WHERE (policy_id, fetched_at) IN (
                SELECT policy_id, MAX(fetched_at)
                FROM nft_floor_prices
                GROUP BY policy_id
            )
            ORDER BY fetched_at DESC
        """)
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def get_collections_needing_price_update(max_age_days: int = 7, limit: int = 10) -> list:
    """
    Get policy IDs that need price updates, prioritizing:
    1. Collections with no price data at all
    2. Collections with partial data (no floor price)
    3. Collections with oldest complete price data

    Args:
        max_age_days: Consider data older than this as stale
        limit: Maximum number of collections to return

    Returns:
        List of policy_ids to fetch prices for
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        needs_update = []

        # Get all unique policy_ids from native_assets (NFTs have quantity=1)
        cursor = await db.execute("""
            SELECT DISTINCT policy_id FROM native_assets
            WHERE quantity = '1' AND policy_id IS NOT NULL AND policy_id != ''
        """)
        all_policies = set(row['policy_id'] for row in await cursor.fetchall())

        # Get policy_ids that have any price data
        cursor = await db.execute("""
            SELECT DISTINCT policy_id FROM nft_floor_prices
        """)
        policies_with_data = set(row['policy_id'] for row in await cursor.fetchall())

        # Priority 1: Collections with no data at all
        no_data_policies = list(all_policies - policies_with_data)
        needs_update.extend(no_data_policies[:limit])

        # Priority 2: Collections with partial data (no floor price yet)
        if len(needs_update) < limit:
            cursor = await db.execute("""
                SELECT DISTINCT policy_id FROM nft_floor_prices
                WHERE floor_price_ada IS NULL
                AND policy_id NOT IN ({})
            """.format(','.join('?' * len(needs_update)) if needs_update else "''"),
                needs_update if needs_update else []
            )
            for row in await cursor.fetchall():
                if len(needs_update) >= limit:
                    break
                if row['policy_id'] not in needs_update:
                    needs_update.append(row['policy_id'])

        # Priority 3: Collections with oldest data (stale)
        if len(needs_update) < limit:
            cutoff_date = (datetime.now() - timedelta(days=max_age_days)).isoformat()
            placeholders = ','.join('?' * len(needs_update)) if needs_update else "''"
            cursor = await db.execute("""
                SELECT policy_id, MAX(fetched_at) as last_fetch
                FROM nft_floor_prices
                WHERE policy_id NOT IN ({})
                AND floor_price_ada IS NOT NULL
                GROUP BY policy_id
                HAVING last_fetch < ?
                ORDER BY last_fetch ASC
                LIMIT ?
            """.format(placeholders),
                (needs_update if needs_update else []) + [cutoff_date, limit - len(needs_update)]
            )
            for row in await cursor.fetchall():
                if row['policy_id'] not in needs_update:
                    needs_update.append(row['policy_id'])

        return needs_update[:limit]


async def get_nft_price_stats() -> dict:
    """Get statistics about NFT price data coverage."""
    async with connect_db() as db:
        # Total unique collections in portfolio
        cursor = await db.execute("""
            SELECT COUNT(DISTINCT policy_id) as count FROM native_assets
            WHERE quantity = '1' AND policy_id IS NOT NULL AND policy_id != ''
        """)
        total_collections = (await cursor.fetchone())[0]

        # Collections with any data (even partial)
        cursor = await db.execute("""
            SELECT COUNT(DISTINCT policy_id) as count FROM nft_floor_prices
        """)
        collections_with_data = (await cursor.fetchone())[0]

        # Collections with actual floor prices
        cursor = await db.execute("""
            SELECT COUNT(DISTINCT policy_id) as count FROM nft_floor_prices
            WHERE floor_price_ada IS NOT NULL
        """)
        collections_with_floor_price = (await cursor.fetchone())[0]

        # Collections with recent price data (last 7 days)
        cutoff = (datetime.now() - timedelta(days=7)).isoformat()
        cursor = await db.execute("""
            SELECT COUNT(DISTINCT policy_id) as count FROM nft_floor_prices
            WHERE fetched_at > ? AND floor_price_ada IS NOT NULL
        """, (cutoff,))
        collections_recent = (await cursor.fetchone())[0]

        # Oldest and newest fetch times
        cursor = await db.execute("""
            SELECT MIN(fetched_at) as oldest, MAX(fetched_at) as newest
            FROM nft_floor_prices
        """)
        row = await cursor.fetchone()

        return {
            'total_collections': total_collections,
            'collections_with_data': collections_with_data,
            'collections_with_floor_price': collections_with_floor_price,
            'collections_recent_7d': collections_recent,
            'coverage_percent': round(collections_with_floor_price / total_collections * 100, 1) if total_collections > 0 else 0,
            'oldest_fetch': row[0],
            'newest_fetch': row[1]
        }


# Custom token functions
async def add_custom_token(token_data: dict, user_id: int = None) -> int:
    """Add a custom token for a user.

    Args:
        token_data: Token data dictionary
        user_id: User ID (defaults to current user from context)

    Returns:
        Token ID
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        cursor = await db.execute("""
            INSERT INTO custom_tokens (
                user_id, policy_id, asset_name, ticker, blockchain, quantity,
                decimals, label, token_name, price_usd, last_price_update
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, policy_id, asset_name) DO UPDATE SET
                quantity = excluded.quantity,
                label = COALESCE(excluded.label, custom_tokens.label),
                token_name = COALESCE(excluded.token_name, custom_tokens.token_name),
                price_usd = COALESCE(excluded.price_usd, custom_tokens.price_usd),
                last_price_update = COALESCE(excluded.last_price_update, custom_tokens.last_price_update),
                updated_at = CURRENT_TIMESTAMP
        """, (
            user_id,
            token_data['policy_id'],
            token_data.get('asset_name', ''),
            token_data.get('ticker'),
            token_data['blockchain'],
            str(token_data['quantity']),
            token_data.get('decimals', 0),
            token_data.get('label'),
            token_data.get('token_name'),
            token_data.get('price_usd'),
            datetime.now() if token_data.get('price_usd') else None
        ))
        await db.commit()
        return cursor.lastrowid


async def get_all_custom_tokens(user_id: int = None) -> list:
    """Get all custom tokens for a user.

    Args:
        user_id: User ID (defaults to current user from context)

    Returns:
        List of custom token records
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute("""
                SELECT * FROM custom_tokens
                WHERE user_id = ?
                ORDER BY blockchain, token_name, ticker
            """, (user_id,))
        else:
            # Fallback for backward compatibility
            cursor = await db.execute("""
                SELECT * FROM custom_tokens
                ORDER BY blockchain, token_name, ticker
            """)
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def get_custom_token_by_id(token_id: int, user_id: int = None) -> dict:
    """Get a custom token by ID for a user.

    Args:
        token_id: Token ID
        user_id: User ID (defaults to current user from context)

    Returns:
        Token record or None
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute(
                "SELECT * FROM custom_tokens WHERE id = ? AND user_id = ?",
                (token_id, user_id)
            )
        else:
            # Fallback for backward compatibility
            cursor = await db.execute(
                "SELECT * FROM custom_tokens WHERE id = ?",
                (token_id,)
            )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_custom_token_by_policy(policy_id: str, asset_name: str = '', user_id: int = None) -> dict:
    """Get a custom token by policy ID and asset name for a user.

    Args:
        policy_id: Token policy ID
        asset_name: Token asset name
        user_id: User ID (defaults to current user from context)

    Returns:
        Token record or None
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute(
                "SELECT * FROM custom_tokens WHERE user_id = ? AND policy_id = ? AND asset_name = ?",
                (user_id, policy_id, asset_name)
            )
        else:
            # Fallback for backward compatibility
            cursor = await db.execute(
                "SELECT * FROM custom_tokens WHERE policy_id = ? AND asset_name = ?",
                (policy_id, asset_name)
            )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def update_custom_token(token_id: int, updates: dict):
    """Update a custom token."""
    async with connect_db() as db:
        set_clauses = []
        values = []
        for key, value in updates.items():
            if key in ['quantity', 'label', 'token_name', 'price_usd', 'ticker', 'include_in_total']:
                set_clauses.append(f"{key} = ?")
                values.append(value)

        if 'price_usd' in updates:
            set_clauses.append("last_price_update = ?")
            values.append(datetime.now())

        set_clauses.append("updated_at = CURRENT_TIMESTAMP")
        values.append(token_id)

        await db.execute(f"""
            UPDATE custom_tokens
            SET {', '.join(set_clauses)}
            WHERE id = ?
        """, values)
        await db.commit()


async def delete_custom_token(token_id: int):
    """Delete a custom token."""
    async with connect_db() as db:
        await db.execute("DELETE FROM custom_tokens WHERE id = ?", (token_id,))
        await db.commit()


async def update_custom_token_prices(prices: dict):
    """Update prices for all custom tokens that have matching tickers."""
    async with connect_db() as db:
        for ticker, price in prices.items():
            await db.execute("""
                UPDATE custom_tokens
                SET price_usd = ?, last_price_update = ?
                WHERE UPPER(ticker) = UPPER(?)
            """, (price, datetime.now(), ticker))
        await db.commit()


# ============================================================================
# MANUAL STOCKS (WQ-0382) -- manual quantity + keyless public price feed.
# Separate from custom_tokens/crypto on purpose; see services/stock_data.py.
# ============================================================================

async def add_manual_stock(stock_data: dict, user_id: int = None) -> int:
    """Add (or replace quantity on) a manual stock holding for a user.

    Args:
        stock_data: {symbol, quantity, name?, cost_basis?, asset_class?,
                     price_usd?, prev_close_usd?, change_pct?, price_source?}
        user_id: User ID (defaults to current user from context)

    Returns:
        Row id.
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        await db.execute("""
            INSERT INTO manual_stocks (
                user_id, symbol, name, quantity, cost_basis, asset_class,
                price_usd, prev_close_usd, change_pct, price_source,
                last_price_update, description
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, symbol) DO UPDATE SET
                quantity = excluded.quantity,
                name = COALESCE(excluded.name, manual_stocks.name),
                cost_basis = COALESCE(excluded.cost_basis, manual_stocks.cost_basis),
                asset_class = COALESCE(excluded.asset_class, manual_stocks.asset_class),
                price_usd = COALESCE(excluded.price_usd, manual_stocks.price_usd),
                prev_close_usd = COALESCE(excluded.prev_close_usd, manual_stocks.prev_close_usd),
                change_pct = COALESCE(excluded.change_pct, manual_stocks.change_pct),
                price_source = COALESCE(excluded.price_source, manual_stocks.price_source),
                last_price_update = COALESCE(excluded.last_price_update, manual_stocks.last_price_update),
                description = COALESCE(excluded.description, manual_stocks.description),
                updated_at = CURRENT_TIMESTAMP
        """, (
            user_id,
            stock_data['symbol'].strip().upper(),
            stock_data.get('name'),
            float(stock_data['quantity']),
            stock_data.get('cost_basis'),
            stock_data.get('asset_class', 'stock'),
            stock_data.get('price_usd'),
            stock_data.get('prev_close_usd'),
            stock_data.get('change_pct'),
            stock_data.get('price_source'),
            datetime.now() if stock_data.get('price_usd') else None,
            stock_data.get('description'),
        ))
        # ON CONFLICT DO UPDATE leaves lastrowid unset on the conflict path,
        # so resolve the row explicitly -- an add over an existing symbol
        # must still return that row's id.
        symbol = stock_data['symbol'].strip().upper()
        cursor = await db.execute(
            "SELECT id FROM manual_stocks WHERE user_id = ? AND symbol = ?",
            (user_id, symbol),
        )
        row = await cursor.fetchone()
        await db.commit()
        return row[0] if row else None


async def get_all_manual_stocks(user_id: int = None) -> list:
    """All manual stock holdings for a user."""
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT * FROM manual_stocks
            WHERE user_id = ?
            ORDER BY symbol
        """, (user_id,))
        return [dict(row) for row in await cursor.fetchall()]


async def get_manual_stock_by_id(stock_id: int, user_id: int = None) -> dict:
    """One manual stock holding by id (scoped to the user)."""
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM manual_stocks WHERE id = ? AND user_id = ?",
            (stock_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_manual_stock_by_symbol(symbol: str, user_id: int = None) -> dict:
    """One manual stock holding by symbol (scoped to the user)."""
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM manual_stocks WHERE symbol = ? AND user_id = ?",
            (symbol.strip().upper(), user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def update_manual_stock(stock_id: int, updates: dict, user_id: int = None):
    """Update quantity/label-ish fields of a manual stock holding."""
    if user_id is None:
        user_id = get_current_user_id()

    allowed = {'quantity', 'name', 'cost_basis', 'asset_class',
               'include_in_total', 'price_usd', 'prev_close_usd',
               'change_pct', 'price_source', 'last_price_update',
               'description'}
    fields = {k: v for k, v in updates.items() if k in allowed}
    if not fields:
        return
    fields['updated_at'] = 'CURRENT_TIMESTAMP'
    sets = ", ".join(
        f"{k} = CURRENT_TIMESTAMP" if v == 'CURRENT_TIMESTAMP' else f"{k} = ?"
        for k, v in fields.items()
    )
    values = [v for v in fields.values() if v != 'CURRENT_TIMESTAMP'] + [stock_id, user_id]
    async with connect_db() as db:
        await db.execute(
            f"UPDATE manual_stocks SET {sets} WHERE id = ? AND user_id = ?",
            values,
        )
        await db.commit()


async def delete_manual_stock(stock_id: int, user_id: int = None):
    """Delete a manual stock holding (scoped to the user)."""
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        await db.execute(
            "DELETE FROM manual_stocks WHERE id = ? AND user_id = ?",
            (stock_id, user_id),
        )
        await db.commit()


async def get_tracked_stock_symbols() -> list:
    """Distinct symbols across ALL users' manual holdings (the scheduler's
    work list), with a suggested asset_class per symbol ('etf' wins a tie)."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT symbol,
                   CASE WHEN SUM(CASE WHEN asset_class = 'etf' THEN 1 ELSE 0 END) > 0
                        THEN 'etf' ELSE 'stock' END AS asset_class
            FROM manual_stocks
            GROUP BY symbol
            ORDER BY symbol
        """)
        return [dict(row) for row in await cursor.fetchall()]


async def apply_stock_prices(prices: dict):
    """Write fetched quotes onto every user's manual_stocks rows.

    Args:
        prices: {SYMBOL: {price_usd, prev_close_usd?, change_pct?, source}}
    Only symbols present in the dict are touched; a symbol the engine could
    not price keeps its last stored price (never zeroed).
    """
    now = datetime.now()
    async with connect_db() as db:
        for symbol, q in prices.items():
            await db.execute("""
                UPDATE manual_stocks
                SET price_usd = ?, prev_close_usd = ?, change_pct = ?,
                    price_source = ?, last_price_update = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE symbol = ?
            """, (
                q.get('price_usd'), q.get('prev_close_usd'),
                q.get('change_pct'), q.get('source'), now,
                symbol.strip().upper(),
            ))
        await db.commit()


async def upsert_stock_price_history(symbol: str, trade_date: str,
                                     fields: dict, source: str = None):
    """Insert-or-update one (symbol, trade_date) price row."""
    async with connect_db() as db:
        await db.execute("""
            INSERT INTO stock_price_history
                (symbol, trade_date, open, high, low, close, volume,
                 last_price, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(symbol, trade_date) DO UPDATE SET
                open = COALESCE(excluded.open, stock_price_history.open),
                high = COALESCE(excluded.high, stock_price_history.high),
                low = COALESCE(excluded.low, stock_price_history.low),
                close = COALESCE(excluded.close, stock_price_history.close),
                volume = COALESCE(excluded.volume, stock_price_history.volume),
                last_price = COALESCE(excluded.last_price, stock_price_history.last_price),
                source = COALESCE(excluded.source, stock_price_history.source),
                updated_at = CURRENT_TIMESTAMP
        """, (
            symbol.strip().upper(), trade_date,
            fields.get('open'), fields.get('high'), fields.get('low'),
            fields.get('close'), fields.get('volume'),
            fields.get('last_price'), source,
        ))
        await db.commit()


async def get_stock_price_history(symbol: str, days: int = 90) -> list:
    """Daily bars for one symbol, oldest first (up to `days` most recent)."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT * FROM (
                SELECT * FROM stock_price_history
                WHERE symbol = ?
                ORDER BY trade_date DESC LIMIT ?
            ) ORDER BY trade_date ASC
        """, (symbol.strip().upper(), days))
        return [dict(row) for row in await cursor.fetchall()]



# ============================================================================
# TOKEN METADATA FUNCTIONS
# ============================================================================

async def get_token_metadata(asset_id: str) -> dict:
    """Get cached token metadata by asset_id."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM token_metadata WHERE asset_id = ?",
            (asset_id,)
        )
        row = await cursor.fetchone()
        if row:
            return dict(row)
        return None


async def save_token_metadata(metadata: dict):
    """Save or update token metadata."""
    async with connect_db() as db:
        await db.execute("""
            INSERT INTO token_metadata (asset_id, policy_id, asset_name, ticker, name, decimals, logo_url, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_id) DO UPDATE SET
                policy_id = excluded.policy_id,
                asset_name = excluded.asset_name,
                ticker = COALESCE(excluded.ticker, token_metadata.ticker),
                name = COALESCE(excluded.name, token_metadata.name),
                decimals = excluded.decimals,
                logo_url = COALESCE(excluded.logo_url, token_metadata.logo_url),
                updated_at = excluded.updated_at
        """, (
            metadata.get('asset_id'),
            metadata.get('policy_id'),
            metadata.get('asset_name'),
            metadata.get('ticker'),
            metadata.get('name'),
            metadata.get('decimals', 0),
            metadata.get('logo_url'),
            datetime.now()
        ))
        await db.commit()


async def get_all_token_metadata() -> list:
    """Get all cached token metadata."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM token_metadata")
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def toggle_token_tracking(asset_id: str, track: bool) -> bool:
    """Toggle whether a token should be tracked for pricing."""
    async with connect_db() as db:
        # Check if token exists in metadata
        cursor = await db.execute(
            "SELECT asset_id FROM token_metadata WHERE asset_id = ?",
            (asset_id,)
        )
        exists = await cursor.fetchone()

        if exists:
            await db.execute(
                "UPDATE token_metadata SET track_for_pricing = ?, updated_at = ? WHERE asset_id = ?",
                (1 if track else 0, datetime.now(), asset_id)
            )
        else:
            # Create entry with just the asset_id and tracking flag
            await db.execute(
                "INSERT INTO token_metadata (asset_id, track_for_pricing, updated_at) VALUES (?, ?, ?)",
                (asset_id, 1 if track else 0, datetime.now())
            )
        await db.commit()
        return True


async def get_tracked_tokens() -> list:
    """Get all tokens that are marked for tracking."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM token_metadata WHERE track_for_pricing = 1"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


RETIRED_API_PROVIDERS = {"taptools": "TapTools service retired 2026-11-21"}


async def retire_api_providers() -> int:
    """Mark retired providers' stored api_settings rows disabled/retired. Idempotent, never deletes.

    The row (and any key the user saved) is kept as-is; only `enabled` and the last-test fields change,
    and only when they are not already in the retired state. Returns rows changed (0 on a re-run).
    """
    changed = 0
    async with connect_db() as db:
        for name, reason in RETIRED_API_PROVIDERS.items():
            try:
                cur = await db.execute(
                    "UPDATE api_settings SET enabled = 0, last_test_status = 'retired', last_test_message = ? "
                    "WHERE api_name = ? AND (enabled != 0 OR last_test_status IS NOT 'retired')",
                    (reason, name),
                )
                changed += cur.rowcount or 0
            except aiosqlite.OperationalError as e:  # table/columns absent on a very old DB
                logging.getLogger(__name__).debug(f"retire_api_providers skipped: {e}")
        await db.commit()
    return changed


async def update_native_asset_decimals(asset_id: str, decimals: int):
    """Update decimals for a native asset in all wallet records."""
    async with connect_db() as db:
        await db.execute(
            "UPDATE native_assets SET decimals = ? WHERE asset_id = ?",
            (decimals, asset_id)
        )
        await db.commit()


# ============ User Settings Functions ============

async def get_user_setting(user_id: int, key: str, default: str = None) -> Optional[str]:
    """Get a user setting value by key.

    Args:
        user_id: User ID
        key: Setting key
        default: Default value if not found

    Returns:
        Setting value as string, or default
    """
    async with connect_db() as db:
        cursor = await db.execute(
            "SELECT setting_value FROM user_settings WHERE user_id = ? AND setting_key = ?",
            (user_id, key)
        )
        row = await cursor.fetchone()
        return row[0] if row else default


async def set_user_setting(user_id: int, key: str, value: str):
    """Set a user setting value (upsert).

    Args:
        user_id: User ID
        key: Setting key
        value: Setting value as string
    """
    async with connect_db() as db:
        await db.execute(
            """INSERT INTO user_settings (user_id, setting_key, setting_value, updated_at)
               VALUES (?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(user_id, setting_key) DO UPDATE SET
                   setting_value = excluded.setting_value,
                   updated_at = CURRENT_TIMESTAMP""",
            (user_id, key, value)
        )
        await db.commit()


# ============ API Settings Functions ============

async def get_api_setting(api_name: str, user_id: int = None) -> dict:
    """Get API setting by name for a user.

    Args:
        api_name: API name
        user_id: User ID (defaults to current user from context)

    Returns:
        API setting record or None
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute(
                "SELECT * FROM api_settings WHERE user_id = ? AND api_name = ?",
                (user_id, api_name)
            )
        else:
            # Fallback for backward compatibility
            cursor = await db.execute(
                "SELECT * FROM api_settings WHERE api_name = ?",
                (api_name,)
            )
        row = await cursor.fetchone()
        if row:
            result = dict(row)
            for field in ('api_key', 'api_secret', 'api_passphrase'):
                if result.get(field):
                    result[field] = _decrypt_value(result[field])
            return result
        return None


async def get_all_api_settings(user_id: int = None) -> list:
    """Get all API settings for a user.

    Args:
        user_id: User ID (defaults to current user from context)

    Returns:
        List of API setting records
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute(
                "SELECT * FROM api_settings WHERE user_id = ?",
                (user_id,)
            )
        else:
            # Fallback for backward compatibility
            cursor = await db.execute("SELECT * FROM api_settings")
        rows = await cursor.fetchall()
        results = []
        for row in rows:
            result = dict(row)
            for field in ('api_key', 'api_secret', 'api_passphrase'):
                if result.get(field):
                    result[field] = _decrypt_value(result[field])
            results.append(result)
        return results


async def save_api_setting(api_name: str, api_key: str, enabled: bool = True, user_id: int = None,
                           api_secret: str = None, api_passphrase: str = None):
    """Save or update an API setting for a user.

    Args:
        api_name: API name
        api_key: API key
        enabled: Whether the API is enabled
        user_id: User ID (defaults to current user from context)
        api_secret: API secret (for exchange APIs)
        api_passphrase: API passphrase (for some exchange APIs)
    """
    if user_id is None:
        user_id = get_current_user_id()

    # Encrypt sensitive fields before storage
    enc_key = _encrypt_value(api_key)
    enc_secret = _encrypt_value(api_secret)
    enc_passphrase = _encrypt_value(api_passphrase)

    async with connect_db() as db:
        await db.execute("""
            INSERT INTO api_settings (user_id, api_name, api_key, api_secret, api_passphrase, enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, api_name) DO UPDATE SET
                api_key = excluded.api_key,
                api_secret = excluded.api_secret,
                api_passphrase = excluded.api_passphrase,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
        """, (user_id, api_name, enc_key, enc_secret, enc_passphrase, 1 if enabled else 0, datetime.now()))
        await db.commit()


async def update_api_enabled_status(api_name: str, enabled: bool, user_id: int = None):
    """Update only the enabled status of an API without changing the key.

    Args:
        api_name: API name
        enabled: Whether the API should be enabled
        user_id: User ID (defaults to current user from context)

    Returns:
        bool: True if updated successfully, False if API not configured
    """
    if user_id is None:
        user_id = get_current_user_id()

    logger.info(f"update_api_enabled_status: api_name={api_name}, enabled={enabled}, user_id={user_id}")

    async with connect_db() as db:
        # Check if API key exists first
        cursor = await db.execute("""
            SELECT api_key FROM api_settings
            WHERE user_id = ? AND api_name = ? AND api_key IS NOT NULL
        """, (user_id, api_name))
        row = await cursor.fetchone()

        logger.info(f"update_api_enabled_status: Query result for user_id={user_id}, api_name={api_name}: {row}")

        if not row:
            logger.warning(f"update_api_enabled_status: No API key found for user_id={user_id}, api_name={api_name}")
            return False  # Can't enable/disable if no key configured

        # Update only the enabled status
        await db.execute("""
            UPDATE api_settings
            SET enabled = ?, updated_at = ?
            WHERE user_id = ? AND api_name = ?
        """, (1 if enabled else 0, datetime.now(), user_id, api_name))
        await db.commit()
        return True


async def delete_api_setting(api_name: str, user_id: int = None):
    """Disable an API and clear its key for a user.

    Args:
        api_name: API name
        user_id: User ID (defaults to current user from context)
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        await db.execute("""
            INSERT INTO api_settings (user_id, api_name, api_key, enabled, updated_at)
            VALUES (?, ?, NULL, 0, ?)
            ON CONFLICT(user_id, api_name) DO UPDATE SET
                api_key = NULL,
                enabled = 0,
                updated_at = excluded.updated_at
        """, (user_id, api_name, datetime.now()))
        await db.commit()


async def get_api_key(api_name: str, user_id: int = None) -> str:
    """Get API key if enabled for a user.

    Args:
        api_name: API name
        user_id: User ID (defaults to current user from context)

    Returns:
        API key or empty string
    """
    setting = await get_api_setting(api_name, user_id)
    if setting and setting.get('enabled') and setting.get('api_key'):
        return setting['api_key']
    return ""


async def update_api_health(api_name: str, user_id: int, test_result: dict):
    """Update health check columns for an API setting.

    Args:
        api_name: API name
        user_id: User ID
        test_result: Dict with 'success', 'message', and optionally 'tested' keys
    """
    status = "ok" if test_result.get("success") else "fail"
    if not test_result.get("tested", True):
        status = None  # No test available — don't store status

    message = test_result.get("message", "")
    now = datetime.now().isoformat()

    async with connect_db() as db:
        await db.execute("""
            UPDATE api_settings
            SET last_test_status = ?, last_test_message = ?, last_tested_at = ?
            WHERE user_id = ? AND api_name = ?
        """, (status, message, now, user_id, api_name))
        await db.commit()


# ============ Security Settings Functions ============

async def get_security_settings(user_id: int = None) -> dict:
    """Get security settings for a user.

    Args:
        user_id: User ID (defaults to current user from context)

    Returns:
        Security settings record
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            cursor = await db.execute(
                "SELECT * FROM security_settings WHERE user_id = ?",
                (user_id,)
            )
        else:
            # Fallback for backward compatibility - get first record
            cursor = await db.execute(
                "SELECT * FROM security_settings LIMIT 1"
            )
        row = await cursor.fetchone()
        if row:
            return dict(row)
        # Return defaults if no row exists
        return {
            'user_id': user_id,
            'ssl_mode': 'http',
            'cert_path': None,
            'key_path': None,
            'cert_type': None,
            'cert_expires_at': None,
            'pending_mode': None,
            'restart_required': 0,
            'updated_at': None
        }


async def save_security_settings(
    ssl_mode: str,
    cert_path: str = None,
    key_path: str = None,
    cert_type: str = None,
    cert_expires_at: str = None,
    user_id: int = None
):
    """Save security settings for a user.

    Args:
        ssl_mode: SSL mode (http, https_self_signed, https_letsencrypt)
        cert_path: Path to certificate file
        key_path: Path to key file
        cert_type: Certificate type
        cert_expires_at: Certificate expiration timestamp
        user_id: User ID (defaults to current user from context)
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        await db.execute("""
            INSERT INTO security_settings (user_id, ssl_mode, cert_path, key_path, cert_type, cert_expires_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                ssl_mode = excluded.ssl_mode,
                cert_path = excluded.cert_path,
                key_path = excluded.key_path,
                cert_type = excluded.cert_type,
                cert_expires_at = excluded.cert_expires_at,
                pending_mode = NULL,
                restart_required = 0,
                updated_at = excluded.updated_at
        """, (user_id, ssl_mode, cert_path, key_path, cert_type, cert_expires_at, datetime.now()))
        await db.commit()


async def set_pending_mode(pending_mode: str, user_id: int = None):
    """Set pending mode change for a user (requires restart to take effect).

    Args:
        pending_mode: Pending SSL mode
        user_id: User ID (defaults to current user from context)
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        await db.execute("""
            UPDATE security_settings
            SET pending_mode = ?, restart_required = 1, updated_at = ?
            WHERE user_id = ?
        """, (pending_mode, datetime.now(), user_id))
        await db.commit()


async def clear_pending_mode(user_id: int = None):
    """Clear pending mode after restart for a user.

    Args:
        user_id: User ID (defaults to current user from context)
    """
    if user_id is None:
        user_id = get_current_user_id()

    async with connect_db() as db:
        await db.execute("""
            UPDATE security_settings
            SET pending_mode = NULL, restart_required = 0, updated_at = ?
            WHERE user_id = ?
        """, (datetime.now(), user_id))
        await db.commit()


# ============ API Usage Tracking Functions ============

async def record_api_call(api_name: str, period_seconds: int = 86400):
    """
    Record an API call for usage tracking.

    Stores individual call timestamps for accurate rolling window tracking.
    Also maintains legacy aggregated period counts for historical reporting.
    """
    async with connect_db() as db:
        now = datetime.now()

        # Insert into call log for rolling window tracking
        await db.execute("""
            INSERT INTO api_call_log (api_name, timestamp)
            VALUES (?, ?)
        """, (api_name, now.isoformat()))

        # Also update legacy aggregated table for historical reporting
        period_start = now.replace(
            hour=0, minute=0, second=0, microsecond=0
        ) if period_seconds == 86400 else now.replace(
            minute=0, second=0, microsecond=0
        ) if period_seconds == 3600 else now.replace(second=0, microsecond=0)

        period_end = period_start + timedelta(seconds=period_seconds)

        await db.execute("""
            INSERT INTO api_usage (api_name, period_start, period_end, call_count, updated_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(api_name, period_start) DO UPDATE SET
                call_count = call_count + 1,
                updated_at = excluded.updated_at
        """, (api_name, period_start.isoformat(), period_end.isoformat(), now.isoformat()))

        await db.commit()


async def get_api_usage(api_name: str, period_seconds: int = 86400) -> dict:
    """
    Get current API usage using a rolling time window.

    Uses api_call_log to count calls within the last N seconds from now.
    This provides accurate rolling window tracking (e.g., last 24 hours)
    instead of calendar day boundaries.

    Args:
        api_name: Name of the API
        period_seconds: Rolling window size in seconds (default: 86400 = 24 hours)

    Returns:
        dict with api_name, call_count, period_start, period_end
    """
    async with connect_db() as db:
        now = datetime.now()
        window_start = now - timedelta(seconds=period_seconds)

        cursor = await db.execute("""
            SELECT COUNT(*) as call_count, MAX(timestamp) as last_called
            FROM api_call_log
            WHERE api_name = ? AND timestamp >= ?
        """, (api_name, window_start.isoformat()))
        row = await cursor.fetchone()

        return {
            'api_name': api_name,
            'call_count': row[0] if row else 0,
            'last_called': row[1] if row and row[1] else None,
            'period_start': window_start.isoformat(),
            'period_end': now.isoformat()
        }


async def get_all_api_usage(period_seconds: int = 86400) -> list:
    """
    Get rolling window usage for all APIs that have been called.

    Uses api_call_log to count calls within the last N seconds from now.

    Args:
        period_seconds: Rolling window size in seconds (default: 86400 = 24 hours)

    Returns:
        List of dicts with api_name, call_count, and last_called timestamp
    """
    async with connect_db() as db:
        now = datetime.now()
        window_start = now - timedelta(seconds=period_seconds)

        cursor = await db.execute("""
            SELECT
                api_name,
                COUNT(*) as call_count,
                MAX(timestamp) as last_called
            FROM api_call_log
            WHERE timestamp >= ?
            GROUP BY api_name
            ORDER BY api_name
        """, (window_start.isoformat(),))
        rows = await cursor.fetchall()

        return [
            {
                'api_name': row[0],
                'call_count': row[1],
                'last_called': row[2] if row[2] else None
            }
            for row in rows
        ]


async def cleanup_old_api_call_logs(days_to_keep: int = 7):
    """
    Clean up old API call log entries to prevent table bloat.

    Removes entries older than the specified number of days.
    Should be called periodically (e.g., daily via cron or startup).

    Args:
        days_to_keep: Number of days of history to retain (default: 7)

    Returns:
        Number of rows deleted
    """
    async with connect_db() as db:
        cutoff_time = datetime.now() - timedelta(days=days_to_keep)

        cursor = await db.execute("""
            DELETE FROM api_call_log
            WHERE timestamp < ?
        """, (cutoff_time.isoformat(),))

        await db.commit()
        return cursor.rowcount


async def get_api_rate_limit(api_name: str) -> dict:
    """Get custom rate limit for an API."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM api_rate_limits WHERE api_name = ?",
            (api_name,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def save_api_rate_limit(api_name: str, requests_limit: int, period_seconds: int = 86400):
    """Save or update custom rate limit for an API."""
    async with connect_db() as db:
        await db.execute("""
            INSERT INTO api_rate_limits (api_name, requests_limit, period_seconds, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(api_name) DO UPDATE SET
                requests_limit = excluded.requests_limit,
                period_seconds = excluded.period_seconds,
                updated_at = excluded.updated_at
        """, (api_name, requests_limit, period_seconds, datetime.now()))
        await db.commit()


async def delete_api_rate_limit(api_name: str):
    """Delete custom rate limit for an API (reverts to default)."""
    async with connect_db() as db:
        await db.execute("DELETE FROM api_rate_limits WHERE api_name = ?", (api_name,))
        await db.commit()


async def get_all_api_rate_limits() -> list:
    """Get all custom rate limits."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM api_rate_limits")
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def cleanup_old_api_usage(days_to_keep: int = 30):
    """Remove API usage records older than specified days."""
    async with connect_db() as db:
        cutoff = (datetime.now() - timedelta(days=days_to_keep)).isoformat()
        await db.execute(
            "DELETE FROM api_usage WHERE period_end < ?",
            (cutoff,)
        )
        await db.commit()


# ============================================================================
# SESSION MANAGEMENT (Database-backed sessions for multi-process safety)
# ============================================================================

async def create_session(token: str, username: str, user_id: int, is_demo: bool, expires_minutes: int = 480):
    """
    Create a new session in the database.

    Args:
        token: Session token
        username: Username
        user_id: User ID
        is_demo: Whether this is a demo account
        expires_minutes: Session expiration time in minutes
    """
    async with connect_db() as db:
        expires = datetime.utcnow() + timedelta(minutes=expires_minutes)
        await db.execute(
            """INSERT OR REPLACE INTO sessions
               (token, username, user_id, is_demo, expires_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (token, username, user_id, is_demo, expires.isoformat(), datetime.utcnow().isoformat())
        )
        await db.commit()


async def get_session(token: str) -> Optional[dict]:
    """
    Get session data from database.

    Args:
        token: Session token

    Returns:
        Session dict with username, user_id, is_demo, expires_at or None if not found
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM sessions WHERE token = ?",
            (token,)
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return dict(row)


async def renew_session(token: str, expires_minutes: int = 43200):
    """
    Extend a session's expiry time (sliding window renewal).

    Called when a session is successfully verified and has consumed more than
    half its lifetime. This ensures active users are never logged out
    unexpectedly while keeping the session invalidatable via logout/DB delete.

    Args:
        token: Session token to renew
        expires_minutes: New expiration time in minutes from now (default: 30 days)
    """
    async with connect_db() as db:
        new_expires = (datetime.utcnow() + timedelta(minutes=expires_minutes)).isoformat()
        await db.execute(
            "UPDATE sessions SET expires_at = ? WHERE token = ?",
            (new_expires, token)
        )
        await db.commit()


async def delete_session(token: str):
    """Delete a session from the database."""
    async with connect_db() as db:
        await db.execute("DELETE FROM sessions WHERE token = ?", (token,))
        await db.commit()


_last_session_cleanup: Optional[float] = None  # monotonic timestamp of last cleanup
SESSION_CLEANUP_INTERVAL_S = 900  # 15 minutes


async def cleanup_expired_sessions(force: bool = False):
    """Remove expired sessions from the database using monotonic throttling (15m default)."""
    global _last_session_cleanup
    now_mono = time.monotonic()
    if not force and _last_session_cleanup is not None and (now_mono - _last_session_cleanup) < SESSION_CLEANUP_INTERVAL_S:
        return
    _last_session_cleanup = now_mono
    try:
        async with connect_db() as db:
            now = datetime.utcnow().isoformat()
            await db.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            await db.commit()
    except Exception as e:
        logger.warning(f"Session cleanup failed: {e}")


async def cleanup_expired_cache(grace_days: int = 7):
    """Remove long-expired cache entries from the database.

    Rows keep a grace window after expiry (default 7 days): expired rows are
    exactly what get_stale_cache() serves as the stale fallback and what the
    staking degraded-result guard uses as its baseline, so deleting them at
    expiry would destroy last-good data across restarts and long outages.

    expires_at is written with datetime.now().isoformat() (LOCAL time), so
    the comparison uses sqlite's localtime — comparing against UTC
    datetime('now') skewed the cutoff by the host's UTC offset.

    Returns:
        Number of rows deleted
    """
    async with connect_db() as db:
        cursor = await db.execute(
            "DELETE FROM cache WHERE expires_at < "
            "datetime('now', 'localtime', ?)",
            (f"-{int(grace_days)} days",)
        )
        deleted = cursor.rowcount
        await db.commit()
        return deleted


# ============================================================================
# BALANCE HISTORY (V2 On-Chain History)
# ============================================================================

async def save_balance_history_batch(points: list, user_id: int):
    """Bulk upsert balance history data points.

    Args:
        points: List of dicts with keys: wallet_id, blockchain, balance_date,
                native_amount, native_symbol, native_price_usd, native_value_usd,
                token_value_usd, total_value_usd, data_source, metadata
        user_id: User ID
    """
    if not points:
        return

    async with connect_db() as db:
        for p in points:
            await db.execute("""
                INSERT INTO balance_history (
                    user_id, wallet_id, blockchain, balance_date,
                    native_amount, native_symbol, native_price_usd,
                    native_value_usd, token_value_usd, total_value_usd,
                    data_source, metadata, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, wallet_id, balance_date) DO UPDATE SET
                    native_amount = excluded.native_amount,
                    native_symbol = excluded.native_symbol,
                    native_price_usd = CASE
                        WHEN excluded.native_price_usd > 0 THEN excluded.native_price_usd
                        ELSE balance_history.native_price_usd
                    END,
                    native_value_usd = CASE
                        WHEN excluded.native_price_usd > 0 THEN excluded.native_value_usd
                        ELSE excluded.native_amount * balance_history.native_price_usd
                    END,
                    token_value_usd = excluded.token_value_usd,
                    total_value_usd = CASE
                        WHEN excluded.native_price_usd > 0 THEN excluded.total_value_usd
                        ELSE excluded.native_amount * balance_history.native_price_usd
                    END,
                    data_source = excluded.data_source,
                    metadata = excluded.metadata,
                    updated_at = CURRENT_TIMESTAMP
            """, (
                user_id, p['wallet_id'], p['blockchain'], p['balance_date'],
                p.get('native_amount', 0), p['native_symbol'],
                p.get('native_price_usd', 0), p.get('native_value_usd', 0),
                p.get('token_value_usd', 0), p.get('total_value_usd', 0),
                p.get('data_source', 'chain'), p.get('metadata', '{}')
            ))
        await db.commit()


async def get_balance_history_aggregated(user_id: int, start_date: str = None, end_date: str = None, days: int = None):
    """Get aggregated balance history across all wallets.

    Returns daily totals with per-chain breakdown.

    Args:
        user_id: User ID
        start_date: Optional start date (YYYY-MM-DD)
        end_date: Optional end date (YYYY-MM-DD)
        days: Optional number of days back from today
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row

        conditions = ["user_id = ?"]
        params = [user_id]

        if days:
            conditions.append("balance_date >= date('now', ?)")
            params.append(f'-{days} days')
        if start_date:
            conditions.append("balance_date >= ?")
            params.append(start_date)
        if end_date:
            conditions.append("balance_date <= ?")
            params.append(end_date)

        where_clause = " AND ".join(conditions)

        # Get daily totals
        cursor = await db.execute(f"""
            SELECT balance_date, SUM(total_value_usd) as total_value,
                   blockchain, SUM(total_value_usd) as chain_value
            FROM balance_history
            WHERE {where_clause}
            GROUP BY balance_date, blockchain
            ORDER BY balance_date ASC
        """, params)

        rows = await cursor.fetchall()

        # Aggregate into {date: {total, chains: {chain: value}}}
        date_map = {}
        for row in rows:
            date = row['balance_date']
            if date not in date_map:
                date_map[date] = {'date': date, 'value': 0, 'chains': {}}
            date_map[date]['chains'][row['blockchain']] = row['chain_value']
            date_map[date]['value'] += row['chain_value']

        return list(date_map.values())


async def get_balance_history_range(user_id: int):
    """Get coverage info for balance history.

    Returns:
        Dict with oldest_date, newest_date, total_days, total_points
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT MIN(balance_date) as oldest_date,
                   MAX(balance_date) as newest_date,
                   COUNT(DISTINCT balance_date) as total_days,
                   COUNT(*) as total_points
            FROM balance_history
            WHERE user_id = ?
        """, (user_id,))
        row = await cursor.fetchone()
        if row and row['oldest_date']:
            return dict(row)
        return {'oldest_date': None, 'newest_date': None, 'total_days': 0, 'total_points': 0}


async def get_balance_history_coverage(user_id: int):
    """Get per-wallet coverage info for balance history.

    Returns:
        List of dicts with wallet_id, blockchain, oldest_date, newest_date, data_points
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT bh.wallet_id, bh.blockchain,
                   MIN(bh.balance_date) as oldest_date,
                   MAX(bh.balance_date) as newest_date,
                   COUNT(*) as data_points,
                   w.label, w.address
            FROM balance_history bh
            LEFT JOIN wallets w ON bh.wallet_id = w.id
            WHERE bh.user_id = ?
            GROUP BY bh.wallet_id, bh.blockchain
            ORDER BY bh.blockchain, bh.wallet_id
        """, (user_id,))
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_balance_history_latest_date(user_id: int, wallet_id: int):
    """Get the most recent balance_date for a specific wallet.

    Used for incremental collection - only fetch transactions after this date.
    """
    async with connect_db() as db:
        cursor = await db.execute("""
            SELECT MAX(balance_date) as latest_date
            FROM balance_history
            WHERE user_id = ? AND wallet_id = ?
        """, (user_id, wallet_id))
        row = await cursor.fetchone()
        return row[0] if row and row[0] else None


async def create_balance_history_job(user_id: int, wallet_id: int = None, blockchain: str = None):
    """Create a new balance history collection job.

    Returns:
        Job ID
    """
    async with connect_db() as db:
        cursor = await db.execute("""
            INSERT INTO balance_history_jobs (user_id, wallet_id, blockchain, status, started_at)
            VALUES (?, ?, ?, 'running', CURRENT_TIMESTAMP)
        """, (user_id, wallet_id, blockchain))
        await db.commit()
        return cursor.lastrowid


async def update_balance_history_job(job_id: int, **kwargs):
    """Update a balance history job's status/progress.

    Accepts keyword args: status, progress, step, total_items, processed_items, error_message
    """
    allowed = {'status', 'progress', 'step', 'total_items', 'processed_items', 'error_message'}
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return

    set_clauses = [f"{k} = ?" for k in updates]
    values = list(updates.values())

    if updates.get('status') in ('completed', 'error', 'cancelled'):
        set_clauses.append("completed_at = CURRENT_TIMESTAMP")

    async with connect_db() as db:
        await db.execute(
            f"UPDATE balance_history_jobs SET {', '.join(set_clauses)} WHERE id = ?",
            values + [job_id]
        )
        await db.commit()


async def get_latest_balance_history_job(user_id: int):
    """Get the most recent balance history job for a user.

    Returns:
        Dict with job details or None
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT * FROM balance_history_jobs
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 1
        """, (user_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_unpriced_date_ranges(user_id: int):
    """Get date ranges where native_price_usd = 0 grouped by symbol.

    Returns:
        List of dicts: symbol, blockchain, min_date, max_date, count
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT native_symbol as symbol, blockchain,
                   MIN(balance_date) as min_date,
                   MAX(balance_date) as max_date,
                   COUNT(*) as count
            FROM balance_history
            WHERE user_id = ? AND native_price_usd = 0 AND native_amount > 0
            GROUP BY native_symbol, blockchain
            ORDER BY count DESC
        """, (user_id,))
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def update_balance_history_prices(user_id: int, symbol: str, price_map: dict):
    """Bulk update prices for unpriced records matching user+symbol+dates.

    Args:
        user_id: User ID
        symbol: Native symbol (e.g. 'ADA', 'BTC')
        price_map: Dict mapping date strings (YYYY-MM-DD) to USD price

    Returns:
        Number of records updated
    """
    if not price_map:
        return 0

    updated = 0
    async with connect_db() as db:
        for date_str, price in price_map.items():
            if price <= 0:
                continue
            cursor = await db.execute("""
                UPDATE balance_history
                SET native_price_usd = ?,
                    native_value_usd = native_amount * ?,
                    total_value_usd = native_amount * ? + token_value_usd,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ? AND native_symbol = ? AND balance_date = ?
                    AND native_price_usd = 0
            """, (price, price, price, user_id, symbol, date_str))
            updated += cursor.rowcount
        await db.commit()
    return updated


# ============================================================================
# WALLET SOURCES REGISTRY CRUD
# ============================================================================

async def upsert_wallet_source(user_id: int, source_type: str, source_key: str,
                                chain: str = None, label: str = None,
                                wallet_id: int = None) -> int:
    """Insert or update a wallet source. Returns the source id."""
    async with connect_db() as db:
        cursor = await db.execute(
            """INSERT INTO wallet_sources (user_id, source_type, source_key, chain, label, wallet_id)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id, source_type, source_key) DO UPDATE SET
                   chain = COALESCE(excluded.chain, wallet_sources.chain),
                   label = COALESCE(excluded.label, wallet_sources.label),
                   wallet_id = COALESCE(excluded.wallet_id, wallet_sources.wallet_id),
                   is_active = 1""",
            (user_id, source_type, source_key, chain, label, wallet_id)
        )
        await db.commit()
        if cursor.lastrowid:
            return cursor.lastrowid
        # If conflict-updated, fetch existing ID
        cursor = await db.execute(
            "SELECT id FROM wallet_sources WHERE user_id = ? AND source_type = ? AND source_key = ?",
            (user_id, source_type, source_key)
        )
        row = await cursor.fetchone()
        return row[0] if row else 0


async def get_wallet_sources(user_id: int, source_type: str = None,
                              active_only: bool = True) -> list:
    """Get wallet sources for a user, optionally filtered by type."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        query = "SELECT * FROM wallet_sources WHERE user_id = ?"
        params = [user_id]
        if active_only:
            query += " AND is_active = 1"
        if source_type:
            query += " AND source_type = ?"
            params.append(source_type)
        query += " ORDER BY source_type, source_key"
        cursor = await db.execute(query, params)
        return [dict(row) for row in await cursor.fetchall()]


async def get_wallet_source_by_id(source_id: int) -> Optional[dict]:
    """Get a single wallet source by ID."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM wallet_sources WHERE id = ?", (source_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def deactivate_wallet_source(source_id: int):
    """Soft-delete a wallet source."""
    async with connect_db() as db:
        await db.execute("UPDATE wallet_sources SET is_active = 0 WHERE id = ?", (source_id,))
        await db.commit()


# ============================================================================
# WALLET DAILY BALANCES CRUD
# ============================================================================

async def upsert_wallet_daily_balance(user_id: int, source_id: int, date: str,
                                       value_usd: float, metadata: str = None):
    """Insert or update a daily balance for a wallet source."""
    async with connect_db() as db:
        await db.execute(
            """INSERT INTO wallet_daily_balances (user_id, source_id, date, value_usd, metadata)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(source_id, date) DO UPDATE SET
                   value_usd = excluded.value_usd,
                   metadata = COALESCE(excluded.metadata, wallet_daily_balances.metadata),
                   updated_at = CURRENT_TIMESTAMP""",
            (user_id, source_id, date, value_usd, metadata)
        )
        await db.commit()


async def upsert_wallet_daily_balances_batch(rows: list):
    """Batch insert/update daily balances. Each row: {user_id, source_id, date, value_usd, metadata}."""
    if not rows:
        return
    async with connect_db() as db:
        await db.executemany(
            """INSERT INTO wallet_daily_balances (user_id, source_id, date, value_usd, metadata)
               VALUES (:user_id, :source_id, :date, :value_usd, :metadata)
               ON CONFLICT(source_id, date) DO UPDATE SET
                   value_usd = excluded.value_usd,
                   metadata = COALESCE(excluded.metadata, wallet_daily_balances.metadata),
                   updated_at = CURRENT_TIMESTAMP""",
            rows
        )
        await db.commit()


async def get_wallet_daily_balances(user_id: int, start_date: str = None,
                                     end_date: str = None) -> list:
    """Get all daily balances for a user, optionally within a date range."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        query = """
            SELECT wdb.*, ws.source_type, ws.source_key, ws.chain, ws.label
            FROM wallet_daily_balances wdb
            JOIN wallet_sources ws ON wdb.source_id = ws.id
            WHERE wdb.user_id = ?
        """
        params = [user_id]
        if start_date:
            query += " AND wdb.date >= ?"
            params.append(start_date)
        if end_date:
            query += " AND wdb.date <= ?"
            params.append(end_date)
        query += " ORDER BY wdb.date ASC, ws.source_type ASC"
        cursor = await db.execute(query, params)
        return [dict(row) for row in await cursor.fetchall()]


async def get_unified_daily_totals(user_id: int, start_date: str = None,
                                    end_date: str = None) -> list:
    """Get daily portfolio totals with component breakdown from wallet_daily_balances.

    Returns one row per date with total_value and per-source_type subtotals.
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        query = """
            SELECT
                wdb.date,
                SUM(wdb.value_usd) as total_value,
                SUM(CASE WHEN ws.source_type = 'on_chain' THEN wdb.value_usd ELSE 0 END) as on_chain_value,
                SUM(CASE WHEN ws.source_type = 'exchange' THEN wdb.value_usd ELSE 0 END) as exchange_value,
                SUM(CASE WHEN ws.source_type = 'staking' THEN wdb.value_usd ELSE 0 END) as staking_value,
                SUM(CASE WHEN ws.source_type = 'defi' THEN wdb.value_usd ELSE 0 END) as defi_value,
                SUM(CASE WHEN ws.source_type = 'nft' THEN wdb.value_usd ELSE 0 END) as nft_value,
                SUM(CASE WHEN ws.source_type = 'tracked_tokens' THEN wdb.value_usd ELSE 0 END) as tracked_tokens_value,
                SUM(CASE WHEN ws.source_type = 'custom_tokens' THEN wdb.value_usd ELSE 0 END) as custom_tokens_value
            FROM wallet_daily_balances wdb
            JOIN wallet_sources ws ON wdb.source_id = ws.id
            WHERE wdb.user_id = ? AND ws.is_active = 1
        """
        params = [user_id]
        if start_date:
            query += " AND wdb.date >= ?"
            params.append(start_date)
        if end_date:
            query += " AND wdb.date <= ?"
            params.append(end_date)
        query += " GROUP BY wdb.date ORDER BY wdb.date ASC"
        cursor = await db.execute(query, params)
        return [dict(row) for row in await cursor.fetchall()]


async def get_unified_daily_totals_by_chain(user_id: int, start_date: str = None,
                                             end_date: str = None) -> list:
    """Get daily portfolio totals grouped by chain.

    Merges two sources:
    1. wallet_daily_balances (recent, per-source) — primary
    2. balance_history (historical, per-wallet with USD values) — fallback for older dates

    NULL chains are mapped to descriptive labels based on source_type
    (e.g. exchange → 'exchanges', nft → 'nfts').
    Returns one row per (date, chain) pair with summed value_usd.
    """
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row

        # --- Source 1: wallet_daily_balances (recent, granular) ---
        wdb_query = """
            SELECT
                wdb.date,
                COALESCE(ws.chain,
                    CASE ws.source_type
                        WHEN 'exchange' THEN 'exchanges'
                        WHEN 'nft' THEN 'nfts'
                        ELSE 'other'
                    END
                ) as chain,
                SUM(wdb.value_usd) as value_usd
            FROM wallet_daily_balances wdb
            JOIN wallet_sources ws ON wdb.source_id = ws.id
            WHERE wdb.user_id = ? AND ws.is_active = 1
        """
        wdb_params = [user_id]
        if start_date:
            wdb_query += " AND wdb.date >= ?"
            wdb_params.append(start_date)
        if end_date:
            wdb_query += " AND wdb.date <= ?"
            wdb_params.append(end_date)
        wdb_query += " GROUP BY wdb.date, chain ORDER BY wdb.date ASC"
        cursor = await db.execute(wdb_query, wdb_params)
        wdb_rows = [dict(row) for row in await cursor.fetchall()]

        # Collect dates covered by wdb
        wdb_dates = {row['date'] for row in wdb_rows}

        # --- Source 2: balance_history (historical, has blockchain column) ---
        bh_query = """
            SELECT
                balance_date as date,
                blockchain as chain,
                SUM(total_value_usd) as value_usd
            FROM balance_history
            WHERE user_id = ? AND total_value_usd > 0
        """
        bh_params = [user_id]
        if start_date:
            bh_query += " AND balance_date >= ?"
            bh_params.append(start_date)
        if end_date:
            bh_query += " AND balance_date <= ?"
            bh_params.append(end_date)
        bh_query += " GROUP BY balance_date, blockchain ORDER BY balance_date ASC"
        cursor = await db.execute(bh_query, bh_params)
        bh_rows = [dict(row) for row in await cursor.fetchall()]

        # Merge: wdb takes priority for overlapping dates
        combined = list(wdb_rows)
        for row in bh_rows:
            if row['date'] not in wdb_dates:
                combined.append(row)

        combined.sort(key=lambda r: r['date'])
        return combined


async def get_wallet_source_daily_balances(source_id: int, start_date: str = None,
                                            end_date: str = None) -> list:
    """Get daily balances for a specific wallet source (drill-down)."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        query = "SELECT * FROM wallet_daily_balances WHERE source_id = ?"
        params = [source_id]
        if start_date:
            query += " AND date >= ?"
            params.append(start_date)
        if end_date:
            query += " AND date <= ?"
            params.append(end_date)
        query += " ORDER BY date ASC"
        cursor = await db.execute(query, params)
        return [dict(row) for row in await cursor.fetchall()]


async def seed_wallet_sources(user_id: int):
    """Seed wallet_sources from existing wallets and configured exchanges.

    Idempotent - safe to call on every startup.
    """
    # Seed on-chain wallets
    wallets = await get_all_wallets(user_id=user_id)
    for w in wallets:
        await upsert_wallet_source(
            user_id=user_id,
            source_type='on_chain',
            source_key=w['address'],
            chain=w['blockchain'],
            label=w.get('label') or f"{w['blockchain']} wallet",
            wallet_id=w['id']
        )

    # Seed exchange sources from configured API keys
    api_settings = await get_all_api_settings(user_id=user_id)
    exchange_api_names = {
        'coinbase': 'Coinbase',
        'binance': 'Binance',
        'binance_us': 'Binance US',
        'okx': 'OKX',
        'bitget': 'Bitget',
        'gate': 'Gate.io',
        'kucoin': 'KuCoin',
    }
    for setting in api_settings:
        api_name = setting.get('api_name', '')
        if api_name in exchange_api_names and setting.get('enabled'):
            await upsert_wallet_source(
                user_id=user_id,
                source_type='exchange',
                source_key=api_name,
                label=exchange_api_names[api_name]
            )

    # Seed staking sources (Cardano wallets with staking)
    for w in wallets:
        if w['blockchain'] == 'cardano':
            await upsert_wallet_source(
                user_id=user_id,
                source_type='staking',
                source_key=f"staking:{w['address']}",
                chain='cardano',
                label=f"Cardano Staking ({w.get('label') or w['address'][:12]}...)"
            )

    # Seed DeFi sources (Cardano wallets with potential DeFi)
    for w in wallets:
        if w['blockchain'] == 'cardano':
            await upsert_wallet_source(
                user_id=user_id,
                source_type='defi',
                source_key=f"defi:{w['address']}",
                chain='cardano',
                label=f"DeFi ({w.get('label') or w['address'][:12]}...)"
            )

    # Seed NFT source (aggregate across all wallets)
    if wallets:
        await upsert_wallet_source(
            user_id=user_id,
            source_type='nft',
            source_key='nft:all',
            label='NFT Portfolio'
        )

    # Seed tracked tokens source (aggregate)
    await upsert_wallet_source(
        user_id=user_id,
        source_type='tracked_tokens',
        source_key='tracked_tokens:all',
        label='Tracked Tokens'
    )

    # Seed custom tokens source (aggregate)
    await upsert_wallet_source(
        user_id=user_id,
        source_type='custom_tokens',
        source_key='custom_tokens:all',
        label='Custom Tokens'
    )


# ============================================================================
# PORTFOLIO POSITIONS (quantity-first store)
# ============================================================================

async def upsert_portfolio_position(
    user_id: int, symbol: str, quantity: float,
    source_type: str, source_detail: str = '',
    chain: str = '', last_price_usd: float = 0,
):
    """Upsert a single portfolio position row."""
    value = quantity * last_price_usd if last_price_usd else 0
    async with connect_db() as db:
        await db.execute("""
            INSERT INTO portfolio_positions
                (user_id, symbol, quantity, source_type, source_detail, chain,
                 last_price_usd, last_value_usd, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id, symbol, source_type, source_detail) DO UPDATE SET
                quantity = excluded.quantity,
                last_price_usd = excluded.last_price_usd,
                last_value_usd = excluded.last_value_usd,
                updated_at = CURRENT_TIMESTAMP
        """, (user_id, symbol.upper(), quantity, source_type, source_detail,
              chain, last_price_usd, value))
        await db.commit()


async def upsert_portfolio_positions_batch(positions: list):
    """Batch upsert portfolio positions in one transaction.

    Each item: dict with keys user_id, symbol, quantity, source_type,
    source_detail, chain, last_price_usd.
    """
    if not positions:
        return
    async with connect_db() as db:
        for pos in positions:
            qty = pos.get('quantity', 0)
            price = pos.get('last_price_usd', 0)
            value = qty * price if price else 0
            detail = pos.get('source_detail', '')
            if pos['source_type'] == 'staking':
                # Belt+braces against the D1 double-count: the upsert key is
                # case-sensitive, so a legacy row with a different
                # source_detail casing ('Indigo' vs 'indigo') would survive
                # this upsert and double the position. Remove case-variant
                # duplicates in the same transaction.
                await db.execute(
                    """DELETE FROM portfolio_positions
                       WHERE user_id = ? AND source_type = 'staking'
                         AND symbol = ?
                         AND lower(source_detail) = lower(?)
                         AND source_detail <> ?""",
                    (pos['user_id'], pos['symbol'].upper(), detail, detail))
            await db.execute("""
                INSERT INTO portfolio_positions
                    (user_id, symbol, quantity, source_type, source_detail, chain,
                     last_price_usd, last_value_usd, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, symbol, source_type, source_detail) DO UPDATE SET
                    quantity = excluded.quantity,
                    last_price_usd = excluded.last_price_usd,
                    last_value_usd = excluded.last_value_usd,
                    updated_at = CURRENT_TIMESTAMP
            """, (pos['user_id'], pos['symbol'].upper(), qty,
                  pos['source_type'], detail,
                  pos.get('chain', ''), price, value))
        await db.commit()


async def get_all_portfolio_positions(user_id: int) -> list:
    """Get all positions with quantity > 0 for a user, ordered by value DESC."""
    async with connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT * FROM portfolio_positions
            WHERE user_id = ? AND quantity > 0
            ORDER BY last_value_usd DESC
        """, (user_id,))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def get_positions_freshness(user_id: int) -> dict:
    """Get MIN/MAX updated_at + count for a user's positions."""
    async with connect_db() as db:
        cursor = await db.execute("""
            SELECT MIN(updated_at) as oldest,
                   MAX(updated_at) as newest,
                   COUNT(*) as count
            FROM portfolio_positions
            WHERE user_id = ? AND quantity > 0
        """, (user_id,))
        row = await cursor.fetchone()
        if row:
            return {
                'oldest': row[0],
                'newest': row[1],
                'count': row[2] or 0,
            }
        return {'oldest': None, 'newest': None, 'count': 0}


async def clear_portfolio_positions(user_id: int, source_type: str = None):
    """Clear positions for re-seeding. Optionally filter by source_type."""
    async with connect_db() as db:
        if source_type:
            await db.execute(
                "DELETE FROM portfolio_positions WHERE user_id = ? AND source_type = ?",
                (user_id, source_type)
            )
        else:
            await db.execute(
                "DELETE FROM portfolio_positions WHERE user_id = ?",
                (user_id,)
            )
        await db.commit()
