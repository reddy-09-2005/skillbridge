"""
db.py
Database connection management for SkillBridge AI.
Supports PostgreSQL (via DATABASE_URL) and MySQL with thread-local connections,
auto-reconnect, and automatic schema initialization.
"""

import logging
import os
import threading
import time
from urllib.parse import urlparse

from config import Config

logger = logging.getLogger(__name__)

_thread_local = threading.local()
_PING_INTERVAL_SECONDS = 30.0


def _is_postgres():
    return Config.DB_BACKEND == "postgres"


def _connect_postgres():
    import psycopg2

    parsed = urlparse(Config.DATABASE_URL)
    hostname = parsed.hostname or ""
    default_ssl = "require" if hostname.endswith(".render.com") else "prefer"
    sslmode = os.getenv("PGSSLMODE", default_ssl)

    return psycopg2.connect(
        Config.DATABASE_URL,
        connect_timeout=10,
        sslmode=sslmode,
    )


def _connect_mysql():
    import mysql.connector

    return mysql.connector.connect(
        host=Config.MYSQL_HOST,
        user=Config.MYSQL_USER,
        password=Config.MYSQL_PASSWORD,
        database=Config.MYSQL_DATABASE,
        port=Config.MYSQL_PORT,
        use_pure=True,
        ssl_disabled=False,
        autocommit=False,
        connection_timeout=10,
    )


def _reset_thread_conn():
    existing = getattr(_thread_local, "conn", None)
    if existing is not None:
        try:
            existing.close()
        except Exception:
            pass
    _thread_local.conn = None
    _thread_local.last_ping = 0.0


def get_db():
    """Get an active thread-local database connection with safe auto-reconnect."""
    active = getattr(_thread_local, "conn", None)
    need_connect = active is None
    now = time.monotonic()

    if not need_connect:
        try:
            if _is_postgres():
                import psycopg2.extensions

                if active.closed != 0:
                    need_connect = True
                else:
                    if active.get_transaction_status() == psycopg2.extensions.TRANSACTION_STATUS_INERROR:
                        active.rollback()
                    if now - getattr(_thread_local, "last_ping", 0.0) >= _PING_INTERVAL_SECONDS:
                        with active.cursor() as ping_cur:
                            ping_cur.execute("SELECT 1")
                        _thread_local.last_ping = now
            else:
                if not active.is_connected():
                    need_connect = True
                elif now - getattr(_thread_local, "last_ping", 0.0) >= _PING_INTERVAL_SECONDS:
                    active.ping(reconnect=True, attempts=1, delay=0)
                    _thread_local.last_ping = now
        except Exception as e:
            logger.warning(f"Database connection check failed ({e}), reconnecting...")
            _reset_thread_conn()
            need_connect = True

    if need_connect:
        try:
            active = _connect_postgres() if _is_postgres() else _connect_mysql()
            _thread_local.conn = active
            _thread_local.last_ping = now
        except Exception as err:
            logger.error(f"Database Connection Error ({Config.DB_BACKEND}): {err}")
            raise

    return active


class ResilientConnectionProxy:
    """Proxy object ensuring per-thread connection auto-reconnects and stays alive."""

    def __getattr__(self, name):
        return getattr(get_db(), name)

    def commit(self):
        return get_db().commit()

    def rollback(self):
        return get_db().rollback()

    def cursor(self, **kwargs):
        return get_db().cursor(**kwargs)


class ResilientCursorProxy:
    """Proxy object providing a transparent dictionary cursor with auto-reconnect."""

    def __init__(self):
        self._local = threading.local()

    def _new_cursor(self, active_conn):
        if _is_postgres():
            from psycopg2.extras import RealDictCursor

            return active_conn.cursor(cursor_factory=RealDictCursor)
        return active_conn.cursor(dictionary=True, buffered=True)

    def _get_cursor(self):
        active_conn = get_db()
        cursor_obj = getattr(self._local, "cursor", None)
        stored_conn = getattr(self._local, "conn", None)

        if cursor_obj is None or stored_conn is not active_conn or getattr(cursor_obj, "closed", False):
            cursor_obj = self._new_cursor(active_conn)
            self._local.cursor = cursor_obj
            self._local.conn = active_conn
        return cursor_obj

    def _is_connection_error(self, exc):
        if _is_postgres():
            import psycopg2

            return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))
        msg = str(exc).lower()
        return any(term in msg for term in ("lost connection", "gone away", "not connected", "broken pipe"))

    def execute(self, operation, params=None):
        try:
            cursor_obj = self._get_cursor()
            if params is not None:
                return cursor_obj.execute(operation, params)
            return cursor_obj.execute(operation)
        except Exception as e:
            if not self._is_connection_error(e):
                try:
                    get_db().rollback()
                except Exception:
                    pass
                raise

            logger.warning(f"Query execution failed, reconnecting and retrying: {e}")
            _reset_thread_conn()
            active_conn = get_db()
            cursor_obj = self._new_cursor(active_conn)
            self._local.cursor = cursor_obj
            self._local.conn = active_conn
            if params is not None:
                return cursor_obj.execute(operation, params)
            return cursor_obj.execute(operation)

    def executemany(self, operation, seq_params):
        try:
            cursor_obj = self._get_cursor()
            return cursor_obj.executemany(operation, seq_params)
        except Exception as e:
            if not self._is_connection_error(e):
                try:
                    get_db().rollback()
                except Exception:
                    pass
                raise

            logger.warning(f"Query executemany failed, reconnecting and retrying: {e}")
            _reset_thread_conn()
            active_conn = get_db()
            cursor_obj = self._new_cursor(active_conn)
            self._local.cursor = cursor_obj
            self._local.conn = active_conn
            return cursor_obj.executemany(operation, seq_params)

    def fetchone(self):
        return self._get_cursor().fetchone()

    def fetchall(self):
        return self._get_cursor().fetchall()

    def fetchmany(self, size=None):
        cursor_obj = self._get_cursor()
        if size is not None:
            return cursor_obj.fetchmany(size)
        return cursor_obj.fetchmany()

    @property
    def lastrowid(self):
        return getattr(self._get_cursor(), "lastrowid", None)

    @property
    def rowcount(self):
        return self._get_cursor().rowcount

    def close(self):
        cursor_obj = getattr(self._local, "cursor", None)
        if cursor_obj:
            try:
                cursor_obj.close()
            except Exception:
                pass
            self._local.cursor = None
            self._local.conn = None


# Backwards-compatible proxies for existing blueprint imports
conn = ResilientConnectionProxy()
cursor = ResilientCursorProxy()


def init_db():
    """Create database tables if they do not already exist."""
    try:
        db_conn = get_db()
        init_cursor = db_conn.cursor()

        if _is_postgres():
            init_cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    email VARCHAR(255) NOT NULL UNIQUE,
                    password_hash VARCHAR(255) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            init_cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_email ON users (email);"
            )
            init_cursor.execute("""
                CREATE TABLE IF NOT EXISTS resumes (
                    id SERIAL PRIMARY KEY,
                    user_email VARCHAR(255) NOT NULL,
                    resume_text TEXT NOT NULL,
                    skills TEXT DEFAULT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            init_cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_resume_user ON resumes (user_email);"
            )
        else:
            init_cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    email VARCHAR(255) NOT NULL UNIQUE,
                    password_hash VARCHAR(255) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_user_email (email)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """)
            init_cursor.execute("""
                CREATE TABLE IF NOT EXISTS resumes (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_email VARCHAR(255) NOT NULL,
                    resume_text LONGTEXT NOT NULL,
                    skills TEXT DEFAULT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_resume_user (user_email)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """)

        db_conn.commit()
        init_cursor.close()
        logger.info(f"Database tables verified / initialized successfully ({Config.DB_BACKEND}).")
        return True
    except Exception as e:
        try:
            if getattr(_thread_local, "conn", None) is not None:
                _thread_local.conn.rollback()
        except Exception:
            pass
        logger.warning(f"Database initialization warning: {e}")
        return False
