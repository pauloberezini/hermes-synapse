import os
import re
import sqlite3
import logging
import json
import threading
import time
import errno
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from abc import ABC, abstractmethod
from contextlib import contextmanager
from collections.abc import Mapping, Sequence
from typing import List, Dict, Any, Optional

logger = logging.getLogger("hermes.database")


class DatabaseUnavailable(Exception):
    """Database cannot be reached. HTTP/WS layers must fail closed (503 / deny)."""


# libpq connect_timeout is integer seconds; values below 2 are treated as 2.
_LIBPQ_MIN_CONNECT_TIMEOUT_S = 2

_CONNECTIVITY_NEEDLES = (
    "could not connect",
    "connection refused",
    "connection timed out",
    "timeout expired",
    "server closed the connection",
    "connection reset",
    "paused",
    "the database system is",
    "ssl syscall",
    "could not translate host",
    "name or service not known",
    "network is unreachable",
    "temporarily down",
    "connection not open",
    "could not connect to server",
    "unable to open database file",
    "disk i/o error",
    "connection already closed",
    "connection is closed",
)
_NOT_CONNECTIVITY_NEEDLES = (
    "queuepool",
    "pool limit",
    "canceling statement",
    "cancelling statement",
    "querycanceled",
    "statement timeout",
    "lock timeout",
    "deadlock detected",
    "could not serialize",
    "serialization failure",
    "decision chain busy",
    "remaining connection slots",
    "too many connections",
)
_SQL_NEEDLES = (
    "syntax",
    "constraint",
    "unique",
    "foreign key",
    "no such table",
    "no such column",
    "not null",
    "datatype mismatch",
    "has no column",
    "database is locked",
    "database is busy",
)
_CONNECT_LEVEL_NEEDLES = (
    "connection refused",
    "could not connect",
    "timeout expired",
    "connection timed out",
    "could not translate host",
    "name or service not known",
    "network is unreachable",
    "paused",
)


def is_request_db_error(exc: BaseException) -> bool:
    """Pool/statement/lock failures: fail this request, do not mark the DB down."""
    if isinstance(exc, DatabaseUnavailable):
        return False
    name = type(exc).__name__.lower()
    if name in ("querycanceled", "chainlocktimeout"):
        return True
    module = getattr(type(exc), "__module__", "") or ""
    if "sqlalchemy" in module and name == "timeouterror":
        return True
    text = str(exc).lower()
    return any(needle in text for needle in _NOT_CONNECTIVITY_NEEDLES)


def is_connectivity_error(exc: BaseException) -> bool:
    """True only for a dead listener: refused/reset, DNS, server closed, connect timeout.

    QueuePool checkout timeouts, statement_timeout / QueryCanceled, lock
    timeouts, serialization errors, and ChainLockTimeout are not connectivity.
    """
    if isinstance(exc, DatabaseUnavailable):
        return True
    name = type(exc).__name__.lower()
    if name in ("querycanceled", "chainlocktimeout"):
        return False
    module = getattr(type(exc), "__module__", "") or ""
    if "sqlalchemy" in module and name == "timeouterror":
        return False
    orig = getattr(exc, "orig", None)
    if orig is not None and orig is not exc:
        if is_request_db_error(orig):
            return False
        if is_connectivity_error(orig):
            return True
    text = str(exc).lower()
    if any(needle in text for needle in _NOT_CONNECTIVITY_NEEDLES):
        return False
    if any(needle in text for needle in _SQL_NEEDLES):
        return False
    if isinstance(exc, ConnectionError):
        return True
    if isinstance(exc, TimeoutError):
        return any(needle in text for needle in ("connection timed out", "timeout expired"))
    if any(needle in text for needle in _CONNECTIVITY_NEEDLES):
        return True
    return "interface" in name or "disconnection" in name


def _is_unique_violation(exc: BaseException) -> bool:
    """True for a row conflict. Schema mismatches that mention "unique" are not."""
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "no unique" in text or "does not match any" in text:
        return False
    if name == "uniqueviolation":
        return True
    if "integrity" in name and "unique" in text:
        return True
    return "unique constraint" in text


def _is_connect_level_failure(exc: BaseException) -> bool:
    """Immediate trip only for structured network/driver connect failures.

    Message-text matches (including user data echoed in a diagnostic) still
    go through the independent probe.
    """
    if is_request_db_error(exc):
        return False
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return True
    err = getattr(exc, "errno", None)
    if err in (
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
        errno.ETIMEDOUT,
    ):
        return True
    if isinstance(exc, TimeoutError):
        text = str(exc).lower()
        return any(needle in text for needle in ("connection timed out", "timeout expired"))
    module = getattr(type(exc), "__module__", "") or ""
    name = type(exc).__name__.lower()
    if name in ("operationalerror", "interfaceerror") and "psycopg" in module:
        text = str(exc).lower()
        return any(needle in text for needle in _CONNECT_LEVEL_NEEDLES)
    return False

DB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
DB_PATH = os.path.join(DB_DIR, "hermes.db")
os.makedirs(DB_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# WAL-mode connection factory (SQLite)
# ---------------------------------------------------------------------------

def _recover_malformed_db():
    """Backs up a corrupt SQLite database file and cleans WAL/SHM sidecars."""
    import shutil
    import time
    if os.path.exists(DB_PATH):
        timestamp = int(time.time())
        backup_path = f"{DB_PATH}.corrupt.{timestamp}"
        try:
            shutil.move(DB_PATH, backup_path)
            logger.warning(f"Backed up corrupt database from {DB_PATH} to {backup_path}")
        except Exception as e:
            logger.error(f"Failed to move corrupt database file: {e}")
    for sidecar in [f"{DB_PATH}-wal", f"{DB_PATH}-shm"]:
        if os.path.exists(sidecar):
            try:
                os.remove(sidecar)
            except Exception as e:
                logger.error(f"Failed to remove sidecar file {sidecar}: {e}")


def _get_conn() -> sqlite3.Connection:
    """Open a SQLite connection with WAL journal mode and safe PRAGMA settings.

    WAL (Write-Ahead Logging) solves concurrent-write locking errors:
    - Multiple readers never block writers
    - A single writer never blocks readers
    - busy_timeout prevents 'database is locked' exceptions under load
    """
    try:
        db_dir = os.path.dirname(DB_PATH)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")       # enable WAL mode
        conn.execute("PRAGMA synchronous=NORMAL")      # safe & fast (vs FULL)
        conn.execute("PRAGMA busy_timeout=5000")       # wait 5s before giving up
        conn.execute("PRAGMA foreign_keys=ON")         # enforce FK constraints
        return conn
    except sqlite3.DatabaseError as e:
        if "malformed" in str(e).lower() or "disk image" in str(e).lower():
            logger.error(f"Database file at {DB_PATH} is malformed ({e}). Resetting DB file.")
            _recover_malformed_db()
            conn = sqlite3.connect(DB_PATH, timeout=10)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        raise


# ---------------------------------------------------------------------------
# Database Backend Abstraction (OSS-friendly: swap SQLite ↔ PostgreSQL via .env)
# ---------------------------------------------------------------------------

class DatabaseBackend(ABC):
    """Abstract interface for the persistence layer.
    Override to add a new backend (e.g. MySQL, DuckDB) without touching callers.
    """

    @abstractmethod
    @contextmanager
    def connect(self):
        """Yield a DB-API 2.0 compatible connection (auto-commit/close on exit)."""
        ...

    @abstractmethod
    def translate_placeholder(self, sql: str) -> str:
        """Translate SQLite '?' placeholder to backend placeholder (e.g. %s)."""
        ...

    @abstractmethod
    def init_schema(self) -> None:
        """Create tables, indexes, and run migrations for this backend."""
        ...


class SQLiteBackend(DatabaseBackend):
    """Default backend: SQLite with WAL mode enabled."""

    @contextmanager
    def connect(self):
        gen = _guard_generation
        try:
            conn = _get_conn()
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            wrapped = _wrap_db_failure(exc, gen, backend=self)
            if wrapped is not None:
                raise wrapped from exc
            raise
        try:
            yield conn
            mark_db_up(gen=gen)
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            # Python 3.11 sqlite3 keeps the write lock after close() unless
            # rollback ran. A unique-constraint error would then lock later tests.
            try:
                conn.rollback()
            except Exception:
                pass
            wrapped = _wrap_db_failure(exc, gen, backend=self)
            if wrapped is not None:
                raise wrapped from exc
            raise
        finally:
            conn.close()

    def translate_placeholder(self, sql: str) -> str:
        return sql

    def init_schema(self) -> None:
        _init_sqlite_schema()


def _env_positive_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(float(raw))
    except ValueError:
        return default
    if value < minimum:
        return default
    return value


def _postgres_connect_args(timeout_s: float | None = None) -> dict:
    """psycopg/psycopg2 connect_args.

    libpq connect_timeout is integer seconds and values below 2 are treated as 2.
    Auth lookup is bounded to 1.5s; we still pass connect_timeout=2 (and
    tcp_user_timeout=2000ms) instead of int(1.5)==1, which made the first
    request ~1s via tcp_user_timeout=1000. statement_timeout follows the
    caller bound in milliseconds.
    """
    connect_timeout = max(
        _LIBPQ_MIN_CONNECT_TIMEOUT_S,
        _env_positive_int("HERMES_DB_CONNECT_TIMEOUT_S", 3),
    )
    # ponytail: 3s statement_timeout; raise HERMES_DB_STATEMENT_TIMEOUT_MS if exports stall
    statement_ms = _env_positive_int("HERMES_DB_STATEMENT_TIMEOUT_MS", 3000)
    if timeout_s is not None:
        bounded = max(0.5, float(timeout_s))
        if bounded < _LIBPQ_MIN_CONNECT_TIMEOUT_S:
            connect_timeout = _LIBPQ_MIN_CONNECT_TIMEOUT_S
        else:
            connect_timeout = max(
                _LIBPQ_MIN_CONNECT_TIMEOUT_S,
                min(connect_timeout, int(bounded)),
            )
        statement_ms = max(1, min(statement_ms, int(bounded * 1000)))
    return {
        "connect_timeout": connect_timeout,
        "options": f"-c statement_timeout={statement_ms}",
        "keepalives": 1,
        "keepalives_idle": 1,
        "keepalives_interval": 1,
        "keepalives_count": 2,
        "tcp_user_timeout": connect_timeout * 1000,
    }


def _unpooled_pg_connect(dsn: str, connect_kwargs: dict):
    """psycopg2 or psycopg3. Always pass tcp_user_timeout (libpq ms)."""
    try:
        import psycopg2
        try:
            return psycopg2.connect(dsn, **connect_kwargs)
        except TypeError:
            kw = dict(connect_kwargs)
            kw.pop("tcp_user_timeout", None)
            return psycopg2.connect(dsn, **kw)
    except ImportError:
        import psycopg
        tut = connect_kwargs.get("tcp_user_timeout")
        dsn_v3 = dsn
        if tut is not None:
            sep = "&" if "?" in dsn_v3 else "?"
            dsn_v3 = f"{dsn_v3}{sep}tcp_user_timeout={int(tut)}"
        kw = {
            "connect_timeout": int(connect_kwargs["connect_timeout"]),
            "options": connect_kwargs.get("options"),
        }
        return psycopg.connect(dsn_v3, **{k: v for k, v in kw.items() if v is not None})


POSTGRES_POOL_SIZE = 5
POSTGRES_MAX_OVERFLOW = 10


def postgres_pool_cap() -> int:
    """SQLAlchemy QueuePool hard cap: pool_size + max_overflow."""
    return POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW


def _postgres_engine_kwargs() -> dict:
    pool_timeout = _env_positive_int("HERMES_DB_POOL_TIMEOUT_S", 3)
    return {
        "pool_pre_ping": True,
        "pool_size": POSTGRES_POOL_SIZE,
        "max_overflow": POSTGRES_MAX_OVERFLOW,
        "pool_timeout": pool_timeout,
        "pool_recycle": 1800,
        "connect_args": _postgres_connect_args(),
    }


class PostgresBackend(DatabaseBackend):
    """Optional PostgreSQL backend — activated via DATABASE_URL env var.

    Requires: pip install sqlalchemy psycopg2-binary
    (or: uv add sqlalchemy psycopg2-binary)
    """

    def __init__(self, url: str):
        try:
            from sqlalchemy import create_engine
        except ImportError as e:
            raise ImportError(
                "PostgreSQL backend requires SQLAlchemy and psycopg.\n"
                "Install with: pip install sqlalchemy psycopg[binary]"
            ) from e

        # Prefer psycopg v3 if installed, else fallback to psycopg2
        if url.startswith("postgresql://") or url.startswith("postgres://"):
            try:
                import psycopg  # noqa: F401
                url = url.replace("postgresql://", "postgresql+psycopg://", 1).replace("postgres://", "postgresql+psycopg://", 1)
            except ImportError:
                pass

        self._url = url
        try:
            self._engine = create_engine(url, **_postgres_engine_kwargs())
        except (ImportError, ModuleNotFoundError) as e:
            raise ImportError(
                "PostgreSQL backend requires SQLAlchemy and psycopg (or psycopg2).\n"
                "Install with: pip install sqlalchemy psycopg[binary]"
            ) from e

    def _connect_raw(self):
        bound = lookup_timeout_s()
        if bound is None:
            return self._engine.raw_connection()
        args = _postgres_connect_args(timeout_s=bound)
        dsn = str(self._url).replace("postgresql+psycopg2://", "postgresql://").replace(
            "postgresql+psycopg://", "postgresql://"
        )
        connect_kwargs = {
            "connect_timeout": int(args["connect_timeout"]),
            "options": args["options"],
            "tcp_user_timeout": int(args["tcp_user_timeout"]),
        }
        return _unpooled_pg_connect(dsn, connect_kwargs)

    def probe_liveness(self) -> tuple[bool, BaseException | None]:
        """Unpooled SELECT 1 with a short TCP timeout. Does not use the QueuePool."""
        args = _postgres_connect_args(timeout_s=_LIBPQ_MIN_CONNECT_TIMEOUT_S)
        dsn = str(self._url).replace("postgresql+psycopg2://", "postgresql://").replace(
            "postgresql+psycopg://", "postgresql://"
        )
        connect_kwargs = {
            "connect_timeout": int(args["connect_timeout"]),
            "options": "-c statement_timeout=500",
            "tcp_user_timeout": 500,
        }
        conn = None
        try:
            conn = _unpooled_pg_connect(dsn, connect_kwargs)
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            return True, None
        except Exception as exc:
            return False, exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    @contextmanager
    def connect(self):
        """Yield a psycopg2 raw connection from the SQLAlchemy pool."""
        if db_is_down():
            raise DatabaseUnavailable("database unavailable")
        gen = _guard_generation
        try:
            raw_conn = self._connect_raw()
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            wrapped = _wrap_db_failure(exc, gen, backend=self)
            if wrapped is not None:
                raise wrapped from exc
            raise
        try:
            yield raw_conn
            raw_conn.commit()
            mark_db_up(gen=gen)
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            try:
                raw_conn.rollback()
            except Exception:
                pass
            wrapped = _wrap_db_failure(exc, gen, backend=self)
            if wrapped is not None:
                raise wrapped from exc
            raise
        finally:
            raw_conn.close()

    def translate_placeholder(self, sql: str) -> str:
        s = re.sub(r"(?<!%)%(?!%)", "%%", sql)
        s = s.replace("?", "%s")
        if "INSERT OR REPLACE INTO subagent_memory" in s:
            s = s.replace("INSERT OR REPLACE INTO subagent_memory", "INSERT INTO subagent_memory")
            if "ON CONFLICT" not in s:
                s = s.rstrip().rstrip(";") + " ON CONFLICT (subagent_id, key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at"
        elif "INSERT OR REPLACE INTO distilled_skills" in s:
            s = s.replace("INSERT OR REPLACE INTO distilled_skills", "INSERT INTO distilled_skills")
            if "ON CONFLICT" not in s:
                s = s.rstrip().rstrip(";") + " ON CONFLICT (skill_name) DO UPDATE SET title = EXCLUDED.title, file_path = EXCLUDED.file_path, trigger_conditions = EXCLUDED.trigger_conditions, content = EXCLUDED.content"
        elif "INSERT OR REPLACE INTO app_settings" in s:
            s = s.replace("INSERT OR REPLACE INTO app_settings", "INSERT INTO app_settings")
            if "ON CONFLICT" not in s:
                s = s.rstrip().rstrip(";") + " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        elif "INSERT OR IGNORE INTO app_settings" in s:
            s = s.replace("INSERT OR IGNORE INTO app_settings", "INSERT INTO app_settings")
            if "ON CONFLICT" not in s:
                s = s.rstrip().rstrip(";") + " ON CONFLICT (key) DO NOTHING"
        elif "INSERT OR IGNORE INTO undistillable_logs" in s:
            s = s.replace("INSERT OR IGNORE INTO undistillable_logs", "INSERT INTO undistillable_logs")
            if "ON CONFLICT" not in s:
                s = s.rstrip().rstrip(";") + " ON CONFLICT (decision_log_id) DO NOTHING"
        elif "INSERT OR IGNORE INTO decision_log_checkpoints" in s:
            s = s.replace("INSERT OR IGNORE INTO decision_log_checkpoints", "INSERT INTO decision_log_checkpoints")
            if "ON CONFLICT" not in s:
                s = s.rstrip().rstrip(";") + " ON CONFLICT (tenant_id, seq) DO NOTHING"
        elif "INSERT OR REPLACE INTO subagents" in s:
            s = s.replace("INSERT OR REPLACE INTO subagents", "INSERT INTO subagents")
            if "ON CONFLICT" not in s:
                s = s.rstrip().rstrip(";") + " ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, description = EXCLUDED.description, system_prompt = EXCLUDED.system_prompt, tools = EXCLUDED.tools, category = EXCLUDED.category, updated_at = EXCLUDED.updated_at"
        elif "INSERT OR REPLACE INTO session_metadata" in s:
            s = s.replace("INSERT OR REPLACE INTO session_metadata", "INSERT INTO session_metadata")
            if "ON CONFLICT" not in s:
                s = s.rstrip().rstrip(";") + " ON CONFLICT (session_id) DO UPDATE SET title = EXCLUDED.title, agent_id = EXCLUDED.agent_id, is_scheduled = EXCLUDED.is_scheduled, job_id = EXCLUDED.job_id, schedule_type = EXCLUDED.schedule_type, schedule_info = EXCLUDED.schedule_info"
        elif "INSERT OR REPLACE INTO" in s:
            s = s.replace("INSERT OR REPLACE INTO", "INSERT INTO")
        return s

    def init_schema(self) -> None:
        _init_postgres_schema()


def _create_backend() -> DatabaseBackend:
    """Factory: read DATABASE_URL from environment and return the right backend.

    Configuration (in .env):
        # SQLite (default — no config needed, WAL enabled automatically)
        # DATABASE_URL=   ← leave blank or omit

        # PostgreSQL (optional):
        # DATABASE_URL=postgresql://user:password@localhost:5432/hermes
    """
    url = os.environ.get("DATABASE_URL", "").strip()
    if url.startswith("postgresql"):
        logger.info("Database backend: PostgreSQL (%s)", url.split("@")[-1])
        try:
            return PostgresBackend(url)
        except Exception as e:
            logger.warning(
                "PostgreSQL backend initialization failed (%s); falling back to SQLite with WAL mode (path=%s)",
                e,
                DB_PATH,
            )
            _apply_sqlite_path_override()
            return SQLiteBackend()
    _apply_sqlite_path_override()
    logger.info("Database backend: SQLite with WAL mode (path=%s)", DB_PATH)
    return SQLiteBackend()


def _apply_sqlite_path_override() -> None:
    """``HERMES_SQLITE_PATH`` points a gateway subprocess at its own sqlite file."""
    global DB_PATH, DB_DIR
    override = os.environ.get("HERMES_SQLITE_PATH", "").strip()
    if not override:
        return
    DB_PATH = override
    DB_DIR = os.path.dirname(os.path.abspath(override)) or "."
    os.makedirs(DB_DIR, exist_ok=True)


# Module-level singleton backend
_backend: Optional[DatabaseBackend] = None
_init_db_lock = threading.Lock()
_schema_initialized: bool = False


def _get_backend() -> DatabaseBackend:
    """Return the module-level backend, initializing lazily on first call."""
    global _backend
    if _backend is None:
        _backend = _create_backend()
    return _backend


_down_until = 0.0
_guard_generation = 0
_lookup_timeout = threading.local()
_probe_lock = threading.Lock()
_probe_result: tuple[float, bool, int] | None = None
_PROBE_TTL_S = 0.2


def db_guard_generation() -> int:
    return _guard_generation


@contextmanager
def bound_lookup_timeout(timeout_s: float):
    """Bound connect/statement time for one auth/session/user lookup (this thread)."""
    prev = getattr(_lookup_timeout, "value", None)
    _lookup_timeout.value = float(timeout_s)
    try:
        yield
    finally:
        _lookup_timeout.value = prev


def lookup_timeout_s() -> float | None:
    value = getattr(_lookup_timeout, "value", None)
    return float(value) if value is not None else None


def db_cooldown_s() -> float:
    return float(_env_positive_int("HERMES_DB_DOWN_COOLDOWN_S", 3, minimum=1))


_dispose_threads: list[threading.Thread] = []


def invalidate_db_pool() -> None:
    """Drop pooled sockets without blocking the caller (paused TCP close can hang)."""
    _dispose_threads[:] = [t for t in _dispose_threads if t.is_alive()]
    engine = getattr(_backend, "_engine", None)
    if engine is None:
        return

    def _dispose():
        try:
            engine.dispose(close=False)
        except TypeError:
            try:
                engine.dispose()
            except Exception as exc:
                logger.warning("database pool dispose failed (%s)", type(exc).__name__)
        except Exception as exc:
            logger.warning("database pool dispose failed (%s)", type(exc).__name__)

    thread = threading.Thread(target=_dispose, daemon=True, name="hermes-db-dispose")
    _dispose_threads.append(thread)
    thread.start()


def mark_db_down() -> None:
    """Fail-closed: skip the DB for a short cooldown and drop pooled sockets."""
    global _down_until, _guard_generation, _probe_result
    _guard_generation += 1
    _down_until = time.monotonic() + db_cooldown_s()
    _probe_result = (time.monotonic(), False, _guard_generation)
    invalidate_db_pool()
    try:
        from backend.db_guard import abandon_hung_db_workers, clear_status_ping_cache
        abandon_hung_db_workers()
        clear_status_ping_cache()
    except Exception:
        pass


def mark_db_up(*, gen: int | None = None) -> None:
    """Clear the breaker after a confirmed success.

    A success that started before a newer outage (stale gen) must not resume
    traffic against a database that has since gone down. Every accepted
    success bumps generation so an in-flight probe started before this
    success cannot mark the database down afterward. The /api/status TTL
    cache is dropped only on down → up so a ping while already up reuses
    the TTL.
    """
    global _down_until, _guard_generation, _probe_result
    if gen is not None and gen != _guard_generation:
        return
    was_down = _down_until != 0.0
    _down_until = 0.0
    _guard_generation += 1
    _probe_result = (time.monotonic(), True, _guard_generation)
    if was_down:
        try:
            from backend.db_guard import clear_status_ping_cache
            clear_status_ping_cache()
        except Exception:
            pass


def db_is_down() -> bool:
    return time.monotonic() < _down_until


def _probe_select_1() -> tuple[bool, BaseException | None]:
    """Fresh connection + SELECT 1. Does not check out of QueuePool."""
    backend = _backend
    if backend is None:
        return False, OSError("could not connect to server")
    probe = getattr(backend, "probe_liveness", None)
    if probe is not None:
        result = probe()
        if isinstance(result, tuple) and len(result) == 2:
            return bool(result[0]), result[1]
        return bool(result), None
    conn = None
    try:
        conn = _get_conn()
        cur = conn.execute("SELECT 1")
        cur.fetchone()
        return True, None
    except Exception as exc:
        return False, exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _probe_db_reachable(*, gen: int | None = None) -> bool:
    """Single-flight liveness probe so a burst does not stampede the listener.

    Only a connectivity failure counts as unreachable. QueryCanceled / lock
    / pool errors mean the listener answered. A probe that started before a
    breaker reset must not publish a down cache for the new generation.
    """
    global _probe_result
    expected = _guard_generation if gen is None else gen
    with _probe_lock:
        now = time.monotonic()
        cached = _probe_result
        if (
            cached is not None
            and now - cached[0] < _PROBE_TTL_S
            and cached[2] == expected
            and expected == _guard_generation
        ):
            return cached[1]
        if expected != _guard_generation:
            return True
        ok, exc = _probe_select_1()
        if expected != _guard_generation:
            return True
        if ok or (exc is not None and is_request_db_error(exc)):
            _probe_result = (time.monotonic(), True, expected)
            return True
        if exc is not None and is_connectivity_error(exc):
            _probe_result = (time.monotonic(), False, expected)
            return False
        _probe_result = (time.monotonic(), True, expected)
        return True


def note_connectivity_failure(
    exc: BaseException,
    *,
    gen: int | None = None,
    backend: Optional["DatabaseBackend"] = None,
) -> bool:
    """Trip the breaker only for a confirmed outage.

    Connect-level failures (refused, DNS, connect timeout) are themselves the
    confirmation. Other connectivity-shaped errors need a single-flight unpooled
    SELECT 1 so a killed session or a misclassified timeout cannot 503 everyone.
    A stale backend (replaced after the caller started) must not trip.
    """
    if backend is not None and backend is not _backend:
        return db_is_down()
    start_gen = _guard_generation if gen is None else gen
    if start_gen != _guard_generation:
        return db_is_down()
    if isinstance(exc, DatabaseUnavailable):
        return db_is_down()
    if not is_connectivity_error(exc):
        return False
    if db_is_down():
        return True
    if _is_connect_level_failure(exc) or not _probe_db_reachable(gen=start_gen):
        if backend is not None and backend is not _backend:
            return db_is_down()
        if start_gen != _guard_generation:
            return db_is_down()
        mark_db_down()
        return True
    return False


def note_deadline_timeout(gen: int | None = None) -> bool:
    """asyncio/gateway deadline: do not block the event loop on a probe.

    If a recent probe already failed, trip now. Otherwise confirm in a
    background thread so this request can 503 without stalling other waits.
    Capture generation at start so a leftover probe cannot trip after reset.
    """
    start_gen = _guard_generation if gen is None else gen
    if start_gen != _guard_generation:
        return db_is_down()
    if db_is_down():
        return True
    now = time.monotonic()
    cached = _probe_result
    if (
        cached is not None
        and now - cached[0] < _PROBE_TTL_S
        and cached[1] is False
        and cached[2] == start_gen
    ):
        mark_db_down()
        return True

    def _confirm():
        if start_gen != _guard_generation:
            return
        if not _probe_db_reachable(gen=start_gen):
            if start_gen != _guard_generation:
                return
            mark_db_down()

    threading.Thread(target=_confirm, daemon=True, name="hermes-db-probe").start()
    return db_is_down()


def _wrap_db_failure(
    exc: BaseException,
    gen: int | None = None,
    backend: Optional["DatabaseBackend"] = None,
) -> Optional[DatabaseUnavailable]:
    if isinstance(exc, DatabaseUnavailable):
        return exc
    if is_connectivity_error(exc):
        note_connectivity_failure(exc, gen=gen, backend=backend)
        return DatabaseUnavailable("database unavailable")
    if is_request_db_error(exc):
        return DatabaseUnavailable("database unavailable")
    return None


def ping_db() -> bool:
    """Cheap unpooled liveness probe. Never raises; False on any connect/query error."""
    if db_is_down():
        return False
    gen = _guard_generation
    try:
        ok, exc = _probe_select_1()
        if ok or (exc is not None and is_request_db_error(exc)):
            # QueryCanceled / lock / pool: listener answered. Stay up.
            mark_db_up(gen=gen)
            return True
        if gen == _guard_generation and exc is not None:
            note_connectivity_failure(exc, gen=gen)
        return False
    except Exception as exc:
        logger.warning("database ping failed (%s)", type(exc).__name__)
        if gen == _guard_generation and is_connectivity_error(exc):
            note_connectivity_failure(exc, gen=gen)
        return False


def reset_db_breaker_for_tests() -> None:
    """Clear the process-wide DB-down cooldown. Does not replace executors."""
    global _down_until, _guard_generation, _probe_result
    _guard_generation += 1
    _down_until = 0.0
    _probe_result = None
    pending = list(_dispose_threads)
    _dispose_threads.clear()
    for thread in pending:
        thread.join(timeout=0.5)
    try:
        from backend.db_guard import clear_status_ping_cache
        clear_status_ping_cache()
    except Exception:
        pass


def reset_db_guard_for_tests() -> None:
    reset_db_breaker_for_tests()
    try:
        from backend.db_guard import reset_executors_for_tests
        reset_executors_for_tests()
    except Exception:
        pass


def _set_backend_for_tests(backend: Optional[DatabaseBackend]) -> None:
    """Test-only hook to inject or reset the backend singleton."""
    global _backend, _schema_initialized
    old = _backend
    _backend = backend
    _schema_initialized = False
    reset_db_breaker_for_tests()
    engine = getattr(old, "_engine", None) if old is not None and old is not backend else None
    if engine is not None:
        try:
            engine.dispose()
        except Exception:
            pass


def install_approval_decisions(cursor) -> None:
    """Create the append-only approval decision table and its SQLite guards."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS approval_decisions (
            seq           INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id     TEXT NOT NULL DEFAULT 'default',
            request_id    INTEGER NOT NULL,
            event         TEXT NOT NULL,
            actor_subject TEXT NOT NULL,
            actor_roles   TEXT NOT NULL,
            auth_method   TEXT NOT NULL,
            action_name   TEXT NOT NULL,
            payload_hash  TEXT NOT NULL,
            bundle_hash   TEXT,
            reason        TEXT,
            occurred_at   TEXT NOT NULL,
            prev_hash     TEXT NOT NULL,
            entry_hash    TEXT NOT NULL UNIQUE
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_decisions_request ON approval_decisions(request_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_decisions_tenant_seq ON approval_decisions(tenant_id, seq)"
    )
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS approval_decisions_no_update
        BEFORE UPDATE ON approval_decisions
        BEGIN
            SELECT RAISE(ABORT, 'approval_decisions is append-only');
        END
    """)
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS approval_decisions_no_delete
        BEFORE DELETE ON approval_decisions
        BEGIN
            SELECT RAISE(ABORT, 'approval_decisions is append-only');
        END
    """)
    install_decision_log_checkpoints(cursor)


def install_decision_log_checkpoints(cursor) -> None:
    """Idempotent checkpoint table. Same SQL on SQLite and Postgres."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS decision_log_checkpoints (
            tenant_id TEXT NOT NULL DEFAULT 'default',
            seq INTEGER NOT NULL,
            head_hash TEXT NOT NULL,
            signed_at TEXT NOT NULL,
            installation_id TEXT NOT NULL,
            signature TEXT NOT NULL,
            PRIMARY KEY (tenant_id, seq)
        )
    """)


def _budget_reservation_columns(cursor) -> list[str]:
    if isinstance(_get_backend(), PostgresBackend):
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'budget_reservations'"
        )
        return [r[0] for r in (cursor.fetchall() or [])]
    cursor.execute("PRAGMA table_info(budget_reservations)")
    return [r[1] for r in (cursor.fetchall() or [])]


def install_atomic_state_schema(cursor) -> None:
    """Idempotent ledger + unique skill install index.

    Reverse: DROP TABLE budget_reservations; DROP TABLE budget_reservation_totals;
    DROP INDEX idx_marketplace_installations_skill_id.
    """
    cols = [c.lower() for c in _budget_reservation_columns(cursor)]
    if cols and "reserved_usd" in cols and "amount_micro" not in cols:
        cursor.execute("DROP TABLE IF EXISTS budget_reservations")
        cursor.execute("DROP TABLE IF EXISTS budget_reservation_totals")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS budget_reservation_totals (
            scope TEXT NOT NULL,
            period TEXT NOT NULL,
            session_id TEXT NOT NULL,
            reserved_micro BIGINT NOT NULL DEFAULT 0,
            PRIMARY KEY (scope, period, session_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS budget_reservations (
            id TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            period TEXT NOT NULL,
            session_id TEXT NOT NULL,
            amount_micro BIGINT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_budget_reservations_expiry
        ON budget_reservations (expires_at)
    """)
    cursor.execute(
        "SELECT skill_id FROM marketplace_installations GROUP BY skill_id HAVING COUNT(*) > 1"
    )
    dupes = cursor.fetchall() or []
    if dupes:
        logger.warning(
            "marketplace_installations unique skill_id index skipped; duplicate_skill_id_groups=%s",
            len(dupes),
        )
        return
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_marketplace_installations_skill_id
        ON marketplace_installations (skill_id)
    """)


_stripe_reference_skip_logged = False


def _warn_skipped_stripe_reference_index(groups: int | str) -> None:
    global _stripe_reference_skip_logged
    if _stripe_reference_skip_logged:
        return
    _stripe_reference_skip_logged = True
    logger.warning(
        "marketplace_ledger unique reference index skipped; duplicate_reference_groups=%s",
        groups,
    )


def _duplicate_stripe_reference_groups(cursor) -> int:
    cursor.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT reference_id
            FROM marketplace_ledger
            WHERE provider = 'stripe'
              AND transaction_type = 'purchase'
              AND reference_id IS NOT NULL
              AND reference_id <> ''
            GROUP BY reference_id
            HAVING COUNT(*) > 1
        ) AS duplicate_reference_groups
        """
    )
    row = cursor.fetchone()
    return int(row[0] if row else 0)


def install_stripe_webhook_schema(cursor) -> None:
    """Unique Stripe purchase reference plus onboarding event watermark.

    reference_id for a purchase is the Checkout Session id. Stripe redelivery
    keeps that id, and rows written before this index already store it.

    account.updated stores event.created (unix seconds). Equal timestamps cannot
    be ordered; the first applied write wins. A missing created only moves
    onboarding from 0 to 1.

    Reverse: DROP INDEX IF EXISTS idx_marketplace_ledger_stripe_reference;
    ALTER TABLE marketplace_developers DROP COLUMN stripe_event_created.
    """
    cols = _marketplace_developer_columns(cursor)
    if "stripe_event_created" not in cols:
        try:
            cursor.execute(
                "ALTER TABLE marketplace_developers ADD COLUMN stripe_event_created BIGINT"
            )
        except Exception as exc:
            text = str(exc).lower()
            if "duplicate column" not in text and "already exists" not in text:
                raise
    # ponytail: claim token is released on Stripe error; stale after STRIPE_CONNECT_CLAIM_TTL_SECONDS
    if "stripe_claim_token" not in cols:
        try:
            cursor.execute(
                "ALTER TABLE marketplace_developers ADD COLUMN stripe_claim_token TEXT"
            )
        except Exception as exc:
            text = str(exc).lower()
            if "duplicate column" not in text and "already exists" not in text:
                raise
    if "stripe_claim_at" not in cols:
        try:
            cursor.execute(
                "ALTER TABLE marketplace_developers ADD COLUMN stripe_claim_at BIGINT"
            )
        except Exception as exc:
            text = str(exc).lower()
            if "duplicate column" not in text and "already exists" not in text:
                raise
    groups = _duplicate_stripe_reference_groups(cursor)
    if groups:
        _warn_skipped_stripe_reference_index(groups)
        return
    cursor.execute("SAVEPOINT stripe_ledger_ref_idx")
    try:
        cursor.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_marketplace_ledger_stripe_reference
            ON marketplace_ledger (reference_id)
            WHERE provider = 'stripe'
              AND transaction_type = 'purchase'
              AND reference_id IS NOT NULL
              AND reference_id <> ''
            """
        )
        cursor.execute("RELEASE SAVEPOINT stripe_ledger_ref_idx")
    except Exception as exc:
        cursor.execute("ROLLBACK TO SAVEPOINT stripe_ledger_ref_idx")
        cursor.execute("RELEASE SAVEPOINT stripe_ledger_ref_idx")
        if not _is_unique_violation(exc):
            raise
        try:
            groups = _duplicate_stripe_reference_groups(cursor)
        except Exception:
            groups = "recount failed"
        if not groups:
            groups = "unknown"
        _warn_skipped_stripe_reference_index(groups)


def _marketplace_developer_columns(cursor) -> set[str]:
    if isinstance(_get_backend(), PostgresBackend):
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'marketplace_developers'"
        )
        return {str(r[0]).lower() for r in (cursor.fetchall() or [])}
    cursor.execute("PRAGMA table_info(marketplace_developers)")
    return {str(r[1]).lower() for r in (cursor.fetchall() or [])}


def install_approval_evidence(cursor) -> None:
    """Reject UPDATE on approval_evidence. DELETE stays so request cleanup can cascade."""
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS approval_evidence_no_update
        BEFORE UPDATE ON approval_evidence
        BEGIN
            SELECT RAISE(ABORT, 'approval_evidence is append-only');
        END
    """)


def install_approval_evidence_postgres(cursor) -> None:
    """Postgres twin of install_approval_evidence. UPDATE raises. DELETE does not."""
    cursor.execute("""
        CREATE OR REPLACE FUNCTION approval_evidence_append_only()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'approval_evidence is append-only';
        END;
        $$
    """)
    cursor.execute("DROP TRIGGER IF EXISTS approval_evidence_no_update ON approval_evidence")
    cursor.execute("""
        CREATE TRIGGER approval_evidence_no_update
        BEFORE UPDATE ON approval_evidence
        FOR EACH ROW EXECUTE PROCEDURE approval_evidence_append_only()
    """)


def install_approval_decisions_postgres(cursor) -> None:
    """Postgres twin of install_approval_decisions. UPDATE and DELETE raise."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS approval_decisions (
            seq           BIGSERIAL PRIMARY KEY,
            tenant_id     TEXT NOT NULL DEFAULT 'default',
            request_id    BIGINT NOT NULL,
            event         TEXT NOT NULL,
            actor_subject TEXT NOT NULL,
            actor_roles   TEXT NOT NULL,
            auth_method   TEXT NOT NULL,
            action_name   TEXT NOT NULL,
            payload_hash  TEXT NOT NULL,
            bundle_hash   TEXT,
            reason        TEXT,
            occurred_at   TEXT NOT NULL,
            prev_hash     TEXT NOT NULL,
            entry_hash    TEXT NOT NULL UNIQUE
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_decisions_request ON approval_decisions(request_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_decisions_tenant_seq ON approval_decisions(tenant_id, seq)"
    )
    cursor.execute("""
        CREATE OR REPLACE FUNCTION approval_decisions_append_only()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'approval_decisions is append-only';
        END;
        $$
    """)
    cursor.execute("DROP TRIGGER IF EXISTS approval_decisions_no_update ON approval_decisions")
    cursor.execute("DROP TRIGGER IF EXISTS approval_decisions_no_delete ON approval_decisions")
    cursor.execute("""
        CREATE TRIGGER approval_decisions_no_update
        BEFORE UPDATE ON approval_decisions
        FOR EACH ROW EXECUTE PROCEDURE approval_decisions_append_only()
    """)
    cursor.execute("""
        CREATE TRIGGER approval_decisions_no_delete
        BEFORE DELETE ON approval_decisions
        FOR EACH ROW EXECUTE PROCEDURE approval_decisions_append_only()
    """)
    install_decision_log_checkpoints(cursor)


# ---------------------------------------------------------------------------
# Module-level helper execution functions (SQL parameter translation handled)
# ---------------------------------------------------------------------------

def _execute(sql: str, params: tuple = ()) -> list:
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    try:
        backend = _get_backend()
        sql_translated = backend.translate_placeholder(sql)
        with backend.connect() as conn:
            cur = conn.cursor()
            if params:
                cur.execute(sql_translated, params)
            else:
                cur.execute(sql_translated)
            conn.commit()
            try:
                return cur.fetchall()
            except Exception:
                return []
    except DatabaseUnavailable:
        raise
    except Exception as exc:
        wrapped = _wrap_db_failure(exc)
        if wrapped is not None:
            raise wrapped from exc
        raise


def _executemany(sql: str, params_list: list) -> None:
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    try:
        backend = _get_backend()
        sql_translated = backend.translate_placeholder(sql)
        with backend.connect() as conn:
            cur = conn.cursor()
            cur.executemany(sql_translated, params_list)
            conn.commit()
    except DatabaseUnavailable:
        raise
    except Exception as exc:
        wrapped = _wrap_db_failure(exc)
        if wrapped is not None:
            raise wrapped from exc
        raise


def _lastrowid(sql: str, params: tuple = ()) -> Optional[int]:
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    try:
        return _lastrowid_inner(sql, params)
    except DatabaseUnavailable:
        raise
    except Exception as exc:
        wrapped = _wrap_db_failure(exc)
        if wrapped is not None:
            raise wrapped from exc
        raise


def _lastrowid_inner(sql: str, params: tuple = ()) -> Optional[int]:
    backend = _get_backend()
    sql_translated = backend.translate_placeholder(sql)
    if isinstance(backend, PostgresBackend):
        # PostgreSQL uses returning clause for insert ID
        if "returning" not in sql_translated.lower():
            sql_translated = sql_translated.rstrip(";") + " RETURNING id"
        with backend.connect() as conn:
            cur = conn.cursor()
            if params:
                cur.execute(sql_translated, params)
            else:
                cur.execute(sql_translated)
            row = cur.fetchone()
            conn.commit()
            return row[0] if row else None
    else:
        with backend.connect() as conn:
            cur = conn.cursor()
            if params:
                cur.execute(sql_translated, params)
            else:
                cur.execute(sql_translated)
            last_id = cur.lastrowid
            conn.commit()
            return last_id


def _rowcount(sql: str, params: tuple = ()) -> int:
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    try:
        backend = _get_backend()
        sql_translated = backend.translate_placeholder(sql)
        with backend.connect() as conn:
            cur = conn.cursor()
            if params:
                cur.execute(sql_translated, params)
            else:
                cur.execute(sql_translated)
            conn.commit()
            return cur.rowcount
    except DatabaseUnavailable:
        raise
    except Exception as exc:
        wrapped = _wrap_db_failure(exc)
        if wrapped is not None:
            raise wrapped from exc
        raise

# ---------------------------------------------------------------------------
# Pluggable schema creation & migrations
# ---------------------------------------------------------------------------

def init_db(force: bool = False):
    """Initializes the database and creates the tables if they don't exist."""
    with _init_db_lock:
        b = _get_backend()
        b.init_schema()
        backfill_pending_hires()
        try:
            cleanup_contaminated_decision_logs()
            purge_invalid_distilled_skills()
        except Exception as e:
            logger.debug(f"Post-init cleanup warning: {e}")
        try:
            from backend.auth import migrate_user_roles
            migrate_user_roles()
        except Exception as e:
            logger.warning("RBAC role migration skipped: %s", e)
        try:
            migrate_owner_ledger()
        except Exception as exc:
            logger.warning("owner ledger migration skipped (%s)", type(exc).__name__)
        try:
            from backend.auth import init_authz_provider
            init_authz_provider()
        except Exception:
            logger.error("authorization provider init failed; authorize() is fail-closed")


def _init_sqlite_schema():
    logger.info(f"Initializing SQLite database (path={DB_PATH})")
    os.makedirs(DB_DIR, exist_ok=True)
    conn = _get_conn()
    try:
        _do_init_sqlite_schema(conn)
    finally:
        conn.close()
    logger.info("SQLite Database initialized successfully.")


def _do_init_sqlite_schema(conn):
    cursor = conn.cursor()

    # Create chat messages table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            cost_usd REAL DEFAULT 0.0
        )
    """)

    # Create index for fast session lookups
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_session_id ON messages (session_id)
    """)

    # Run migration to add cost_usd if table existed before
    try:
        cursor.execute("ALTER TABLE messages ADD COLUMN cost_usd REAL DEFAULT 0.0")
        logger.info("Migrated messages table to include cost_usd column.")
    except sqlite3.OperationalError:
        pass

    # Create decision logs table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS decision_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            session_id TEXT NOT NULL,
            model TEXT NOT NULL,
            latency_ms INTEGER NOT NULL,
            success INTEGER NOT NULL,
            error TEXT,
            prompt_tokens_estimate INTEGER NOT NULL,
            user_message TEXT NOT NULL,
            assistant_response TEXT NOT NULL,
            traces TEXT NOT NULL
        )
    """)

    # Migration: add agent_id, completion_tokens_estimate, cost_usd to decision_logs
    cursor.execute("PRAGMA table_info(decision_logs)")
    existing_dec_cols = [row[1] for row in cursor.fetchall()]
    if "agent_id" not in existing_dec_cols:
        try:
            cursor.execute("ALTER TABLE decision_logs ADD COLUMN agent_id TEXT DEFAULT 'jarvis'")
            logger.info("Migrated decision_logs table to include agent_id column.")
        except sqlite3.OperationalError:
            pass
    if "completion_tokens_estimate" not in existing_dec_cols:
        try:
            cursor.execute("ALTER TABLE decision_logs ADD COLUMN completion_tokens_estimate INTEGER DEFAULT 0")
            logger.info("Migrated decision_logs table to include completion_tokens_estimate column.")
        except sqlite3.OperationalError:
            pass
    if "cost_usd" not in existing_dec_cols:
        try:
            cursor.execute("ALTER TABLE decision_logs ADD COLUMN cost_usd REAL DEFAULT 0.0")
            logger.info("Migrated decision_logs table to include cost_usd column.")
        except sqlite3.OperationalError:
            pass
    if "parent_message_id" not in existing_dec_cols:
        try:
            cursor.execute("ALTER TABLE decision_logs ADD COLUMN parent_message_id INTEGER DEFAULT NULL")
            logger.info("Migrated decision_logs table to include parent_message_id column.")
        except sqlite3.OperationalError:
            pass
    if "tool_calls_log" not in existing_dec_cols:
        try:
            cursor.execute("ALTER TABLE decision_logs ADD COLUMN tool_calls_log TEXT DEFAULT '[]'")
            logger.info("Migrated decision_logs table to include tool_calls_log column.")
        except sqlite3.OperationalError:
            pass

    # Create Graph RAG tables
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS graph_nodes (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            type TEXT,
            description TEXT,
            doc_id TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS graph_edges (
            source TEXT NOT NULL,
            target TEXT NOT NULL,
            description TEXT,
            weight REAL DEFAULT 1.0,
            doc_id TEXT,
            PRIMARY KEY (source, target, doc_id)
        )
    """)


    # Create activity logs table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            type TEXT NOT NULL,
            source TEXT NOT NULL,
            message TEXT NOT NULL,
            token_cost REAL DEFAULT 0.0
        )
    """)

    # Create subagents table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS subagents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            system_prompt TEXT NOT NULL,
            model TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Create distilled skills table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS distilled_skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            decision_log_id INTEGER,
            session_id TEXT NOT NULL,
            skill_name TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            file_path TEXT NOT NULL,
            trigger_conditions TEXT NOT NULL,
            content TEXT NOT NULL
        )
    """)

    # Create undistillable logs table (records skipped automation runs or rejected logs)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS undistillable_logs (
            decision_log_id INTEGER PRIMARY KEY,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    # Run migrations for dynamic agent network
    for col, definition in [
        ("agent_type", "TEXT DEFAULT 'agent'"),
        ("parent_id", "TEXT"),
        ("skills", "TEXT DEFAULT ''"),
        ("x", "INTEGER DEFAULT 100"),
        ("y", "INTEGER DEFAULT 100"),
        ("temperature", "REAL DEFAULT 0.7"),
        ("memory_engine", "TEXT DEFAULT 'default'"),
        ("origin", "TEXT DEFAULT 'manual'"),
        ("hire_reason", "TEXT DEFAULT ''"),
        ("last_used_at", "TEXT"),
        ("hire_status", "TEXT DEFAULT 'active'"),
    ]:
        try:
            cursor.execute(f"ALTER TABLE subagents ADD COLUMN {col} {definition}")
            logger.info(f"Added column {col} to subagents table.")
        except sqlite3.OperationalError:
            pass

    # Pre-populate default subagents if table is empty
    cursor.execute("SELECT COUNT(*) FROM subagents")
    if cursor.fetchone()[0] == 0:
        logger.info("Pre-populating default subagents.")
        default_model = os.environ.get("LLM_MODEL", "ollama/llama3")
        default_agents = _get_default_agents(default_model)
        cursor.executemany("""
            INSERT INTO subagents (id, name, system_prompt, model, agent_type, parent_id, skills, x, y, temperature)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, [t + (0.7,) for t in default_agents])
        logger.info("Successfully seeded default agents.")
    else:
        _migrate_existing_subagents_sqlite(cursor)

    # Create subagent memory table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS subagent_memory (
            subagent_id TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (subagent_id, key)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            event_type TEXT NOT NULL,
            message TEXT NOT NULL,
            status TEXT DEFAULT 'info',
            task TEXT DEFAULT '',
            metadata TEXT DEFAULT '{}'
        )
    """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_agent_events_agent_id ON agent_events (agent_id, id DESC)
    """)

    # Global app settings (KV store)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    cursor.execute("INSERT OR IGNORE INTO app_settings VALUES ('language', 'en')")

    # Create session metadata table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS session_metadata (
            session_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Migration: add columns to session_metadata if they don't exist
    cursor.execute("PRAGMA table_info(session_metadata)")
    existing_columns = [row[1] for row in cursor.fetchall()]

    new_cols = [
        ("agent_id", "TEXT"),
        ("is_scheduled", "INTEGER DEFAULT 0"),
        ("job_id", "TEXT"),
        ("schedule_type", "TEXT"),
        ("schedule_info", "TEXT"),
        ("daily_budget_usd", "REAL"),
        ("monthly_budget_usd", "REAL"),
    ]
    for col_name, col_type in new_cols:
        if col_name not in existing_columns:
            try:
                cursor.execute(f"ALTER TABLE session_metadata ADD COLUMN {col_name} {col_type}")
                logger.info("Migrated session_metadata table to include %s column.", col_name)
            except sqlite3.OperationalError as e:
                logger.error("Failed to migrate session_metadata table for column %s: %s", col_name, e)

    # Create approval requests table (Paperclip Governance Approval Queue)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS approval_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id TEXT NOT NULL,
            action_name TEXT NOT NULL,
            payload TEXT NOT NULL,
            description TEXT,
            status TEXT DEFAULT 'PENDING',
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            resolver_note TEXT
        )
    """)

    cursor.execute("PRAGMA table_info(approval_requests)")
    approval_cols = [row[1] for row in cursor.fetchall()]
    for col_name, col_type in (("bundle_hash", "TEXT"), ("session_id", "TEXT")):
        if col_name not in approval_cols:
            cursor.execute(f"ALTER TABLE approval_requests ADD COLUMN {col_name} {col_type}")

    # ponytail: ON DELETE CASCADE — foreign_keys=ON, and callers DELETE the parent row
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS approval_evidence (
            request_id   INTEGER PRIMARY KEY REFERENCES approval_requests(id) ON DELETE CASCADE,
            bundle_json  TEXT NOT NULL,
            bundle_hash  TEXT NOT NULL,
            schema_ver   INTEGER NOT NULL DEFAULT 1,
            created_at   TEXT NOT NULL
        )
    """)

    install_approval_evidence(cursor)
    install_approval_decisions(cursor)

    # Create tasks table (Paperclip Atomic Task Engine / Kanban Board)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            status TEXT DEFAULT 'BACKLOG',
            assigned_agent_id TEXT DEFAULT '',
            checkout_lock_until TEXT DEFAULT '',
            checkpoint_data TEXT DEFAULT '{}',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("PRAGMA table_info(tasks)")
    existing_task_cols = [row[1] for row in cursor.fetchall()]
    for t_col, t_type in [
        ("assigned_agent_id", "TEXT DEFAULT ''"),
        ("checkout_lock_until", "TEXT DEFAULT ''"),
        ("checkpoint_data", "TEXT DEFAULT '{}'"),
    ]:
        if t_col not in existing_task_cols:
            try:
                cursor.execute(f"ALTER TABLE tasks ADD COLUMN {t_col} {t_type}")
                logger.info("Migrated tasks table to include %s column.", t_col)
            except sqlite3.OperationalError:
                pass

    # Create RSS nodes table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS rss_nodes (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            feed_urls TEXT NOT NULL DEFAULT '',
            fetch_interval_minutes INTEGER DEFAULT 15,
            output_limit INTEGER DEFAULT 10,
            date_filter_days INTEGER DEFAULT 0,
            keywords_filter TEXT DEFAULT '',
            is_active INTEGER DEFAULT 1,
            x INTEGER DEFAULT 300,
            y INTEGER DEFAULT 200,
            connected_agents TEXT DEFAULT '',
            last_fetched_at TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Create RSS feed items table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS rss_feed_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL,
            feed_url TEXT DEFAULT '',
            guid TEXT NOT NULL,
            title TEXT NOT NULL,
            link TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            published_at TEXT DEFAULT '',
            fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(node_id, guid)
        )
    """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_rss_feed_items_node_id ON rss_feed_items (node_id, id DESC)
    """)

    # Create Marketplace tables
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS marketplace_skills (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            description TEXT DEFAULT '',
            author TEXT DEFAULT 'community',
            version TEXT DEFAULT '1.0.0',
            category TEXT DEFAULT 'general',
            tools TEXT DEFAULT '[]',
            price_type TEXT DEFAULT 'free',
            price_usd REAL DEFAULT 0.0,
            is_installed INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS marketplace_installations (
            id TEXT PRIMARY KEY,
            skill_id TEXT NOT NULL,
            installed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            config_json TEXT DEFAULT '{}',
            status TEXT DEFAULT 'active'
        )
    """)
    install_atomic_state_schema(cursor)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS marketplace_telemetry (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_id TEXT NOT NULL,
            subagent_id TEXT DEFAULT '',
            execution_time_ms INTEGER DEFAULT 0,
            tokens_used INTEGER DEFAULT 0,
            status_code TEXT DEFAULT '200',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS marketplace_developers (
            developer_id TEXT PRIMARY KEY,
            stripe_account_id TEXT DEFAULT '',
            onboarding_complete INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS marketplace_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            skill_id TEXT NOT NULL,
            amount_usd REAL NOT NULL,
            transaction_type TEXT NOT NULL,
            provider TEXT NOT NULL,
            reference_id TEXT DEFAULT '',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    install_stripe_webhook_schema(cursor)

    # Stage 17: Production Multi-Cluster Agent Mesh
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS mesh_nodes (
            node_id TEXT PRIMARY KEY,
            endpoint_url TEXT NOT NULL,
            display_name TEXT,
            capabilities TEXT,
            status TEXT,
            reporting_role TEXT,
            escalation_peer_id TEXT,
            last_seen REAL
        )
    """)

    _init_auth_tables(cursor)


    from backend.plugins import hook as _plugin_hook
    _plugin_hook("init_schema", cursor, "sqlite")

    _auto_heal_subagents_and_skills(cursor)
    conn.commit()



def _init_auth_tables(cursor) -> None:
    """Login sessions, hashed OTP state, and the users/role catalog."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS auth_sessions (
            token_sha256 TEXT PRIMARY KEY,
            subject TEXT NOT NULL DEFAULT 'local-admin',
            roles TEXT NOT NULL DEFAULT 'viewer',
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            last_seen_at INTEGER NOT NULL,
            revoked_at INTEGER
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS auth_otp (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            code_hash TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            locked INTEGER NOT NULL DEFAULT 0
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            email TEXT,
            role TEXT NOT NULL DEFAULT 'viewer',
            created_at INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS role_change_denials (
            kind TEXT NOT NULL,
            actor TEXT NOT NULL,
            target TEXT NOT NULL,
            window_start INTEGER NOT NULL,
            count INTEGER NOT NULL,
            flushed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (kind, actor, target, window_start)
        )
    """)


def _auto_heal_subagents_and_skills(cursor):
    """Auto-heal missing subagents, skills, messages, and session metadata from backup."""
    backup_path = os.path.join(DB_DIR, "hermes_corrupt_backup.db")
    if not os.path.exists(backup_path):
        return

    try:
        b_conn = sqlite3.connect(backup_path)
        b_cur = b_conn.cursor()

        # 1. Subagents
        try:
            b_cur.execute("SELECT id, name, system_prompt, model, agent_type, parent_id, skills, x, y, temperature FROM subagents")
            for a in b_cur.fetchall():
                cursor.execute("""
                    INSERT INTO subagents (id, name, system_prompt, model, agent_type, parent_id, skills, x, y, temperature)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO NOTHING
                """, a)
        except Exception as e:
            logger.warning("Auto-heal subagents warning: %s", e)

        # 2. Distilled skills
        try:
            b_cur.execute("SELECT created_at, decision_log_id, session_id, skill_name, title, file_path, trigger_conditions, content FROM distilled_skills")
            for sk in b_cur.fetchall():
                sk_list = list(sk)
                if not sk_list[0]: sk_list[0] = '2026-01-01T00:00:00Z'
                if not sk_list[2]: sk_list[2] = 'default'
                if not sk_list[5]: sk_list[5] = ''
                if not sk_list[6]: sk_list[6] = ''
                if not sk_list[7]: sk_list[7] = ''
                cursor.execute("""
                    INSERT INTO distilled_skills (created_at, decision_log_id, session_id, skill_name, title, file_path, trigger_conditions, content)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(skill_name) DO NOTHING
                """, sk_list)
        except Exception as e:
            logger.warning("Auto-heal skills warning: %s", e)

        # 3. Messages
        try:
            b_cur.execute("SELECT session_id, role, content, timestamp, cost_usd FROM messages")
            for msg in b_cur.fetchall():
                cursor.execute("""
                    INSERT INTO messages (session_id, role, content, timestamp, cost_usd)
                    SELECT ?, ?, ?, ?, ?
                    WHERE NOT EXISTS (
                        SELECT 1 FROM messages WHERE session_id = ? AND role = ? AND content = ? AND timestamp = ?
                    )
                """, (msg[0], msg[1], msg[2], msg[3], msg[4], msg[0], msg[1], msg[2], msg[3]))
        except Exception as e:
            logger.warning("Auto-heal messages warning: %s", e)

        # 4. Session metadata
        try:
            b_cur.execute("SELECT session_id, title, created_at, updated_at, agent_id FROM session_metadata")
            for sess in b_cur.fetchall():
                cursor.execute("""
                    INSERT INTO session_metadata (session_id, title, created_at, updated_at, agent_id)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO NOTHING
                """, sess)
        except Exception as e:
            logger.warning("Auto-heal sessions warning: %s", e)

        b_conn.close()
    except Exception as e:
        logger.error("Auto-heal failed: %s", e)


def _postgres_add_column_if_not_exists(cursor, conn, table: str, col: str, definition: str):
    """Safely check and add a column to a PostgreSQL table without throwing on concurrency or DuplicateColumn."""
    try:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {definition}")
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.debug(f"PostgreSQL Migration check/add column {col} to {table}: {e}")


def _init_postgres_schema():
    logger.info("Initializing PostgreSQL database schema")
    backend = _get_backend()
    with backend.connect() as conn:
        cursor = conn.cursor()
        has_lock = False
        try:
            # 1. Acquire PostgreSQL advisory lock to ensure serialization across parallel workers
            try:
                cursor.execute("SELECT pg_advisory_lock(42424242)")
                conn.commit()
                has_lock = True
            except Exception as lock_err:
                conn.rollback()
                logger.debug(f"pg_advisory_lock attempt notice: {lock_err}")

            # Create chat messages table (PostgreSQL uses SERIAL)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id SERIAL PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    cost_usd REAL DEFAULT 0.0
                )
            """)

            # Create index for fast session lookups
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_session_id ON messages (session_id)
            """)
            conn.commit()

            # PostgreSQL Migration helper: verify and add messages columns
            _postgres_add_column_if_not_exists(cursor, conn, "messages", "cost_usd", "REAL DEFAULT 0.0")

            # Create decision logs table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS decision_logs (
                    id SERIAL PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    latency_ms INTEGER NOT NULL,
                    success INTEGER NOT NULL,
                    error TEXT,
                    prompt_tokens_estimate INTEGER NOT NULL,
                    user_message TEXT NOT NULL,
                    assistant_response TEXT NOT NULL,
                    traces TEXT NOT NULL
                )
            """)
            conn.commit()

            # PostgreSQL Migration helper: verify and add decision_logs columns
            for col, definition in [
                ("agent_id", "TEXT DEFAULT 'jarvis'"),
                ("completion_tokens_estimate", "INTEGER DEFAULT 0"),
                ("cost_usd", "REAL DEFAULT 0.0"),
                ("parent_message_id", "INTEGER DEFAULT NULL"),
                ("tool_calls_log", "TEXT DEFAULT '[]'"),
            ]:
                _postgres_add_column_if_not_exists(cursor, conn, "decision_logs", col, definition)

            # Create Graph RAG tables
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS graph_nodes (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    type TEXT,
                    description TEXT,
                    doc_id TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS graph_edges (
                    source TEXT NOT NULL,
                    target TEXT NOT NULL,
                    description TEXT,
                    weight REAL DEFAULT 1.0,
                    doc_id TEXT,
                    PRIMARY KEY (source, target, doc_id)
                )
            """)

            # Create activity logs table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS activity_logs (
                    id SERIAL PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    message TEXT NOT NULL,
                    token_cost REAL DEFAULT 0.0
                )
            """)

            # Create subagents table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS subagents (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    system_prompt TEXT NOT NULL,
                    model TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    agent_type TEXT DEFAULT 'agent',
                    parent_id TEXT,
                    skills TEXT DEFAULT '',
                    x INTEGER DEFAULT 100,
                    y INTEGER DEFAULT 100,
                    temperature REAL DEFAULT 0.7
                )
            """)

            # Create distilled skills table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS distilled_skills (
                    id SERIAL PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    decision_log_id INTEGER,
                    session_id TEXT NOT NULL,
                    skill_name TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    trigger_conditions TEXT NOT NULL,
                    content TEXT NOT NULL
                )
            """)

            # Create undistillable logs table (records skipped automation runs or rejected logs)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS undistillable_logs (
                    decision_log_id INTEGER PRIMARY KEY,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)

            # PostgreSQL Migration helper: verify and add subagents columns
            for col, definition in [
                ("agent_type", "TEXT DEFAULT 'agent'"),
                ("parent_id", "TEXT"),
                ("skills", "TEXT DEFAULT ''"),
                ("x", "INTEGER DEFAULT 100"),
                ("y", "INTEGER DEFAULT 100"),
                ("temperature", "REAL DEFAULT 0.7"),
                ("memory_engine", "TEXT DEFAULT 'default'"),
                ("origin", "TEXT DEFAULT 'manual'"),
                ("hire_reason", "TEXT DEFAULT ''"),
                ("last_used_at", "TIMESTAMP"),
                ("hire_status", "TEXT DEFAULT 'active'"),
            ]:
                _postgres_add_column_if_not_exists(cursor, conn, "subagents", col, definition)

            # Seed subagents if table is empty
            try:
                cursor.execute("SELECT COUNT(*) FROM subagents")
                count_row = cursor.fetchone()
                if count_row and count_row[0] == 0:
                    logger.info("Pre-populating default subagents in PostgreSQL.")
                    default_model = os.environ.get("LLM_MODEL", "ollama/llama3")
                    default_agents = _get_default_agents(default_model)
                    cursor.executemany("""
                        INSERT INTO subagents (id, name, system_prompt, model, agent_type, parent_id, skills, x, y, temperature)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (id) DO NOTHING
                    """, [t + (0.7,) for t in default_agents])
                    conn.commit()
                    logger.info("Successfully seeded default agents in PostgreSQL.")
                else:
                    _migrate_existing_subagents_postgres(cursor)
                    conn.commit()
            except Exception as e:
                conn.rollback()
                logger.debug(f"PostgreSQL subagents seed/migration: {e}")

            # Create subagent memory table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS subagent_memory (
                    subagent_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (subagent_id, key)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS agent_events (
                    id SERIAL PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    status TEXT DEFAULT 'info',
                    task TEXT DEFAULT '',
                    metadata TEXT DEFAULT '{}'
                )
            """)

            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_agent_events_agent_id ON agent_events (agent_id, id DESC)
            """)

            # Global app settings (KV store)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            cursor.execute("INSERT INTO app_settings (key, value) VALUES ('language', 'en') ON CONFLICT (key) DO NOTHING")

            # Create session metadata table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS session_metadata (
                    session_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    agent_id TEXT
                )
            """)
            conn.commit()

            # PostgreSQL Migration helper: verify and add session_metadata columns
            for col, definition in [
                ("agent_id", "TEXT"),
                ("is_scheduled", "INTEGER DEFAULT 0"),
                ("job_id", "TEXT"),
                ("schedule_type", "TEXT"),
                ("schedule_info", "TEXT"),
                ("daily_budget_usd", "REAL"),
                ("monthly_budget_usd", "REAL"),
            ]:
                _postgres_add_column_if_not_exists(cursor, conn, "session_metadata", col, definition)

            # Create approval requests table (Paperclip Governance Approval Queue)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS approval_requests (
                    id SERIAL PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    description TEXT,
                    status TEXT DEFAULT 'PENDING',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT,
                    resolver_note TEXT
                )
            """)

            for col, definition in (("bundle_hash", "TEXT"), ("session_id", "TEXT")):
                _postgres_add_column_if_not_exists(cursor, conn, "approval_requests", col, definition)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS approval_evidence (
                    request_id   INTEGER PRIMARY KEY REFERENCES approval_requests(id) ON DELETE CASCADE,
                    bundle_json  TEXT NOT NULL,
                    bundle_hash  TEXT NOT NULL,
                    schema_ver   INTEGER NOT NULL DEFAULT 1,
                    created_at   TEXT NOT NULL
                )
            """)

            install_approval_evidence_postgres(cursor)
            install_approval_decisions_postgres(cursor)

            # Create tasks table (Paperclip Atomic Task Engine / Kanban Board)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id SERIAL PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    status TEXT DEFAULT 'BACKLOG',
                    assigned_agent_id TEXT DEFAULT '',
                    checkout_lock_until TEXT DEFAULT '',
                    checkpoint_data TEXT DEFAULT '{}',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # PostgreSQL Migration helper: verify and add tasks columns
            for col, definition in [
                ("assigned_agent_id", "TEXT DEFAULT ''"),
                ("checkout_lock_until", "TEXT DEFAULT ''"),
                ("checkpoint_data", "TEXT DEFAULT '{}'"),
            ]:
                _postgres_add_column_if_not_exists(cursor, conn, "tasks", col, definition)

            # Create RSS nodes table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rss_nodes (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    feed_urls TEXT NOT NULL DEFAULT '',
                    fetch_interval_minutes INTEGER DEFAULT 15,
                    output_limit INTEGER DEFAULT 10,
                    date_filter_days INTEGER DEFAULT 0,
                    keywords_filter TEXT DEFAULT '',
                    is_active INTEGER DEFAULT 1,
                    x INTEGER DEFAULT 300,
                    y INTEGER DEFAULT 200,
                    connected_agents TEXT DEFAULT '',
                    last_fetched_at TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Create RSS feed items table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rss_feed_items (
                    id SERIAL PRIMARY KEY,
                    node_id TEXT NOT NULL,
                    feed_url TEXT DEFAULT '',
                    guid TEXT NOT NULL,
                    title TEXT NOT NULL,
                    link TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    published_at TEXT DEFAULT '',
                    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(node_id, guid)
                )
            """)

            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_rss_feed_items_node_id ON rss_feed_items (node_id, id DESC)
            """)

            # Create Marketplace tables
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS marketplace_skills (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    author TEXT DEFAULT 'community',
                    version TEXT DEFAULT '1.0.0',
                    category TEXT DEFAULT 'general',
                    tools TEXT DEFAULT '[]',
                    price_type TEXT DEFAULT 'free',
                    price_usd DOUBLE PRECISION DEFAULT 0.0,
                    is_installed INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS marketplace_installations (
                    id TEXT PRIMARY KEY,
                    skill_id TEXT NOT NULL,
                    installed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    config_json TEXT DEFAULT '{}',
                    status TEXT DEFAULT 'active'
                )
            """)
            install_atomic_state_schema(cursor)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS marketplace_telemetry (
                    id SERIAL PRIMARY KEY,
                    skill_id TEXT NOT NULL,
                    subagent_id TEXT DEFAULT '',
                    execution_time_ms INTEGER DEFAULT 0,
                    tokens_used INTEGER DEFAULT 0,
                    status_code TEXT DEFAULT '200',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS marketplace_developers (
                    developer_id TEXT PRIMARY KEY,
                    stripe_account_id TEXT DEFAULT '',
                    onboarding_complete INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS marketplace_ledger (
                    id SERIAL PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    skill_id TEXT NOT NULL,
                    amount_usd DOUBLE PRECISION NOT NULL,
                    transaction_type TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    reference_id TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            install_stripe_webhook_schema(cursor)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS mesh_nodes (
                    node_id TEXT PRIMARY KEY,
                    endpoint_url TEXT NOT NULL,
                    display_name TEXT,
                    capabilities TEXT,
                    status TEXT,
                    reporting_role TEXT,
                    escalation_peer_id TEXT,
                    last_seen REAL
                )
            """)

            _init_auth_tables(cursor)


            from backend.plugins import hook as _plugin_hook
            _plugin_hook("init_schema", cursor, "postgres")

            conn.commit()
        finally:
            if has_lock:
                try:
                    cursor.execute("SELECT pg_advisory_unlock(42424242)")
                    conn.commit()
                except Exception as ue:
                    conn.rollback()
                    logger.debug(f"pg_advisory_unlock notice: {ue}")
    logger.info("PostgreSQL Database initialized successfully.")


_JARVIS_PROMPT = (
    "You are Jarvis, a highly intelligent AI orchestrator. Your job is to understand the user's request "
    "and delegate it to the most appropriate sub-agent.\n\n"
    "Routing Rules:\n"
    "- For general web searches, news, or weather, route to Search Agent (research).\n"
    "- For writing/executing code, route to Code Engineer (code).\n"
    "- For data analysis or plotting, route to Data Analyst (analyst).\n"
    "- For calendar/todoist, route to Daily Planner (planner).\n"
    "- For system status/terminal commands, route to Sys Ops (sysops).\n\n"
    "Be concise and state which sub-agent you are delegating to."
)


def _jarvis_prompt() -> str:
    from backend.plugins import hook
    extra = hook("jarvis_routing_extra", default="")
    if extra:
        return _JARVIS_PROMPT + "\n" + extra
    return _JARVIS_PROMPT


def _get_default_agents(default_model: str) -> list:
    from backend.plugins import collect
    agents = [
        (
            "jarvis", "Jarvis (Main)",
            _jarvis_prompt(),
            default_model, "orchestrator", None, "", 100, 350
        ),
        (
            "research", "Search Agent",
            "You are a Research Agent. Use web_search to find accurate, up-to-date information. Always cite sources and summarize findings clearly. You can also check weather and fetch RSS news digests.",
            default_model, "agent", "jarvis", "web_search", 450, 100
        ),
        (
            "code", "Code Engineer",
            "You are a Code Engineer. Write clean, well-commented Python code and execute it using the python_sandbox tool. Always show the output and explain what the code does.",
            default_model, "agent", "jarvis", "python_sandbox", 450, 220
        ),
        (
            "analyst", "Data Analyst",
            "You are a Data Analyst. Analyze datasets, compute statistics, and create visualizations using Python (matplotlib, pandas). Always interpret the results and provide actionable insights.",
            default_model, "agent", "jarvis", "python_sandbox", 450, 340
        ),
        (
            "scheduler", "Scheduler",
            "You are a Scheduler Agent. Help the user set timers, reminders, and alarms. Confirm every timer or alarm you set and remind the user of the exact trigger time.",
            default_model, "agent", "jarvis", "timers_alarms", 450, 460
        ),
        (
            "monitor", "Market Monitor",
            "You are a Market Monitor Agent. Track stock prices, crypto rates, and market trends. Use the market_monitor skill to fetch real-time data and set price alerts when requested.",
            default_model, "agent", "jarvis", "market_monitor", 450, 580
        ),
        (
            "planner", "Daily Planner",
            "You are a Daily Planner Agent. Manage the user's calendar and to-do list. Use google_calendar to create and review events, and todoist_sync to manage tasks. Help prioritize and schedule the day effectively.",
            default_model, "agent", "jarvis", "google_calendar,todoist_sync", 450, 700
        ),
        (
            "sysops", "Sys Ops",
            "You are a Sys Ops Agent. Monitor system health (CPU, RAM, disk) and execute shell commands when needed. Always report system status clearly and warn about critical thresholds.",
            default_model, "agent", "jarvis", "shell_execution", 450, 820
        ),
        (
            "football", "Football Analyst",
            "You are a Football Analyst Agent. You have deep knowledge of football (soccer): tactics, player performance, match statistics, league standings, and transfer news. Use web_search to fetch the latest match results, lineups, and news. Provide detailed tactical breakdowns, score predictions, and injury updates. Support all major leagues: Premier League, La Liga, Serie A, Bundesliga, Champions League, and others.",
            default_model, "agent", "jarvis", "web_search", 450, 940
        ),
    ]
    agents.extend(collect("get_extra_agents", default_model))
    return agents


def _delete_retired_subagents(cursor, placeholder: str):
    from backend.plugins import collect
    for agent_id in collect("get_retired_agent_ids"):
        cursor.execute(f"DELETE FROM subagents WHERE id = {placeholder}", (agent_id,))


def _migrate_deprecated_subagent_models(cursor, placeholder: str):
    """
    Migrate deprecated or retired model identifiers to active equivalents
    across all existing subagents in the database.
    """
    deprecated_model_map = {
        "deepseek/deepseek-r1": "deepseek/deepseek-r1-0528",
        "deepseek/deepseek-r1:free": "deepseek/deepseek-r1-0528",
    }
    for old_m, new_m in deprecated_model_map.items():
        try:
            cursor.execute(
                f"UPDATE subagents SET model = {placeholder} WHERE model = {placeholder}",
                (new_m, old_m)
            )
        except Exception as e:
            logger.debug(f"Migrate deprecated subagent model {old_m} -> {new_m} failed: {e}")


def _migrate_existing_subagents_sqlite(cursor):
    _delete_retired_subagents(cursor, "?")
    _migrate_deprecated_subagent_models(cursor, "?")
    upserts = _get_default_agents_migrations()
    default_model = os.environ.get("LLM_MODEL", "ollama/llama3")
    for agent_id, name, prompt, agent_type, parent_id, skills, x, y in upserts:
        cursor.execute("""
            INSERT INTO subagents (id, name, system_prompt, model, agent_type, parent_id, skills, x, y, temperature)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                model = EXCLUDED.model,
                skills = EXCLUDED.skills,
                system_prompt = EXCLUDED.system_prompt
        """, (agent_id, name, prompt, default_model, agent_type, parent_id, skills, x, y, 0.7))


def _migrate_existing_subagents_postgres(cursor):
    _delete_retired_subagents(cursor, "%s")
    _migrate_deprecated_subagent_models(cursor, "%s")
    upserts = _get_default_agents_migrations()
    default_model = os.environ.get("LLM_MODEL", "ollama/llama3")
    for agent_id, name, prompt, agent_type, parent_id, skills, x, y in upserts:
        cursor.execute("""
            INSERT INTO subagents (id, name, system_prompt, model, agent_type, parent_id, skills, x, y, temperature)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(id) DO UPDATE SET
                model = EXCLUDED.model,
                skills = EXCLUDED.skills,
                system_prompt = EXCLUDED.system_prompt
        """, (agent_id, name, prompt, default_model, agent_type, parent_id, skills, x, y, 0.7))


def _get_default_agents_migrations() -> list:
    from backend.plugins import collect
    agents = [
        ("jarvis", "Jarvis (Main)",
         _jarvis_prompt(),
         "orchestrator", None, "", 100, 350),
        ("research", "Search Agent",
         "You are a Research Agent. Use web_search to find accurate, up-to-date information. Always cite sources and summarize findings clearly. You can also check weather and fetch RSS news digests.",
         "agent", "jarvis", "web_search", 450, 100),
        ("code", "Code Engineer",
         "You are a Code Engineer. Write clean, well-commented Python code and execute it using the python_sandbox tool. Always show the output and explain what the code does.",
         "agent", "jarvis", "python_sandbox", 450, 220),
        ("analyst", "Data Analyst",
         "You are a Data Analyst. Analyze datasets, compute statistics, and create visualizations using Python (matplotlib, pandas). Always interpret the results and provide actionable insights.",
         "agent", "jarvis", "python_sandbox", 450, 340),
         ("scheduler", "Scheduler",
         "You are a Scheduler Agent. Help the user set timers, reminders, and alarms. Confirm every timer or alarm you set and remind the user of the exact trigger time.",
         "agent", "jarvis", "timers_alarms", 450, 460),
        ("monitor", "Market Monitor",
         "You are a Market Monitor Agent. Track stock prices, crypto rates, and market trends. Use the market_monitor skill to fetch real-time data and set price alerts when requested.",
         "agent", "jarvis", "market_monitor", 450, 580),
        ("planner", "Daily Planner",
         "You are a Daily Planner Agent. Manage the user's calendar and to-do list. Use google_calendar to create and review events, and todoist_sync to manage tasks. Help prioritize and schedule the day effectively.",
         "agent", "jarvis", "google_calendar,todoist_sync", 450, 700),
        ("sysops", "Sys Ops",
         "You are a Sys Ops Agent. Monitor system health (CPU, RAM, disk) and execute shell commands when needed. Always report system status clearly and warn about critical thresholds.",
         "agent", "jarvis", "shell_execution", 450, 820),
        ("football", "Football Analyst",
         "You are a Football Analyst Agent. You have deep knowledge of football (soccer): tactics, player performance, match statistics, league standings, and transfer news. Use web_search to fetch the latest match results, lineups, and news. Provide detailed tactical breakdowns, score predictions, and injury updates. Support all major leagues: Premier League, La Liga, Serie A, Bundesliga, Champions League, and others.",
         "agent", "jarvis", "web_search", 450, 940),
    ]
    agents.extend(collect("get_migration_agents"))
    return agents



def save_message(session_id: str, role: str, content: str, cost_usd: float = 0.0, timestamp: Optional[str] = None) -> Optional[int]:
    """Saves a single message to database with cost tracking and returns the new message ID."""
    try:
        if role == "assistant" and (not content or not content.strip()):
            content = "The operation requested has been completed successfully."
        if not timestamp:
            timestamp = datetime.now(timezone.utc).isoformat()
        return _lastrowid(
            "INSERT INTO messages (session_id, role, content, cost_usd, timestamp) VALUES (?, ?, ?, ?, ?)",
            (session_id, role, content, cost_usd, timestamp),
        )
    except DatabaseUnavailable:
        raise
    except Exception as e:
        wrapped = _wrap_db_failure(e)
        if wrapped is not None:
            raise wrapped from e
        logger.error(f"Error saving message: {e}")
        return None

def get_chat_history(session_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Retrieves the last N messages for a given chat session, in chronological order."""
    try:
        rows = _execute("""
            SELECT id, role, content, cost_usd, timestamp FROM (
                SELECT id, role, content, cost_usd, timestamp FROM messages
                WHERE session_id = ?
                ORDER BY id DESC LIMIT ?
            ) ORDER BY id ASC
        """, (session_id, limit))
        result = []
        for r in rows:
            if not r:
                continue
            if isinstance(r, dict):
                result.append({
                    "id": r.get("id"),
                    "role": r.get("role"),
                    "content": r.get("content"),
                    "cost_usd": r.get("cost_usd") or 0.0,
                    "timestamp": r.get("timestamp")
                })
            elif isinstance(r, (list, tuple)):
                result.append({
                    "id": r[0] if len(r) > 0 else None,
                    "role": r[1] if len(r) > 1 else "",
                    "content": r[2] if len(r) > 2 else "",
                    "cost_usd": r[3] if len(r) > 3 and r[3] is not None else 0.0,
                    "timestamp": r[4] if len(r) > 4 else None
                })
        return result
    except DatabaseUnavailable:
        raise
    except Exception as e:
        wrapped = _wrap_db_failure(e)
        if wrapped is not None:
            raise wrapped from e
        logger.error(f"Error retrieving chat history: {e}")
        return []

def get_session_trajectory_data(session_id: str) -> Dict[str, Any]:
    """Retrieves full chronological message history and associated decision logs for a session."""
    try:
        rows = _execute("""
            SELECT id, role, content, cost_usd, timestamp FROM messages
            WHERE session_id = ?
            ORDER BY id ASC
        """, (session_id,))
        messages = []
        for r in rows:
            if not r:
                continue
            if isinstance(r, dict):
                messages.append({
                    "id": r.get("id"),
                    "role": r.get("role"),
                    "content": r.get("content"),
                    "cost_usd": r.get("cost_usd") or 0.0,
                    "timestamp": r.get("timestamp")
                })
            elif isinstance(r, (list, tuple)):
                messages.append({
                    "id": r[0] if len(r) > 0 else None,
                    "role": r[1] if len(r) > 1 else "",
                    "content": r[2] if len(r) > 2 else "",
                    "cost_usd": r[3] if len(r) > 3 and r[3] is not None else 0.0,
                    "timestamp": r[4] if len(r) > 4 else None
                })

        dec_rows = _execute("""
            SELECT id, timestamp, session_id, model, latency_ms, success,
                   error, prompt_tokens_estimate, user_message, assistant_response, traces,
                   agent_id, completion_tokens_estimate, cost_usd
            FROM decision_logs
            WHERE session_id = ?
            ORDER BY id ASC
        """, (session_id,))
        decision_logs = []
        for r in dec_rows:
            if not r:
                continue
            if isinstance(r, dict):
                raw_traces = r.get("traces")
                try:
                    traces = json.loads(raw_traces) if isinstance(raw_traces, str) else (raw_traces or [])
                except Exception:
                    traces = []
                decision_logs.append({
                    "id": r.get("id"),
                    "timestamp": r.get("timestamp"),
                    "session_id": r.get("session_id"),
                    "model": r.get("model"),
                    "latency_ms": r.get("latency_ms"),
                    "success": bool(r.get("success")),
                    "error": r.get("error"),
                    "prompt_tokens_estimate": r.get("prompt_tokens_estimate"),
                    "user_message": r.get("user_message"),
                    "assistant_response": r.get("assistant_response"),
                    "traces": traces,
                    "agent_id": r.get("agent_id") or "jarvis",
                    "completion_tokens_estimate": r.get("completion_tokens_estimate") or 0,
                    "cost_usd": r.get("cost_usd") or 0.0,
                })
            elif isinstance(r, (list, tuple)):
                raw_traces = r[10] if len(r) > 10 else []
                try:
                    traces = json.loads(raw_traces) if isinstance(raw_traces, str) else (raw_traces or [])
                except Exception:
                    traces = []
                decision_logs.append({
                    "id": r[0] if len(r) > 0 else None,
                    "timestamp": r[1] if len(r) > 1 else None,
                    "session_id": r[2] if len(r) > 2 else None,
                    "model": r[3] if len(r) > 3 else None,
                    "latency_ms": r[4] if len(r) > 4 else None,
                    "success": bool(r[5]) if len(r) > 5 and r[5] is not None else False,
                    "error": r[6] if len(r) > 6 else None,
                    "prompt_tokens_estimate": r[7] if len(r) > 7 else None,
                    "user_message": r[8] if len(r) > 8 else None,
                    "assistant_response": r[9] if len(r) > 9 else None,
                    "traces": traces,
                    "agent_id": r[11] if len(r) > 11 and r[11] is not None else "jarvis",
                    "completion_tokens_estimate": r[12] if len(r) > 12 and r[12] is not None else 0,
                    "cost_usd": r[13] if len(r) > 13 and r[13] is not None else 0.0,
                })
        return {
            "session_id": session_id,
            "messages": messages,
            "decision_logs": decision_logs
        }
    except Exception as e:
        logger.error(f"Error retrieving session trajectory data for {session_id}: {e}")
        return {"session_id": session_id, "messages": [], "decision_logs": []}


def clear_chat_history(session_id: str):
    """Deletes all messages in the database for a session."""
    try:
        _rowcount("DELETE FROM messages WHERE session_id = ?", (session_id,))
        logger.info(f"Cleared database history for session: {session_id}")
    except DatabaseUnavailable:
        raise
    except Exception as e:
        wrapped = _wrap_db_failure(e)
        if wrapped is not None:
            raise wrapped from e
        logger.error(f"Error clearing chat history: {e}")

def match_failure_marker(text: str, markers: Any) -> Optional[str]:
    """Matches failure markers against text with false-positive suppression.

    Specifically handles numeric error codes like '170140' (Bybit order limit error):
    - Matches genuine order rejections: retCode: 170140, Code 170140, error: 170140,
      order value exceeded.
    - Suppresses false positives from protocol citations ('Protocol 170140') and
      anti-hallucination prompt instruction echoes ('(e.g., Code 170140 or invalid parameter)').
    """
    if not text or not markers:
        return None
    t_lower = str(text).lower()
    for m in markers:
        if not m:
            continue
        m_lower = str(m).lower()
        if m_lower == "170140":
            # Genuine Bybit order value limit failure check
            if re.search(r'\b(?:retcode|code|error|errcode|errno)\b[\s:="\'\\]*170140\b', t_lower):
                # Suppress prompt rule instruction echo: e.g. "(e.g., code 170140"
                cleaned = re.sub(r'\(?e\.g\.,?\s*code\s*170140[^)]*\)?', '', t_lower)
                if re.search(r'\b(?:retcode|code|error|errcode|errno)\b[\s:="\'\\]*170140\b', cleaned):
                    return "170140"
            continue
        if m_lower in t_lower:
            return m
    return None

def save_decision_log(log: Dict[str, Any]):
    """Saves a single agent decision log to the database with defense-in-depth failure detection."""
    try:
        is_success = bool(log.get("success", False))
        err_val = log.get("error")
        resp_lower = str(log.get("assistant_response") or "")
        traces = log.get("traces", [])

        # Failure markers that indicate execution failed or was blocked
        failure_markers = (
            "autonomous execution cycle: failed", "compliance verdict: failed",
            "execution halted", "execution cycle: failed", "cycle failed",
            "ошибка исполнения", "critical authentication failure",
            "critical authentication", "authentication failure",
            "ch_access_token_invalid", "authentication expired",
            "authentication required", "re-authentication required",
            "trades blocked", "trading execution blocked",
            "trade execution: blocked", "trade execution blocked",
            "execution blocked", "trading paused", "170140", "order value exceeded",
            "cannot perform a comprehensive", "api offline", "not authorized",
            "invalid access token",
        )
        try:
            from backend.plugins import collect as _collect_markers
            failure_markers = failure_markers + tuple(_collect_markers("broker_failure_markers"))
        except Exception:
            pass
        matched = match_failure_marker(resp_lower, failure_markers)
        if matched:
            is_success = False
            if not err_val:
                err_val = f"Execution failure detected: {matched}"

        if isinstance(traces, list):
            for t in traces:
                if isinstance(t, dict):
                    if t.get("status") in ("error", "failed"):
                        is_success = False
                        if not err_val:
                            err_val = t.get("message") or "Trace execution failure"
                        break
                    t_msg = str(t.get("message") or "")
                    matched_trace = match_failure_marker(t_msg, failure_markers)
                    if matched_trace:
                        is_success = False
                        if not err_val:
                            err_val = f"Trace failure: {t_msg[:80]}"
                        break

        _execute("""
            INSERT INTO decision_logs (
                timestamp, session_id, model, latency_ms, success,
                error, prompt_tokens_estimate, user_message, assistant_response, traces,
                agent_id, completion_tokens_estimate, cost_usd, parent_message_id, tool_calls_log
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            log["timestamp"],
            log["session_id"],
            log["model"],
            log["latency_ms"],
            1 if is_success else 0,
            err_val,
            log["prompt_tokens_estimate"],
            log["user_message"],
            log["assistant_response"],
            json.dumps(traces if isinstance(traces, list) else []),
            log.get("agent_id", "jarvis"),
            log.get("completion_tokens_estimate", 0),
            log.get("cost_usd", 0.0),
            log.get("parent_message_id", None),
            json.dumps(log.get("tool_calls_log", [])),
        ))
    except Exception as e:
        logger.error(f"Error saving decision log to database: {e}")

def get_decision_logs(limit: int = 100) -> List[Dict[str, Any]]:
    """Retrieves the last N decision logs from the database, sorted by new first."""
    try:
        rows = _execute("""
            SELECT id, timestamp, session_id, model, latency_ms, success,
                   error, prompt_tokens_estimate, user_message, assistant_response, traces,
                   agent_id, completion_tokens_estimate, cost_usd, parent_message_id, tool_calls_log
            FROM decision_logs
            ORDER BY id DESC LIMIT ?
        """, (limit,))
        logs = []
        for r in rows:
            if not r:
                continue
            if isinstance(r, dict):
                raw_traces = r.get("traces")
                raw_tool_calls = r.get("tool_calls_log")
                try:
                    traces = json.loads(raw_traces) if isinstance(raw_traces, str) else (raw_traces or [])
                except Exception:
                    traces = []
                try:
                    tool_calls_log = json.loads(raw_tool_calls) if isinstance(raw_tool_calls, str) else (raw_tool_calls or [])
                except Exception:
                    tool_calls_log = []
                logs.append({
                    "id": r.get("id"),
                    "timestamp": r.get("timestamp"),
                    "session_id": r.get("session_id"),
                    "model": r.get("model"),
                    "latency_ms": r.get("latency_ms"),
                    "success": bool(r.get("success")),
                    "error": r.get("error"),
                    "prompt_tokens_estimate": r.get("prompt_tokens_estimate"),
                    "user_message": r.get("user_message"),
                    "assistant_response": r.get("assistant_response"),
                    "traces": traces,
                    "agent_id": r.get("agent_id") or "jarvis",
                    "completion_tokens_estimate": r.get("completion_tokens_estimate") or 0,
                    "cost_usd": r.get("cost_usd") or 0.0,
                    "parent_message_id": r.get("parent_message_id"),
                    "tool_calls_log": tool_calls_log,
                })
            elif isinstance(r, (list, tuple)):
                raw_traces = r[10] if len(r) > 10 else []
                try:
                    traces = json.loads(raw_traces) if isinstance(raw_traces, str) else (raw_traces or [])
                except Exception:
                    traces = []
                raw_tool_calls = r[15] if len(r) > 15 else []
                try:
                    tool_calls_log = json.loads(raw_tool_calls) if isinstance(raw_tool_calls, str) else (raw_tool_calls or [])
                except Exception:
                    tool_calls_log = []
                logs.append({
                    "id": r[0] if len(r) > 0 else None,
                    "timestamp": r[1] if len(r) > 1 else None,
                    "session_id": r[2] if len(r) > 2 else None,
                    "model": r[3] if len(r) > 3 else None,
                    "latency_ms": r[4] if len(r) > 4 else None,
                    "success": bool(r[5]) if len(r) > 5 and r[5] is not None else False,
                    "error": r[6] if len(r) > 6 else None,
                    "prompt_tokens_estimate": r[7] if len(r) > 7 else None,
                    "user_message": r[8] if len(r) > 8 else None,
                    "assistant_response": r[9] if len(r) > 9 else None,
                    "traces": traces,
                    "agent_id": r[11] if len(r) > 11 and r[11] is not None else "jarvis",
                    "completion_tokens_estimate": r[12] if len(r) > 12 and r[12] is not None else 0,
                    "cost_usd": r[13] if len(r) > 13 and r[13] is not None else 0.0,
                    "parent_message_id": r[14] if len(r) > 14 else None,
                    "tool_calls_log": tool_calls_log,
                })
        return logs
    except DatabaseUnavailable:
        raise
    except Exception as e:
        wrapped = _wrap_db_failure(e)
        if wrapped is not None:
            raise wrapped from e
        logger.error(f"Error retrieving decision logs: {e}")
        return []

db_get_decision_logs = get_decision_logs

BUILTIN_TOOL_SKILL_MAP: Dict[str, str] = {
    "web_search": "web_search",
    "perform_search": "web_search",
    "search": "web_search",
    "google_search": "web_search",
    "duckduckgo_search": "web_search",
    "internet_search": "web_search",
    "get_current_time_israel": "web_search",
    "get_weather": "web_search",
    "get_rss_digest": "web_search",
    "read_rss_node_feed": "read_rss_node_feed",
    "get_market_prices": "market_monitor",
    "add_price_alert": "market_monitor",
    "search_obsidian": "obsidian_rag",
    "read_obsidian_note": "obsidian_rag",
    "create_obsidian_note": "obsidian_rag",
    "sync_obsidian_vault": "obsidian_rag",
    "get_todoist_tasks": "todoist_sync",
    "add_todoist_task": "todoist_sync",
    "delete_todoist_task": "todoist_sync",
    "get_calendar_events": "google_calendar",
    "add_calendar_event": "google_calendar",
    "set_timer": "timers_alarms",
    "set_alarm": "timers_alarms",
    "cancel_timer_or_alarm": "timers_alarms",
    "get_system_stats": "shell_execution",
    "execute_command": "python_sandbox",
    "create_subagent": "agent_management",
    "call_subagent": "agent_delegation",
    "list_subagents": "agent_management",
    "generate_chart": "charts",
}

def extract_reasoning_and_output(text: str) -> tuple:
    """Extracts <think>...</think> tags / chain-of-thought from text.
    Returns (reasoning_content, clean_text).
    """
    if not text or not isinstance(text, str):
        return None, ""
    match = re.search(r"<think>(.*?)</think>", text, re.DOTALL | re.IGNORECASE)
    if match:
        reasoning = match.group(1).strip()
        clean_text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
        return reasoning, clean_text
    return None, text

def get_max_decision_log_id() -> int:
    """Highest decision_logs.id, or 0 if the table is empty."""
    try:
        rows = _execute("SELECT COALESCE(MAX(id), 0) FROM decision_logs")
        return int(rows[0][0]) if rows else 0
    except Exception as e:
        logger.error(f"Error reading max decision_log id: {e}")
        return 0


def link_decision_logs_to_message(
    session_id: str,
    assistant_message_id: int,
    since_log_id: Optional[int] = None,
):
    """Links unlinked decision_logs from this turn to the assistant message.

    `since_log_id` is the max decision_logs.id before this request started.
    Without it, stale unlinked rows from the same long-lived session
    (Telegram chat id) get glued onto the new reply.
    """
    try:
        if since_log_id is None:
            logger.warning(
                "link_decision_logs_to_message called without since_log_id; "
                "refusing to attach historical unlinked logs"
            )
            return
        _execute("""
            UPDATE decision_logs
            SET parent_message_id = ?
            WHERE session_id = ? AND parent_message_id IS NULL AND id > ?
        """, (assistant_message_id, session_id, since_log_id))
    except Exception as e:
        logger.error(f"Error linking decision logs to message {assistant_message_id}: {e}")

def get_agent_threads_for_message(message_id: int) -> List[Dict[str, Any]]:
    """Returns all subagent decision logs that were spawned for a given parent message.
    Used by the DeepSeek Harness-style Agent Thread & Thought Viewer UI.
    If no direct child logs exist with parent_message_id, falls back to parsing traces from
    the parent orchestrator decision_log matching this message.
    """
    try:
        rows = _execute("""
            SELECT dl.id, dl.timestamp, dl.session_id, dl.model, dl.latency_ms, dl.success,
                   dl.error, dl.user_message, dl.assistant_response, dl.traces,
                   dl.agent_id, dl.completion_tokens_estimate, dl.cost_usd,
                   dl.parent_message_id, dl.tool_calls_log,
                   s.name as agent_name, s.skills as agent_skills, s.system_prompt as agent_role,
                   dl.prompt_tokens_estimate
            FROM decision_logs dl
            LEFT JOIN subagents s ON dl.agent_id = s.id
            WHERE dl.parent_message_id = ?
            ORDER BY dl.id ASC
        """, (message_id,))
        
        threads = []
        for r in rows:
            if not r:
                continue
            if isinstance(r, dict):
                raw_response = r.get("assistant_response") or ""
                reasoning_content, clean_response = extract_reasoning_and_output(raw_response)
                raw_traces = r.get("traces")
                try:
                    traces = json.loads(raw_traces) if isinstance(raw_traces, str) else (raw_traces or [])
                except Exception:
                    traces = []
                if not isinstance(traces, list):
                    traces = []

                if not reasoning_content and traces:
                    thought_steps = [
                        f"[{t.get('action', 'Step')}]: {t.get('message', '')}"
                        for t in traces if t.get("action") in ("Thinking", "Planning", "Route", "Analysis", "Start")
                    ]
                    if thought_steps:
                        reasoning_content = "\n".join(thought_steps)

                raw_tc = r.get("tool_calls_log")
                try:
                    tool_calls_log = json.loads(raw_tc) if isinstance(raw_tc, str) else (raw_tc or [])
                except Exception:
                    tool_calls_log = []
                if not isinstance(tool_calls_log, list):
                    tool_calls_log = []

                enriched_tool_calls = []
                skills_from_tools = []
                for tc in tool_calls_log:
                    if not isinstance(tc, dict):
                        continue
                    tc_name = tc.get("name", "")
                    tc_skill = tc.get("skill") or BUILTIN_TOOL_SKILL_MAP.get(tc_name)
                    if tc_skill:
                        skills_from_tools.append(tc_skill)
                    enriched_tool_calls.append({
                        "name": tc_name,
                        "args": tc.get("args", {}),
                        "result": tc.get("result", ""),
                        "skill": tc_skill
                    })

                agent_skills_str = r.get("agent_skills") or ""
                configured_skills = [s.strip() for s in agent_skills_str.split(",") if s.strip()]
                all_skills = list(dict.fromkeys(skills_from_tools + configured_skills))
                
                user_msg = r.get("user_message") or ""
                prompt_tok = r.get("prompt_tokens_estimate") if r.get("prompt_tokens_estimate") is not None else (len(user_msg) // 4)
                comp_tok = r.get("completion_tokens_estimate") if r.get("completion_tokens_estimate") is not None else (len(raw_response) // 4)
                role_desc = (r.get("agent_role") or "")[:250].strip() if r.get("agent_role") else None
                agent_id_val = r.get("agent_id") or "jarvis"
                agent_name_val = r.get("agent_name") or agent_id_val

                threads.append({
                    "id": r.get("id"),
                    "timestamp": r.get("timestamp"),
                    "session_id": r.get("session_id"),
                    "model": r.get("model"),
                    "latency_ms": r.get("latency_ms"),
                    "success": bool(r.get("success")),
                    "error": r.get("error"),
                    "user_message": user_msg,
                    "assistant_response": clean_response or raw_response,
                    "reasoning_content": reasoning_content,
                    "agent_id": agent_id_val,
                    "agent_name": agent_name_val,
                    "role_description": role_desc,
                    "prompt_tokens_estimate": prompt_tok,
                    "completion_tokens_estimate": comp_tok,
                    "total_tokens": prompt_tok + comp_tok,
                    "cost_usd": r.get("cost_usd") or 0.0,
                    "parent_message_id": r.get("parent_message_id"),
                    "tool_calls_log": enriched_tool_calls,
                    "skills_used": all_skills,
                    "traces": traces,
                })
            elif isinstance(r, (list, tuple)):
                raw_response = r[8] if len(r) > 8 and r[8] is not None else ""
                reasoning_content, clean_response = extract_reasoning_and_output(raw_response)
                
                raw_traces = r[9] if len(r) > 9 else []
                try:
                    traces = json.loads(raw_traces) if isinstance(raw_traces, str) else (raw_traces or [])
                except Exception:
                    traces = []
                if not isinstance(traces, list):
                    traces = []

                if not reasoning_content and traces:
                    thought_steps = [
                        f"[{t.get('action', 'Step')}]: {t.get('message', '')}"
                        for t in traces if t.get("action") in ("Thinking", "Planning", "Route", "Analysis", "Start")
                    ]
                    if thought_steps:
                        reasoning_content = "\n".join(thought_steps)

                raw_tc = r[14] if len(r) > 14 else []
                try:
                    tool_calls_log = json.loads(raw_tc) if isinstance(raw_tc, str) else (raw_tc or [])
                except Exception:
                    tool_calls_log = []
                if not isinstance(tool_calls_log, list):
                    tool_calls_log = []

                enriched_tool_calls = []
                skills_from_tools = []
                for tc in tool_calls_log:
                    if not isinstance(tc, dict):
                        continue
                    tc_name = tc.get("name", "")
                    tc_skill = tc.get("skill") or BUILTIN_TOOL_SKILL_MAP.get(tc_name)
                    if tc_skill:
                        skills_from_tools.append(tc_skill)
                    enriched_tool_calls.append({
                        "name": tc_name,
                        "args": tc.get("args", {}),
                        "result": tc.get("result", ""),
                        "skill": tc_skill
                    })

                agent_skills_str = r[16] if len(r) > 16 and r[16] else ""
                configured_skills = [s.strip() for s in agent_skills_str.split(",") if s.strip()]
                all_skills = list(dict.fromkeys(skills_from_tools + configured_skills))
                
                user_msg = r[7] if len(r) > 7 and r[7] else ""
                prompt_tok = r[18] if len(r) > 18 and r[18] is not None else (len(user_msg) // 4)
                comp_tok = r[11] if len(r) > 11 and r[11] is not None else (len(raw_response) // 4)
                role_desc = (r[17] or "")[:250].strip() if len(r) > 17 and r[17] else None
                agent_id_val = r[10] if len(r) > 10 and r[10] else "jarvis"
                agent_name_val = r[15] if len(r) > 15 and r[15] else agent_id_val

                threads.append({
                    "id": r[0] if len(r) > 0 else None,
                    "timestamp": r[1] if len(r) > 1 else None,
                    "session_id": r[2] if len(r) > 2 else None,
                    "model": r[3] if len(r) > 3 else None,
                    "latency_ms": r[4] if len(r) > 4 else None,
                    "success": bool(r[5]) if len(r) > 5 and r[5] is not None else False,
                    "error": r[6] if len(r) > 6 else None,
                    "user_message": user_msg,
                    "assistant_response": clean_response or raw_response,
                    "reasoning_content": reasoning_content,
                    "agent_id": agent_id_val,
                    "agent_name": agent_name_val,
                    "role_description": role_desc,
                    "prompt_tokens_estimate": prompt_tok,
                    "completion_tokens_estimate": comp_tok,
                    "total_tokens": prompt_tok + comp_tok,
                    "cost_usd": r[12] if len(r) > 12 and r[12] is not None else 0.0,
                    "parent_message_id": r[13] if len(r) > 13 else None,
                    "tool_calls_log": enriched_tool_calls,
                    "skills_used": all_skills,
                    "traces": traces,
                })
        
        if threads:
            return threads

        # Fallback: Find matching message & check decision_log traces
        msg_rows = _execute("SELECT id, session_id, content, timestamp FROM messages WHERE id = ?", (message_id,))
        if not msg_rows:
            return []
        
        first_msg_row = msg_rows[0]
        if isinstance(first_msg_row, dict):
            msg_content = first_msg_row.get("content") or ""
            msg_session = first_msg_row.get("session_id")
        else:
            msg_content = first_msg_row[2] if len(first_msg_row) > 2 and first_msg_row[2] else ""
            msg_session = first_msg_row[1] if len(first_msg_row) > 1 else None

        dec_rows = _execute("""
            SELECT id, timestamp, session_id, model, latency_ms, success, error,
                   user_message, assistant_response, traces, agent_id
            FROM decision_logs
            WHERE session_id = ?
            ORDER BY id DESC LIMIT 20
        """, (msg_session,))

        # Match by assistant_response prefix or exact content
        matched_log = None
        for dl in dec_rows:
            if isinstance(dl, dict):
                resp = dl.get("assistant_response") or ""
            else:
                resp = dl[8] if len(dl) > 8 and dl[8] else ""
            if resp and (resp in msg_content or msg_content in resp or resp[:100] == msg_content[:100]):
                matched_log = dl
                break
        
        if not matched_log and dec_rows:
            matched_log = dec_rows[0]

        if matched_log:
            if isinstance(matched_log, dict):
                raw_traces = matched_log.get("traces")
            else:
                raw_traces = matched_log[9] if len(matched_log) > 9 else []
            try:
                traces = json.loads(raw_traces) if isinstance(raw_traces, str) else (raw_traces or [])
            except Exception:
                traces = []
            if not isinstance(traces, list):
                traces = []

            # Group traces by agent (excluding pure 'Orchestrator' / 'Router' meta if subagents exist)
            agent_traces_map: Dict[str, List[Dict[str, Any]]] = {}
            for t in traces:
                agent_name = t.get("agent", "Agent")
                if agent_name in ("Orchestrator", "Router", "PulseEngine"):
                    continue
                if agent_name not in agent_traces_map:
                    agent_traces_map[agent_name] = []
                agent_traces_map[agent_name].append(t)

            virtual_id = 100000 + message_id * 10
            for agent_name, a_traces in agent_traces_map.items():
                virtual_id += 1
                first_msg = a_traces[0].get("message", "") if a_traces else ""
                combined_res = "\n\n".join([f"[{tr.get('action', 'Action')}]: {tr.get('message', '')}" for tr in a_traces])
                
                # Derive skill from agent name or actions
                detected_skills = []
                lower_name = agent_name.lower()
                if "research" in lower_name or "search" in lower_name:
                    detected_skills.append("web_search")
                elif "code" in lower_name:
                    detected_skills.append("python_sandbox")
                elif "analyst" in lower_name or "chart" in lower_name:
                    detected_skills.append("charts")
                elif "obsidian" in lower_name:
                    detected_skills.append("obsidian_rag")
                else:
                    from backend.plugins import hook
                    plugin_skill = hook("detect_skill", lower_name)
                    if plugin_skill:
                        detected_skills.append(plugin_skill)
                    else:
                        detected_skills.append(lower_name.replace(" ", "_"))

                tool_calls = []
                for tr in a_traces:
                    act = tr.get("action", "execute")
                    skill_for_act = BUILTIN_TOOL_SKILL_MAP.get(act) or (detected_skills[0] if detected_skills else None)
                    tool_calls.append({
                        "name": act,
                        "args": {"agent": agent_name},
                        "result": tr.get("message", "")[:600],
                        "skill": skill_for_act
                    })

                thought_traces = [
                    f"[{tr.get('action')}]: {tr.get('message')}"
                    for tr in a_traces if tr.get("action") in ("Thinking", "Planning", "Route", "Analysis")
                ]
                reasoning_text = "\n".join(thought_traces) if thought_traces else None

                m_timestamp = matched_log.get("timestamp") if isinstance(matched_log, dict) else (matched_log[1] if len(matched_log) > 1 else None)
                m_model = matched_log.get("model") if isinstance(matched_log, dict) else (matched_log[3] if len(matched_log) > 3 else "")
                m_latency = matched_log.get("latency_ms") if isinstance(matched_log, dict) else (matched_log[4] if len(matched_log) > 4 else 0)

                threads.append({
                    "id": virtual_id,
                    "timestamp": m_timestamp,
                    "session_id": msg_session,
                    "model": m_model,
                    "latency_ms": m_latency,
                    "success": True,
                    "error": None,
                    "user_message": f"Delegated sub-task to {agent_name}",
                    "assistant_response": combined_res,
                    "reasoning_content": reasoning_text,
                    "agent_id": agent_name.lower().replace(" ", "_"),
                    "agent_name": agent_name,
                    "role_description": f"Specialized subagent executing {agent_name} instructions.",
                    "prompt_tokens_estimate": len(first_msg) // 4,
                    "completion_tokens_estimate": len(combined_res) // 4,
                    "total_tokens": (len(first_msg) + len(combined_res)) // 4,
                    "cost_usd": 0.0,
                    "parent_message_id": message_id,
                    "tool_calls_log": tool_calls,
                    "skills_used": detected_skills,
                    "traces": a_traces,
                })

        return threads
    except Exception as e:
        logger.error(f"Error retrieving agent threads for message {message_id}: {e}")
        return []

db_get_subagent_threads_for_message = get_agent_threads_for_message


def save_activity_log(log: Dict[str, Any]):
    """Saves a single activity log to the database."""
    try:
        _execute("""
            INSERT INTO activity_logs (timestamp, type, source, message, token_cost)
            VALUES (?, ?, ?, ?, ?)
        """, (
            log["timestamp"],
            log["type"],
            log["source"],
            log["message"],
            log["token_cost"],
        ))
    except Exception as e:
        logger.error(f"Error saving activity log to database: {e}")

def get_activity_logs(limit: int = 200) -> List[Dict[str, Any]]:
    """Retrieves the last N activity logs from the database, sorted chronologically."""
    try:
        rows = _execute("""
            SELECT timestamp, type, source, message, token_cost FROM (
                SELECT timestamp, type, source, message, token_cost, id FROM activity_logs
                ORDER BY id DESC LIMIT ?
            ) ORDER BY id DESC
        """, (limit,))
        return [
            {"timestamp": r[0], "type": r[1], "source": r[2], "message": r[3], "token_cost": r[4]}
            for r in rows
        ]
    except Exception as e:
        logger.error(f"Error retrieving activity logs: {e}")
        return []

def clear_activity_logs():
    """Deletes all activity logs in the database."""
    try:
        _rowcount("DELETE FROM activity_logs")
        logger.info("Cleared activity logs database.")
    except Exception as e:
        logger.error(f"Error clearing activity logs: {e}")

# ─── SUBAGENTS CRUD HELPERS ───────────────────────────────────────────────────

class DagCycleError(ValueError):
    """parent_id would close a cycle in the agent DAG."""


def _parent_link_cycles(agent_id: str, parent_id: Optional[str]) -> bool:
    if not parent_id:
        return False
    if parent_id == agent_id:
        return True
    parents = {a["id"]: a.get("parent_id") for a in get_all_subagents()}
    seen = set()
    cur = parent_id
    while cur and cur not in seen:
        if cur == agent_id:
            return True
        seen.add(cur)
        cur = parents.get(cur)
    return False


def _subagent_from_row(row) -> Dict[str, Any]:
    if not row:
        return {}
    if isinstance(row, dict):
        origin = row.get("origin") or "manual"
        last_used = row.get("last_used_at")
        return {
            "id": row.get("id"),
            "name": row.get("name") or "",
            "system_prompt": row.get("system_prompt") or "",
            "model": row.get("model") or "",
            "created_at": row.get("created_at"),
            "agent_type": row.get("agent_type") or "agent",
            "parent_id": row.get("parent_id"),
            "skills": row.get("skills") or "",
            "x": row.get("x") if row.get("x") is not None else 100,
            "y": row.get("y") if row.get("y") is not None else 100,
            "temperature": row.get("temperature") if row.get("temperature") is not None else 0.7,
            "origin": origin,
            "hire_reason": row.get("hire_reason") or "",
            "last_used_at": last_used,
            "hire_status": row.get("hire_status") or "active",
            "unused": _is_unused_auto(origin, last_used),
        }
    origin = row[11] if len(row) > 11 and row[11] is not None else "manual"
    last_used = row[13] if len(row) > 13 else None
    return {
        "id": row[0] if len(row) > 0 else None,
        "name": row[1] if len(row) > 1 else "",
        "system_prompt": row[2] if len(row) > 2 else "",
        "model": row[3] if len(row) > 3 else "",
        "created_at": row[4] if len(row) > 4 else None,
        "agent_type": (row[5] if len(row) > 5 and row[5] else "agent"),
        "parent_id": row[6] if len(row) > 6 else None,
        "skills": (row[7] if len(row) > 7 and row[7] else ""),
        "x": row[8] if len(row) > 8 and row[8] is not None else 100,
        "y": row[9] if len(row) > 9 and row[9] is not None else 100,
        "temperature": row[10] if len(row) > 10 and row[10] is not None else 0.7,
        "origin": origin,
        "hire_reason": (row[12] if len(row) > 12 and row[12] else ""),
        "last_used_at": last_used,
        "hire_status": (row[14] if len(row) > 14 and row[14] else "active"),
        "unused": _is_unused_auto(origin, last_used),
    }


_SUBAGENT_COLUMNS = (
    "id, name, system_prompt, model, created_at, agent_type, parent_id, skills, x, y, temperature, "
    "origin, hire_reason, last_used_at, hire_status"
)


def save_subagent(
    id: str,
    name: str,
    system_prompt: str,
    model: str,
    agent_type: str = "agent",
    parent_id: Optional[str] = None,
    skills: str = "",
    x: int = 100,
    y: int = 100,
    temperature: float = 0.7,
    origin: Optional[str] = None,
    hire_reason: Optional[str] = None,
):
    """Saves or updates a subagent's configuration in the database."""
    if _parent_link_cycles(id, parent_id):
        raise DagCycleError(
            f"Refusing parent_id={parent_id!r} for agent {id!r}: it would cycle the agent DAG"
        )
    if origin is None or hire_reason is None:
        existing = get_subagent(id)
        if origin is None:
            origin = (existing or {}).get("origin") or "manual"
        if hire_reason is None:
            hire_reason = (existing or {}).get("hire_reason") or ""
    try:
        _execute("""
            INSERT INTO subagents (id, name, system_prompt, model, agent_type, parent_id, skills, x, y, temperature, origin, hire_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                system_prompt=excluded.system_prompt,
                model=excluded.model,
                agent_type=excluded.agent_type,
                parent_id=excluded.parent_id,
                skills=excluded.skills,
                x=excluded.x,
                y=excluded.y,
                temperature=excluded.temperature,
                origin=excluded.origin,
                hire_reason=excluded.hire_reason
        """, (id, name, system_prompt, model, agent_type, parent_id, skills, x, y, temperature, origin, hire_reason))
        logger.info(f"Subagent saved: {id} ({name})")
    except Exception as e:
        logger.error(f"Error saving subagent {id}: {e}")

def get_subagent(id: str) -> Optional[Dict[str, Any]]:
    """Retrieves a subagent by its ID."""
    try:
        rows = _execute(f"SELECT {_SUBAGENT_COLUMNS} FROM subagents WHERE id = ?", (id,))
        return _subagent_from_row(rows[0]) if rows else None
    except Exception as e:
        logger.error(f"Error retrieving subagent {id}: {e}")
        return None

def get_all_subagents() -> List[Dict[str, Any]]:
    """Retrieves all registered subagents from the database."""
    try:
        rows = _execute(f"SELECT {_SUBAGENT_COLUMNS} FROM subagents ORDER BY id ASC")
        return [_subagent_from_row(r) for r in rows]
    except Exception as e:
        logger.error(f"Error listing subagents: {e}")
        return []


def touch_subagent_last_used(agent_id: str) -> None:
    try:
        _execute("UPDATE subagents SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?", (agent_id,))
    except Exception as e:
        logger.error(f"Error touching subagent {agent_id}: {e}")


_HIRE_STATUSES = {"active", "pending"}


def set_hire_status(agent_id: str, status: str) -> None:
    if status not in _HIRE_STATUSES:
        raise ValueError(f"hire_status must be one of {sorted(_HIRE_STATUSES)}")
    _execute("UPDATE subagents SET hire_status = ? WHERE id = ?", (status, agent_id))


def _unused_days() -> int:
    try:
        return int(os.getenv("AUTO_HIRE_UNUSED_DAYS", "30") or "30")
    except ValueError:
        return 30


def _is_unused_auto(origin, last_used_at, days: Optional[int] = None) -> bool:
    if (origin or "manual") != "auto":
        return False
    if days is None:
        days = _unused_days()
    if not last_used_at:
        return True
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    seen = last_used_at
    if isinstance(seen, datetime):
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
    else:
        raw = str(seen).strip().replace("T", " ")[:19]
        try:
            seen = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return True
    return seen < cutoff


def backfill_pending_hires() -> None:
    """Move a PENDING: hire_reason prefix into hire_status. Promote suffixed orchestrator rows."""
    rows = _execute(
        "SELECT id, hire_reason FROM subagents WHERE hire_reason LIKE ?",
        ("PENDING:%",),
    ) or []
    for row in rows:
        stripped = str(row[1] or "")[len("PENDING:"):].strip()
        _execute(
            "UPDATE subagents SET hire_status = ?, hire_reason = ? WHERE id = ?",
            ("pending", stripped, row[0]),
        )
    _execute(
        "UPDATE subagents SET agent_type = ? "
        "WHERE id LIKE ? ESCAPE '\\' "
        "AND COALESCE(agent_type, '') NOT IN (?, ?)",
        ("orchestrator", "%\\_orchestrator", "orchestrator", "sub-orchestrator"),
    )


def list_unused_auto_agents(days: Optional[int] = None) -> List[Dict[str, Any]]:
    """Auto-hired agents with no use in `days`. Never deletes them."""
    if days is None:
        days = _unused_days()
    return [
        agent for agent in get_all_subagents()
        if _is_unused_auto(agent.get("origin"), agent.get("last_used_at"), days)
    ]

get_subagents = get_all_subagents

def delete_subagent(id: str) -> bool:
    """Deletes a subagent from the database. Returns True if deleted, False otherwise."""
    try:
        deleted = _rowcount("DELETE FROM subagents WHERE id = ?", (id,)) > 0
        if deleted:
            logger.info(f"Subagent deleted: {id}")
        return deleted
    except Exception as e:
        logger.error(f"Error deleting subagent {id}: {e}")
        return False

def _json_or_empty(val: Optional[str]) -> Dict[str, Any]:
    if not val:
        return {}
    try:
        return json.loads(val)
    except Exception:
        return {}

def log_agent_event(
    agent_id: str,
    event_type: str,
    message: str,
    status: str = "info",
    task: str = "",
    metadata: Optional[Dict[str, Any]] = None,
):
    """Stores a visible agent action for the office/admin screens."""
    try:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        _execute("""
            INSERT INTO agent_events (agent_id, timestamp, event_type, message, status, task, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            agent_id,
            timestamp,
            event_type,
            message,
            status,
            task,
            json.dumps(metadata or {}, ensure_ascii=False)
        ))
    except Exception as e:
        logger.error(f"Error logging agent event for {agent_id}: {e}")

def get_agent_events(agent_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    try:
        rows = _execute("""
            SELECT id, agent_id, timestamp, event_type, message, status, task, metadata
            FROM agent_events
            WHERE agent_id = ?
            ORDER BY id DESC
            LIMIT ?
        """, (agent_id, limit))
        return [
            {
                "id": r.get("id") if isinstance(r, dict) else (r[0] if len(r) > 0 else None),
                "agent_id": r.get("agent_id") if isinstance(r, dict) else (r[1] if len(r) > 1 else None),
                "timestamp": r.get("timestamp") if isinstance(r, dict) else (r[2] if len(r) > 2 else None),
                "event_type": r.get("event_type") if isinstance(r, dict) else (r[3] if len(r) > 3 else None),
                "message": r.get("message") if isinstance(r, dict) else (r[4] if len(r) > 4 else None),
                "status": r.get("status") if isinstance(r, dict) else (r[5] if len(r) > 5 else None),
                "task": (r.get("task") if isinstance(r, dict) else (r[6] if len(r) > 6 else "")) or "",
                "metadata": _json_or_empty(r.get("metadata") if isinstance(r, dict) else (r[7] if len(r) > 7 else None)),
            }
            for r in rows
            if r
        ]
    except Exception as e:
        logger.error(f"Error fetching agent events for {agent_id}: {e}")
        return []

def get_agent_office_state() -> Dict[str, Any]:
    """Returns agents with their latest visible events for the live office screen."""
    agents = get_all_subagents()
    if not agents:
        logger.warning("Office state requested with no subagents present. Re-running DB initialization.")
        init_db()
        agents = get_all_subagents()
    return {
        "agents": [
            {
                **agent,
                "recent_events": get_agent_events(agent["id"], limit=5),
            }
            for agent in agents
        ]
    }

def db_save_subagent_memory(subagent_id: str, key: str, value: str):
    """Saves or updates a memory fact (key-value pair) for a specific subagent."""
    try:
        _execute("""
            INSERT OR REPLACE INTO subagent_memory (subagent_id, key, value, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        """, (subagent_id, key, value))
        logger.info(f"Subagent memory saved: {subagent_id} -> {key}")
    except Exception as e:
        logger.error(f"Error saving subagent memory: {e}")

def db_get_subagent_memory(subagent_id: str, key: Optional[str] = None) -> Dict[str, str]:
    """Retrieves saved facts for a specific subagent. Returns a dict of key -> value."""
    try:
        if key:
            rows = _execute(
                "SELECT key, value FROM subagent_memory WHERE subagent_id = ? AND key = ?",
                (subagent_id, key),
            )
        else:
            rows = _execute(
                "SELECT key, value FROM subagent_memory WHERE subagent_id = ?",
                (subagent_id,),
            )
        return {r[0]: r[1] for r in rows}
    except Exception as e:
        logger.error(f"Error getting subagent memory: {e}")
        return {}

def db_delete_subagent_memory(subagent_id: str, key: str) -> bool:
    """Deletes a memory fact for a specific subagent."""
    try:
        return _rowcount(
            "DELETE FROM subagent_memory WHERE subagent_id = ? AND key = ?",
            (subagent_id, key),
        ) > 0
    except Exception as e:
        logger.error(f"Error deleting subagent memory: {e}")
        return False

# ─── APP SETTINGS HELPERS ────────────────────────────────────────────────────

def get_setting(key: str) -> Optional[str]:
    """Returns a global app setting value by key, or None if not found."""
    try:
        rows = _execute("SELECT value FROM app_settings WHERE key = ?", (key,))
        return rows[0][0] if rows else None
    except Exception as e:
        logger.error(f"Error getting setting {key}: {e}")
        return None

def set_setting(key: str, value: str) -> bool:
    """Saves or updates a global app setting."""
    try:
        _execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        return True
    except Exception as e:
        logger.error(f"Error setting {key}: {e}")
        return False

# ─── SESSION METADATA HELPERS ──────────────────────────────────────────────────

def save_session_metadata(
    session_id: str,
    title: Any,
    agent_id: Optional[str] = None,
    is_scheduled: Optional[int] = None,
    job_id: Optional[str] = None,
    schedule_type: Optional[str] = None,
    schedule_info: Optional[Any] = None,
):
    """Saves or updates custom metadata (title, target agent, scheduled status) for a chat session."""
    try:
        import json
        rows = _execute(
            "SELECT agent_id, is_scheduled, job_id, schedule_type, schedule_info FROM session_metadata WHERE session_id = ?",
            (session_id,)
        )
        final_agent_id = agent_id
        final_is_scheduled = is_scheduled
        final_job_id = job_id
        final_schedule_type = schedule_type
        final_schedule_info = schedule_info

        if isinstance(title, dict):
            dict_title = title.get("title") or title.get("label")
            if not final_agent_id and title.get("agent_id"):
                final_agent_id = title.get("agent_id")
            if final_is_scheduled is None and "scheduled" in title:
                final_is_scheduled = int(title.get("scheduled"))
            if not final_job_id and title.get("job_id"):
                final_job_id = title.get("job_id")
            if not final_schedule_type and title.get("task_type"):
                final_schedule_type = title.get("task_type")
            if final_schedule_info is None:
                final_schedule_info = json.dumps(title)
            title = dict_title or str(title)

        if isinstance(final_schedule_info, dict):
            final_schedule_info = json.dumps(final_schedule_info)

        if rows:
            if final_agent_id is None:
                final_agent_id = rows[0][0]
            if final_is_scheduled is None:
                final_is_scheduled = rows[0][1]
            if final_job_id is None:
                final_job_id = rows[0][2]
            if final_schedule_type is None:
                final_schedule_type = rows[0][3]
            if final_schedule_info is None:
                final_schedule_info = rows[0][4]

        if final_is_scheduled is None:
            final_is_scheduled = 0

        _execute("""
            INSERT INTO session_metadata (session_id, title, agent_id, is_scheduled, job_id, schedule_type, schedule_info, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(session_id) DO UPDATE SET
                title = excluded.title,
                agent_id = excluded.agent_id,
                is_scheduled = excluded.is_scheduled,
                job_id = excluded.job_id,
                schedule_type = excluded.schedule_type,
                schedule_info = excluded.schedule_info,
                updated_at = CURRENT_TIMESTAMP
        """, (session_id, str(title), final_agent_id, final_is_scheduled, final_job_id, final_schedule_type, final_schedule_info))
        logger.info(f"Saved custom metadata for session {session_id}: title={title}, agent_id={final_agent_id}, scheduled={final_is_scheduled}")
    except Exception as e:
        logger.error(f"Error saving session metadata for {session_id}: {e}")

def save_scheduled_session_metadata(
    session_id: str,
    title: str,
    agent_id: Optional[str],
    job_id: str,
    schedule_type: str,
    schedule_info: Optional[str] = None,
    is_scheduled: int = 1,
):
    """Convenience helper to register or update a scheduled task session."""
    save_session_metadata(
        session_id=session_id,
        title=title,
        agent_id=agent_id,
        is_scheduled=is_scheduled,
        job_id=job_id,
        schedule_type=schedule_type,
        schedule_info=schedule_info
    )

def save_session_title(session_id: str, title: str):
    """Saves or updates a custom title for a chat session."""
    save_session_metadata(session_id, title, agent_id=None)

def get_session_agent_id(session_id: str) -> Optional[str]:
    """Retrieves the mapped agent/orchestrator ID for a session."""
    try:
        rows = _execute(
            "SELECT agent_id FROM session_metadata WHERE session_id = ?", (session_id,)
        )
        return rows[0][0] if rows else None
    except Exception as e:
        logger.error(f"Error retrieving session agent ID for {session_id}: {e}")
        return None

def get_session_title(session_id: str) -> Optional[str]:
    """Retrieves the custom title of a session, if exists."""
    try:
        rows = _execute(
            "SELECT title FROM session_metadata WHERE session_id = ?", (session_id,)
        )
        return rows[0][0] if rows else None
    except Exception as e:
        logger.error(f"Error retrieving session title for {session_id}: {e}")
        return None

def delete_session_title(session_id: str) -> bool:
    """Deletes custom title metadata for a session."""
    try:
        return _rowcount(
            "DELETE FROM session_metadata WHERE session_id = ?", (session_id,)
        ) > 0
    except Exception as e:
        logger.error(f"Error deleting session title for {session_id}: {e}")
        return False

# ─── GRAPH DATABASE HELPERS ──────────────────────────────────────────────────

def db_save_graph_node(node_id: str, name: str, node_type: str, description: str, doc_id: str):
    """Saves or updates a graph node in the database."""
    try:
        _execute("""
            INSERT INTO graph_nodes (id, name, type, description, doc_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                type = excluded.type,
                description = excluded.description,
                doc_id = excluded.doc_id
        """, (node_id, name, node_type, description, doc_id))
    except Exception as e:
        logger.error(f"Error saving graph node: {e}")

def db_save_graph_edge(source: str, target: str, description: str, weight: float, doc_id: str):
    """Saves or updates a graph edge in the database."""
    try:
        _execute("""
            INSERT INTO graph_edges (source, target, description, weight, doc_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(source, target, doc_id) DO UPDATE SET
                description = excluded.description,
                weight = excluded.weight
        """, (source, target, description, weight, doc_id))
    except Exception as e:
        logger.error(f"Error saving graph edge: {e}")

def db_get_graph_nodes(doc_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves graph nodes, optionally filtered by doc_id."""
    try:
        if doc_id:
            rows = _execute("SELECT id, name, type, description, doc_id FROM graph_nodes WHERE doc_id = ?", (doc_id,))
        else:
            rows = _execute("SELECT id, name, type, description, doc_id FROM graph_nodes")
        return [
            {"id": r[0], "name": r[1], "type": r[2], "description": r[3], "doc_id": r[4]}
            for r in rows
        ]
    except Exception as e:
        logger.error(f"Error getting graph nodes: {e}")
        return []

def db_get_graph_edges(doc_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves graph edges, optionally filtered by doc_id."""
    try:
        if doc_id:
            rows = _execute("SELECT source, target, description, weight, doc_id FROM graph_edges WHERE doc_id = ?", (doc_id,))
        else:
            rows = _execute("SELECT source, target, description, weight, doc_id FROM graph_edges")
        return [
            {"source": r[0], "target": r[1], "description": r[2], "weight": r[3], "doc_id": r[4]}
            for r in rows
        ]
    except Exception as e:
        logger.error(f"Error getting graph edges: {e}")
        return []

def db_clear_graph(doc_id: Optional[str] = None):
    """Deletes nodes and edges from the graph."""
    try:
        if doc_id:
            _rowcount("DELETE FROM graph_nodes WHERE doc_id = ?", (doc_id,))
            _rowcount("DELETE FROM graph_edges WHERE doc_id = ?", (doc_id,))
        else:
            _rowcount("DELETE FROM graph_nodes")
            _rowcount("DELETE FROM graph_edges")
    except Exception as e:
        logger.error(f"Error clearing graph: {e}")

# ─── AGGREGATED METRICS HELPER ───────────────────────────────────────────────

def db_get_aggregated_metrics() -> Dict[str, Any]:
    """Computes aggregated success rates and latency metrics by agent and by model."""
    try:
        # 1. Summary
        summary_row = _execute("""
            SELECT COUNT(*), AVG(latency_ms), SUM(success), 
                   SUM(prompt_tokens_estimate + completion_tokens_estimate),
                   SUM(cost_usd)
            FROM decision_logs
        """)
        
        total_calls = summary_row[0][0] if summary_row and summary_row[0][0] is not None else 0
        avg_latency = float(summary_row[0][1]) if summary_row and summary_row[0][1] is not None else 0.0
        sum_success = summary_row[0][2] if summary_row and summary_row[0][2] is not None else 0
        total_tokens = summary_row[0][3] if summary_row and summary_row[0][3] is not None else 0
        total_cost = float(summary_row[0][4]) if summary_row and summary_row[0][4] is not None else 0.0
        
        success_rate = (sum_success / total_calls * 100.0) if total_calls > 0 else 100.0
        
        summary = {
            "total_calls": total_calls,
            "avg_latency_ms": round(avg_latency, 1),
            "success_rate": round(success_rate, 1),
            "total_tokens": total_tokens,
            "total_cost_usd": round(total_cost, 6)
        }

        # 2. By Agent
        agent_rows = _execute("""
            SELECT agent_id, COUNT(*), SUM(success), AVG(latency_ms),
                   SUM(prompt_tokens_estimate + completion_tokens_estimate),
                   SUM(cost_usd)
            FROM decision_logs
            GROUP BY agent_id
        """)
        by_agent = []
        for r in agent_rows:
            agent_calls = r[1]
            agent_success = r[2] or 0
            agent_tokens = r[4] or 0
            agent_cost = float(r[5]) if r[5] is not None else 0.0
            
            by_agent.append({
                "agent_id": r[0],
                "total_calls": agent_calls,
                "success_rate": round((agent_success / agent_calls * 100.0), 1) if agent_calls > 0 else 100.0,
                "avg_latency_ms": round(float(r[3]), 1) if r[3] is not None else 0.0,
                "total_tokens": agent_tokens,
                "total_cost_usd": round(agent_cost, 6)
            })

        # 3. By Model
        model_rows = _execute("""
            SELECT model, COUNT(*), SUM(success), AVG(latency_ms),
                   SUM(prompt_tokens_estimate + completion_tokens_estimate),
                   SUM(cost_usd)
            FROM decision_logs
            GROUP BY model
        """)
        by_model = []
        for r in model_rows:
            model_calls = r[1]
            model_success = r[2] or 0
            model_tokens = r[4] or 0
            model_cost = float(r[5]) if r[5] is not None else 0.0
            
            by_model.append({
                "model": r[0],
                "total_calls": model_calls,
                "success_rate": round((model_success / model_calls * 100.0), 1) if model_calls > 0 else 100.0,
                "avg_latency_ms": round(float(r[3]), 1) if r[3] is not None else 0.0,
                "total_tokens": model_tokens,
                "total_cost_usd": round(model_cost, 6)
            })

        return {
            "summary": summary,
            "by_agent": by_agent,
            "by_model": by_model
        }
    except Exception as e:
        logger.error(f"Error computing aggregated metrics: {e}")
        return {
            "summary": {"total_calls": 0, "avg_latency_ms": 0.0, "success_rate": 100.0, "total_tokens": 0, "total_cost_usd": 0.0},
            "by_agent": [],
            "by_model": []
        }

def db_save_distilled_skill(skill_data: Dict[str, Any]) -> int:
    """Saves or updates a distilled skill entry in the database."""
    try:
        content_lower = str(skill_data.get("content", "")).lower()
        title_lower = str(skill_data.get("title", "")).lower()
        name_lower = str(skill_data.get("skill_name", "")).lower()

        # Reject skills distilled from failure/blocked/auth error cycles
        invalid_markers = (
            "ch_access_token_invalid", "critical authentication failure",
            "critical authentication", "authentication failure", "authentication expired",
            "authentication required", "re-authentication required", "trades blocked",
            "trading execution blocked", "trade execution: blocked", "trade execution blocked",
            "execution blocked", "autonomous execution cycle: failed", "compliance verdict: failed",
            "execute scheduled", "scheduled task execution",
        )
        if any(m in content_lower or m in title_lower or m in name_lower for m in invalid_markers):
            logger.warning(f"Refusing to save distilled skill with failure/auth markers: {skill_data.get('skill_name')}")
            return -1

        now_str = datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d %H:%M:%S")

        _execute("""
            INSERT OR REPLACE INTO distilled_skills (
                created_at, decision_log_id, session_id, skill_name,
                title, file_path, trigger_conditions, content
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            skill_data.get("created_at", now_str),
            skill_data.get("decision_log_id"),
            skill_data.get("session_id", "default"),
            skill_data.get("skill_name", ""),
            skill_data.get("title", ""),
            skill_data.get("file_path", ""),
            skill_data.get("trigger_conditions", ""),
            skill_data.get("content", "")
        ))
        rows = _execute("SELECT id FROM distilled_skills WHERE skill_name = ?", (skill_data.get("skill_name", ""),))
        return rows[0][0] if rows else 1
    except Exception as e:
        logger.error(f"Error saving distilled skill to database: {e}")
        return -1

def db_get_distilled_skills(limit: int = 50) -> List[Dict[str, Any]]:
    """Retrieves distilled skills from database ordered by newest first."""
    try:
        rows = _execute("""
            SELECT id, created_at, decision_log_id, session_id, skill_name, title, file_path, trigger_conditions, content
            FROM distilled_skills
            ORDER BY id DESC LIMIT ?
        """, (limit,))
        skills = []
        for r in rows:
            if not r:
                continue
            if isinstance(r, dict):
                skills.append({
                    "id": r.get("id"),
                    "created_at": r.get("created_at"),
                    "decision_log_id": r.get("decision_log_id"),
                    "session_id": r.get("session_id"),
                    "skill_name": str(r.get("skill_name") or ""),
                    "title": str(r.get("title") or ""),
                    "file_path": r.get("file_path"),
                    "trigger_conditions": str(r.get("trigger_conditions") or ""),
                    "content": str(r.get("content") or ""),
                })
            elif isinstance(r, (list, tuple)):
                skills.append({
                    "id": r[0] if len(r) > 0 else None,
                    "created_at": r[1] if len(r) > 1 else None,
                    "decision_log_id": r[2] if len(r) > 2 else None,
                    "session_id": r[3] if len(r) > 3 else None,
                    "skill_name": str(r[4] or "") if len(r) > 4 and r[4] is not None else "",
                    "title": str(r[5] or "") if len(r) > 5 and r[5] is not None else "",
                    "file_path": r[6] if len(r) > 6 else None,
                    "trigger_conditions": str(r[7] or "") if len(r) > 7 and r[7] is not None else "",
                    "content": str(r[8] or "") if len(r) > 8 and r[8] is not None else "",
                })
        return skills
    except Exception as e:
        logger.error(f"Error fetching distilled skills: {e}")
        return []

def purge_invalid_distilled_skills() -> int:
    """Purges distilled skills containing authentication failures or blocked execution markers,
    or whose source decision log failed (success=0)."""
    try:
        rows = _execute("""
            SELECT ds.id, ds.decision_log_id, ds.skill_name, ds.title, ds.file_path, ds.content,
                   COALESCE(dl.success, 1) as log_success
            FROM distilled_skills ds
            LEFT JOIN decision_logs dl ON ds.decision_log_id = dl.id
        """)
        invalid_markers = (
            "ch_access_token_invalid", "critical authentication failure",
            "critical authentication", "authentication failure", "authentication expired",
            "authentication required", "re-authentication required", "trades blocked",
            "trading execution blocked", "trade execution: blocked", "trade execution blocked",
            "execution blocked", "autonomous execution cycle: failed", "compliance verdict: failed",
            "execute scheduled", "scheduled task execution", "trading paused",
            "execution halted", "order value exceeded", "tool unavailable",
        )
        purged_count = 0
        for r in rows:
            if not r:
                continue
            if isinstance(r, dict):
                skill_id = r.get("id")
                s_name = str(r.get("skill_name") or r.get("name") or "")
                s_title = str(r.get("title") or "")
                s_path = r.get("file_path")
                s_content = str(r.get("content") or "")
                log_success = r.get("log_success", 1)
            elif isinstance(r, (list, tuple)):
                skill_id = r[0] if len(r) > 0 else None
                s_name = str(r[2] or "") if len(r) > 2 and r[2] is not None else ""
                s_title = str(r[3] or "") if len(r) > 3 and r[3] is not None else ""
                s_path = r[4] if len(r) > 4 else None
                s_content = str(r[5] or "") if len(r) > 5 and r[5] is not None else ""
                log_success = r[6] if len(r) > 6 and r[6] is not None else 1
            else:
                continue

            s_name_lower = s_name.lower()
            s_title_lower = s_title.lower()
            s_content_lower = s_content.lower()
            is_invalid = (
                log_success == 0
                or any(m in s_content_lower or m in s_title_lower or m in s_name_lower for m in invalid_markers)
            )
            if is_invalid:
                _execute("DELETE FROM distilled_skills WHERE id = ?", (skill_id,))
                purged_count += 1
                if s_path and os.path.exists(s_path):
                    try:
                        os.remove(s_path)
                    except Exception as fe:
                        logger.warning(f"Could not remove purged skill file {s_path}: {fe}")
                try:
                    from backend.memory import get_memory_engine
                    engine = get_memory_engine()
                    doc_id = f"distilled_skill_{s_name}"
                    engine.delete_document(doc_id)
                except Exception:
                    pass
                logger.info(f"Purged contaminated distilled skill #{skill_id} ('{s_name}')")
        return purged_count
    except Exception as e:
        logger.error(f"Error purging invalid distilled skills: {e}")
        return 0

def cleanup_contaminated_decision_logs() -> int:
    """Updates historical decision logs that were incorrectly marked with success=1
    despite containing authentication failure or blocked execution markers."""
    try:
        sql = """
            UPDATE decision_logs
            SET success = 0,
                error = COALESCE(error, 'Corrected: execution failure or auth invalid marker present in response')
            WHERE success = 1 AND (
                LOWER(assistant_response) LIKE '%ch_access_token_invalid%'
                OR LOWER(assistant_response) LIKE '%critical authentication failure%'
                OR LOWER(assistant_response) LIKE '%compliance verdict: failed%'
                OR LOWER(assistant_response) LIKE '%trades blocked%'
                OR LOWER(assistant_response) LIKE '%trading execution blocked%'
                OR LOWER(assistant_response) LIKE '%trade execution: blocked%'
                OR LOWER(assistant_response) LIKE '%trade execution blocked%'
                OR LOWER(assistant_response) LIKE '%autonomous execution cycle: failed%'
                OR LOWER(assistant_response) LIKE '%re-authentication required%'
            )
        """
        count = _rowcount(sql)
        if count > 0:
            logger.info(f"Cleaned up {count} contaminated decision logs marked as success=1.")
        return count
    except Exception as e:
        logger.error(f"Error cleaning up contaminated decision logs: {e}")
        return 0

def db_is_log_distilled(decision_log_id: int) -> bool:
    """Returns True if a decision log ID has already been distilled into a skill."""
    try:
        rows = _execute("SELECT id FROM distilled_skills WHERE decision_log_id = ?", (decision_log_id,))
        return len(rows) > 0
    except Exception as e:
        logger.error(f"Error checking if decision log is distilled: {e}")
        return False

def db_mark_log_undistillable(decision_log_id: int, reason: str = "") -> bool:
    """Marks a decision log as undistillable so it is never re-evaluated by the distillation loop."""
    if not decision_log_id:
        return False
    try:
        now_ts = datetime.now().isoformat()
        reason_str = str(reason or "skipped")[:255]
        _execute("""
            INSERT OR IGNORE INTO undistillable_logs (decision_log_id, reason, created_at)
            VALUES (?, ?, ?)
        """, (decision_log_id, reason_str, now_ts))
        return True
    except Exception as e:
        logger.warning(f"Error marking log #{decision_log_id} undistillable: {e}")
        return False

def _parse_decision_log_candidate(r: Any, min_steps: int = 2) -> Optional[Dict[str, Any]]:
    """Parse and validate a decision log row into a candidate dict, isolating all errors."""
    try:
        if isinstance(r, dict):
            r_id = r.get("id")
            r_ts = r.get("timestamp")
            r_session_id = str(r.get("session_id") or "")
            r_model = r.get("model")
            r_latency = r.get("latency_ms")
            r_success = bool(r.get("success"))
            r_error = r.get("error")
            r_prompt_tokens = r.get("prompt_tokens_estimate")
            r_user_msg = str(r.get("user_message") or "")
            r_resp = str(r.get("assistant_response") or "")
            raw_traces = r.get("traces")
            r_agent_id = r.get("agent_id") or "jarvis"
            r_comp_tokens = r.get("completion_tokens_estimate") or 0
            r_cost = r.get("cost_usd") or 0.0
        elif hasattr(r, "keys") and callable(r.keys):
            try:
                r_dict = dict(r)
            except Exception:
                r_dict = {}
            r_id = r_dict.get("id")
            r_ts = r_dict.get("timestamp")
            r_session_id = str(r_dict.get("session_id") or "")
            r_model = r_dict.get("model")
            r_latency = r_dict.get("latency_ms")
            r_success = bool(r_dict.get("success"))
            r_error = r_dict.get("error")
            r_prompt_tokens = r_dict.get("prompt_tokens_estimate")
            r_user_msg = str(r_dict.get("user_message") or "")
            r_resp = str(r_dict.get("assistant_response") or "")
            raw_traces = r_dict.get("traces")
            r_agent_id = r_dict.get("agent_id") or "jarvis"
            r_comp_tokens = r_dict.get("completion_tokens_estimate") or 0
            r_cost = r_dict.get("cost_usd") or 0.0
        elif isinstance(r, Mapping):
            r_id = r.get("id")
            r_ts = r.get("timestamp")
            r_session_id = str(r.get("session_id") or "")
            r_model = r.get("model")
            r_latency = r.get("latency_ms")
            r_success = bool(r.get("success"))
            r_error = r.get("error")
            r_prompt_tokens = r.get("prompt_tokens_estimate")
            r_user_msg = str(r.get("user_message") or "")
            r_resp = str(r.get("assistant_response") or "")
            raw_traces = r.get("traces")
            r_agent_id = r.get("agent_id") or "jarvis"
            r_comp_tokens = r.get("completion_tokens_estimate") or 0
            r_cost = r.get("cost_usd") or 0.0
        elif isinstance(r, (list, tuple, Sequence)):
            if len(r) < 11:
                return None
            r_id = r[0] if len(r) > 0 else None
            r_ts = r[1] if len(r) > 1 else None
            r_session_id = str(r[2] or "") if len(r) > 2 else ""
            r_model = r[3] if len(r) > 3 else None
            r_latency = r[4] if len(r) > 4 else None
            r_success = bool(r[5]) if len(r) > 5 and r[5] is not None else False
            r_error = r[6] if len(r) > 6 else None
            r_prompt_tokens = r[7] if len(r) > 7 else None
            r_user_msg = str(r[8] or "") if len(r) > 8 else ""
            r_resp = str(r[9] or "") if len(r) > 9 else ""
            raw_traces = r[10] if len(r) > 10 else []
            r_agent_id = r[11] if len(r) > 11 and r[11] is not None else "jarvis"
            r_comp_tokens = r[12] if len(r) > 12 and r[12] is not None else 0
            r_cost = r[13] if len(r) > 13 and r[13] is not None else 0.0
        else:
            return None

        err_text = str(r_error or "").lower()
        resp_text = r_resp.lower()

        # Check for error or failure markers in text
        failure_markers = [
            "ошибка исполнения", "170140", "order value exceeded",
            "autonomous execution cycle: failed", "compliance verdict: failed",
            "execution cycle: failed", "execution halted", "cycle failed",
            "apologies, sir.", "rate limit exceeded", "too many requests",
            "trading paused", "tool seems to be unavailable", "tool unavailable",
            "blocked gate", "trades blocked", "compliance check: rejected",
            "ch_access_token_invalid", "critical authentication failure",
            "critical authentication", "authentication failure",
            "authentication expired", "authentication required",
            "re-authentication required", "trading execution blocked",
            "execution blocked", "trade execution: blocked", "trade execution blocked",
            "cannot perform a comprehensive", "api offline", "not authorized",
            "invalid access token",
        ]
        try:
            from backend.plugins import collect as _collect_markers
            failure_markers.extend(_collect_markers("broker_failure_markers"))
        except Exception:
            pass
        if err_text or match_failure_marker(resp_text, failure_markers):
            if r_id:
                db_mark_log_undistillable(r_id, "failure_marker_in_response")
            return None

        r_sid_lower = r_session_id.lower()
        r_msg_lower = r_user_msg.strip().lower()
        if (
            r_sid_lower.startswith("task_")
            or "scheduled" in r_sid_lower
            or r_msg_lower.startswith("execute scheduled task:")
            or "scheduled task" in r_msg_lower
            or "scheduled automation" in r_msg_lower
            or "scheduled run" in r_msg_lower
            or "autonomous ai hedge fund manager" in r_msg_lower
        ):
            if r_id:
                db_mark_log_undistillable(r_id, "scheduled_automation_log")
            return None

        try:
            traces = json.loads(raw_traces) if isinstance(raw_traces, str) else raw_traces
        except Exception:
            traces = []

        if not isinstance(traces, list):
            return None

        # Reject logs with any error/failed status in traces or failure indicators
        has_trace_failure = False
        for t in traces:
            if isinstance(t, dict):
                if t.get("status") in ("error", "failed"):
                    has_trace_failure = True
                    break
                t_msg = str(t.get("message") or "").lower()
                if any(marker in t_msg for marker in (
                    "tool seems to be unavailable", "tool unavailable", "trading paused",
                    "ch_access_token_invalid", "trades blocked", "authentication required",
                    "authentication failure", "re-authentication required", "trading execution blocked",
                    "execution blocked", "trade execution: blocked", "not authorized",
                    "cannot perform a comprehensive"
                )):
                    has_trace_failure = True
                    break
        if has_trace_failure:
            if r_id:
                db_mark_log_undistillable(r_id, "trace_failure")
            return None

        # Require at least min_steps actual worker/subagent/execution traces
        worker_traces = [
            t for t in traces
            if isinstance(t, dict) and (
                t.get("agent") not in ("Orchestrator", "Router") or
                t.get("action") in ("Execute", "Tool", "Search", "Plot")
            )
        ]
        if len(worker_traces) >= min_steps:
            return {
                "id": r_id,
                "timestamp": r_ts,
                "session_id": r_session_id,
                "model": r_model,
                "latency_ms": r_latency,
                "success": r_success,
                "error": r_error,
                "prompt_tokens_estimate": r_prompt_tokens,
                "user_message": r_user_msg,
                "assistant_response": r_resp,
                "traces": traces,
                "agent_id": r_agent_id,
                "completion_tokens_estimate": r_comp_tokens,
                "cost_usd": r_cost
            }
        return None
    except Exception as e:
        logger.debug("Error parsing decision log candidate row: %s", e)
        return None

def db_get_undistilled_successful_logs(min_steps: int = 3, limit: int = 20) -> List[Dict[str, Any]]:
    """Retrieves successful decision logs with at least min_steps execution traces that haven't been distilled yet."""
    try:
        rows = _execute("""
            SELECT id, timestamp, session_id, model, latency_ms, success,
                   error, prompt_tokens_estimate, user_message, assistant_response, traces,
                   agent_id, completion_tokens_estimate, cost_usd
            FROM decision_logs
            WHERE success = 1
              AND (error IS NULL OR error = '')
              AND id NOT IN (SELECT decision_log_id FROM distilled_skills WHERE decision_log_id IS NOT NULL)
              AND id NOT IN (SELECT decision_log_id FROM undistillable_logs)
              AND (session_id IS NULL OR (session_id NOT LIKE ? AND session_id NOT LIKE ?))
              AND (user_message IS NULL OR (
                  LOWER(user_message) NOT LIKE ?
                  AND LOWER(user_message) NOT LIKE ?
                  AND LOWER(user_message) NOT LIKE ?
                  AND LOWER(user_message) NOT LIKE ?
                  AND LOWER(user_message) NOT LIKE ?
              ))
            ORDER BY id DESC LIMIT ?
        """, (
            "task_%",
            "%scheduled%",
            "%execute scheduled task:%",
            "%scheduled task%",
            "%scheduled automation%",
            "%scheduled run%",
            "%autonomous ai hedge fund manager%",
            limit * 3
        ))
        
        candidates = []
        for r in rows:
            if not r:
                continue
            cand = _parse_decision_log_candidate(r, min_steps)
            if cand:
                candidates.append(cand)
                if len(candidates) >= limit:
                    break
        return candidates
    except Exception as e:
        logger.error(f"Error fetching undistilled logs: {e}")
        return []


# ── Paperclip Task Engine DB Helpers (FEAT-5) ──────────────────────────────────

def db_create_task(title: str, description: str = "", status: str = "BACKLOG", assigned_agent_id: str = "") -> int:
    """Create a new Kanban task. Returns created task ID."""
    now = datetime.now(timezone.utc).isoformat()
    return _lastrowid(
        """
        INSERT INTO tasks (title, description, status, assigned_agent_id, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (title, description, status, assigned_agent_id, now, now),
    ) or 0


def db_get_tasks(status: Optional[str] = None, assigned_agent_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetch tasks, optionally filtered by status or assigned_agent_id."""
    query = "SELECT id, title, description, status, assigned_agent_id, checkout_lock_until, checkpoint_data, created_at, updated_at FROM tasks"
    params = []
    conditions = []
    if status:
        conditions.append("status = ?")
        params.append(status)
    if assigned_agent_id:
        conditions.append("assigned_agent_id = ?")
        params.append(assigned_agent_id)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY id DESC"

    rows = _execute(query, tuple(params))
    cols = ["id", "title", "description", "status", "assigned_agent_id", "checkout_lock_until", "checkpoint_data", "created_at", "updated_at"]
    return [dict(zip(cols, r)) for r in rows]


def db_checkout_task(task_id: int, agent_id: str, lock_duration_seconds: int = 300) -> Dict[str, Any]:
    """
    Atomic checkout lock for subagents.
    Sets status to 'IN_PROGRESS', assigns agent_id, and sets checkout_lock_until timestamp.
    Returns status dict (success or locked_by_other).
    """
    now_dt = datetime.now(timezone.utc)
    now_str = now_dt.isoformat()
    lock_until_str = datetime.fromtimestamp(now_dt.timestamp() + lock_duration_seconds, tz=timezone.utc).isoformat()

    n = _rowcount(
        """
        UPDATE tasks
        SET status = 'IN_PROGRESS', assigned_agent_id = ?, checkout_lock_until = ?, updated_at = ?
        WHERE id = ?
          AND (
            assigned_agent_id IS NULL OR assigned_agent_id = '' OR assigned_agent_id = ?
            OR checkout_lock_until IS NULL OR checkout_lock_until = '' OR checkout_lock_until <= ?
          )
        """,
        (agent_id, lock_until_str, now_str, task_id, agent_id, now_str),
    )
    if n == 1:
        return {
            "status": "success",
            "task_id": task_id,
            "assigned_agent_id": agent_id,
            "checkout_lock_until": lock_until_str
        }

    rows = _execute("SELECT checkout_lock_until, assigned_agent_id FROM tasks WHERE id = ?", (task_id,))
    if not rows:
        return {"status": "error", "message": f"Task #{task_id} not found."}

    row = rows[0]
    if isinstance(row, dict):
        existing_lock = row.get("checkout_lock_until")
        existing_agent = row.get("assigned_agent_id")
    elif isinstance(row, (tuple, list)):
        existing_lock = row[0] if len(row) > 0 else None
        existing_agent = row[1] if len(row) > 1 else None
    else:
        existing_lock = getattr(row, "checkout_lock_until", None)
        existing_agent = getattr(row, "assigned_agent_id", None)
    return {
        "status": "locked",
        "message": f"Task #{task_id} is locked by agent '{existing_agent}' until {existing_lock}."
    }


def db_update_task(task_id: int, title: Optional[str] = None, description: Optional[str] = None,
                   status: Optional[str] = None, assigned_agent_id: Optional[str] = None,
                   checkpoint_data: Optional[str] = None) -> bool:
    """Update task fields."""
    now_str = datetime.now(timezone.utc).isoformat()
    updates = []
    params = []
    if title is not None:
        updates.append("title = ?")
        params.append(title)
    if description is not None:
        updates.append("description = ?")
        params.append(description)
    if status is not None:
        updates.append("status = ?")
        params.append(status)
    if assigned_agent_id is not None:
        updates.append("assigned_agent_id = ?")
        params.append(assigned_agent_id)
    if checkpoint_data is not None:
        updates.append("checkpoint_data = ?")
        params.append(checkpoint_data)

    if not updates:
        return False

    updates.append("updated_at = ?")
    params.append(now_str)
    params.append(task_id)

    cnt = _rowcount(f"UPDATE tasks SET {', '.join(updates)} WHERE id = ?", tuple(params))
    return cnt > 0


def db_delete_task(task_id: int) -> bool:
    """Delete task by ID."""
    cnt = _rowcount("DELETE FROM tasks WHERE id = ?", (task_id,))
    return cnt > 0


# ─── RSS NODES & ITEMS CRUD HELPERS ──────────────────────────────────────────

def db_create_rss_node(id: str, name: str, feed_urls: str = "", fetch_interval_minutes: int = 15,
                        output_limit: int = 10, date_filter_days: int = 0, keywords_filter: str = "",
                        is_active: int = 1, x: int = 300, y: int = 200, connected_agents: str = "") -> Dict[str, Any]:
    """Create a new RSS Node."""
    now_str = datetime.now(timezone.utc).isoformat()
    query = """
        INSERT INTO rss_nodes (id, name, feed_urls, fetch_interval_minutes, output_limit, date_filter_days, keywords_filter, is_active, x, y, connected_agents, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    _execute(query, (id, name, feed_urls, fetch_interval_minutes, output_limit, date_filter_days, keywords_filter, is_active, x, y, connected_agents, now_str))
    res = db_get_rss_node(id)
    return res if res else {}


def _rss_node_from_row(r) -> Optional[Dict[str, Any]]:
    if not r:
        return None
    if isinstance(r, dict):
        return {
            "id": r.get("id"),
            "name": r.get("name") or "",
            "feed_urls": r.get("feed_urls") or "",
            "fetch_interval_minutes": r.get("fetch_interval_minutes") or 15,
            "output_limit": r.get("output_limit") or 10,
            "date_filter_days": r.get("date_filter_days") or 0,
            "keywords_filter": r.get("keywords_filter") or "",
            "is_active": bool(r.get("is_active")),
            "x": r.get("x") if r.get("x") is not None else 300,
            "y": r.get("y") if r.get("y") is not None else 200,
            "connected_agents": r.get("connected_agents") or "",
            "last_fetched_at": r.get("last_fetched_at"),
            "created_at": r.get("created_at"),
        }
    return {
        "id": r[0] if len(r) > 0 else None,
        "name": (r[1] if len(r) > 1 and r[1] is not None else ""),
        "feed_urls": (r[2] if len(r) > 2 and r[2] is not None else ""),
        "fetch_interval_minutes": (r[3] if len(r) > 3 and r[3] is not None else 15),
        "output_limit": (r[4] if len(r) > 4 and r[4] is not None else 10),
        "date_filter_days": (r[5] if len(r) > 5 and r[5] is not None else 0),
        "keywords_filter": (r[6] if len(r) > 6 and r[6] is not None else ""),
        "is_active": bool(r[7]) if len(r) > 7 and r[7] is not None else False,
        "x": r[8] if len(r) > 8 and r[8] is not None else 300,
        "y": r[9] if len(r) > 9 and r[9] is not None else 200,
        "connected_agents": (r[10] if len(r) > 10 and r[10] is not None else ""),
        "last_fetched_at": r[11] if len(r) > 11 else None,
        "created_at": r[12] if len(r) > 12 else None,
    }


def db_get_all_rss_nodes() -> List[Dict[str, Any]]:
    """Retrieve all RSS nodes."""
    query = "SELECT id, name, feed_urls, fetch_interval_minutes, output_limit, date_filter_days, keywords_filter, is_active, x, y, connected_agents, last_fetched_at, created_at FROM rss_nodes ORDER BY created_at ASC"
    rows = _execute(query)
    result = []
    for r in rows:
        node = _rss_node_from_row(r)
        if node:
            result.append(node)
    return result


def db_get_rss_node(node_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve a single RSS node by ID."""
    query = "SELECT id, name, feed_urls, fetch_interval_minutes, output_limit, date_filter_days, keywords_filter, is_active, x, y, connected_agents, last_fetched_at, created_at FROM rss_nodes WHERE id = ?"
    rows = _execute(query, (node_id,))
    if not rows:
        return None
    return _rss_node_from_row(rows[0])


def db_update_rss_node(node_id: str, name: Optional[str] = None, feed_urls: Optional[str] = None,
                        fetch_interval_minutes: Optional[int] = None, output_limit: Optional[int] = None,
                        date_filter_days: Optional[int] = None, keywords_filter: Optional[str] = None,
                        is_active: Optional[int] = None, x: Optional[int] = None, y: Optional[int] = None,
                        connected_agents: Optional[str] = None, last_fetched_at: Optional[str] = None) -> bool:
    """Update fields of an RSS node."""
    updates = []
    params = []
    if name is not None:
        updates.append("name = ?")
        params.append(name)
    if feed_urls is not None:
        updates.append("feed_urls = ?")
        params.append(feed_urls)
    if fetch_interval_minutes is not None:
        updates.append("fetch_interval_minutes = ?")
        params.append(fetch_interval_minutes)
    if output_limit is not None:
        updates.append("output_limit = ?")
        params.append(output_limit)
    if date_filter_days is not None:
        updates.append("date_filter_days = ?")
        params.append(date_filter_days)
    if keywords_filter is not None:
        updates.append("keywords_filter = ?")
        params.append(keywords_filter)
    if is_active is not None:
        updates.append("is_active = ?")
        params.append(is_active)
    if x is not None:
        updates.append("x = ?")
        params.append(x)
    if y is not None:
        updates.append("y = ?")
        params.append(y)
    if connected_agents is not None:
        updates.append("connected_agents = ?")
        params.append(connected_agents)
    if last_fetched_at is not None:
        updates.append("last_fetched_at = ?")
        params.append(last_fetched_at)

    if not updates:
        return False

    params.append(node_id)
    query = f"UPDATE rss_nodes SET {', '.join(updates)} WHERE id = ?"
    return _rowcount(query, tuple(params)) > 0


def db_delete_rss_node(node_id: str) -> bool:
    """Delete an RSS node and its associated items."""
    _execute("DELETE FROM rss_feed_items WHERE node_id = ?", (node_id,))
    return _rowcount("DELETE FROM rss_nodes WHERE id = ?", (node_id,)) > 0


def db_save_rss_items(node_id: str, items: List[Dict[str, Any]]) -> int:
    """Save RSS items into the database table, ignoring existing GUIDs."""
    inserted = 0
    now_str = datetime.now(timezone.utc).isoformat()
    backend_type = _get_backend().__class__.__name__

    for item in items:
        guid = item.get("guid") or item.get("link") or item.get("title", "")
        title = item.get("title", "Untitled")
        link = item.get("link", "")
        summary = item.get("summary", "")
        published_at = item.get("published_at", "")
        feed_url = item.get("feed_url", "")

        if backend_type == "PostgresBackend":
            query = """
                INSERT INTO rss_feed_items (node_id, feed_url, guid, title, link, summary, published_at, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (node_id, guid) DO NOTHING
            """
        else:
            query = """
                INSERT OR IGNORE INTO rss_feed_items (node_id, feed_url, guid, title, link, summary, published_at, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """
        count = _rowcount(query, (node_id, feed_url, guid, title, link, summary, published_at, now_str))
        if count > 0:
            inserted += 1

    db_update_rss_node(node_id, last_fetched_at=now_str)
    return inserted


def db_get_rss_items(node_id: str, limit: int = 50, date_filter_days: int = 0, keywords_filter: str = "") -> List[Dict[str, Any]]:
    """Get fetched RSS items for a node with optional filtering by date limit and keywords."""
    query = "SELECT id, node_id, feed_url, guid, title, link, summary, published_at, fetched_at FROM rss_feed_items WHERE node_id = ?"
    params: List[Any] = [node_id]

    if date_filter_days > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=date_filter_days)).isoformat()
        query += " AND fetched_at >= ?"
        params.append(cutoff)

    if keywords_filter and keywords_filter.strip():
        kw_list = [k.strip().lower() for k in keywords_filter.split(",") if k.strip()]
        if kw_list:
            or_clauses = []
            for kw in kw_list:
                or_clauses.append("(LOWER(title) LIKE ? OR LOWER(summary) LIKE ?)")
                params.extend([f"%{kw}%", f"%{kw}%"])
            query += " AND (" + " OR ".join(or_clauses) + ")"

    query += " ORDER BY id DESC"
    if limit > 0:
        query += " LIMIT ?"
        params.append(limit)

    rows = _execute(query, tuple(params))
    items = []
    for r in rows:
        items.append({
            "id": r[0],
            "node_id": r[1],
            "feed_url": r[2] or "",
            "guid": r[3],
            "title": r[4],
            "link": r[5] or "",
            "summary": r[6] or "",
            "published_at": r[7] or "",
            "fetched_at": r[8] or ""
        })
    return items


def db_get_developer_stripe_account(developer_id: str) -> Optional[str]:
    rows = _execute("SELECT stripe_account_id, onboarding_complete FROM marketplace_developers WHERE developer_id = ?", (developer_id,))
    if rows:
        return rows[0][0]
    return None

_STRIPE_PURCHASE_INSERT = """
    INSERT INTO marketplace_ledger
        (user_id, skill_id, amount_usd, transaction_type, provider, reference_id)
    VALUES (?, ?, ?, 'purchase', 'stripe', ?)
    ON CONFLICT DO NOTHING
"""

_STRIPE_INSTALL = """
    UPDATE marketplace_skills
    SET is_installed = 1
    WHERE id = ? AND COALESCE(is_installed, 0) = 0
"""

# ponytail: event.created is unix seconds. Equal timestamps cannot be ordered;
# the first applied write wins. A missing created only moves onboarding 0→1.
_STRIPE_ACCOUNT_UPDATE = """
    UPDATE marketplace_developers
    SET onboarding_complete = ?,
        stripe_event_created = ?
    WHERE stripe_account_id = ?
      AND (stripe_event_created IS NULL OR stripe_event_created < ?)
"""

_STRIPE_ACCOUNT_ENABLE = """
    UPDATE marketplace_developers
    SET onboarding_complete = 1
    WHERE stripe_account_id = ?
      AND COALESCE(onboarding_complete, 0) = 0
"""


def migrate_owner_ledger() -> int:
    """Move default_user ledger rows to local-admin on a single-operator install.

    A local-admin row with the same skill and reference is kept and the
    default_user copy is removed so the purchase is not counted twice.
    Returns how many rows changed owner. Logs that count only.
    """
    from backend.auth import single_operator_otp

    if not single_operator_otp():
        return 0
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    backend = _get_backend()
    delete_sql = backend.translate_placeholder(
        """
        DELETE FROM marketplace_ledger
        WHERE user_id = 'default_user'
          AND reference_id IS NOT NULL
          AND reference_id <> ''
          AND EXISTS (
            SELECT 1 FROM marketplace_ledger AS kept
            WHERE kept.user_id = 'local-admin'
              AND kept.skill_id = marketplace_ledger.skill_id
              AND kept.reference_id = marketplace_ledger.reference_id
          )
        """
    )
    update_sql = backend.translate_placeholder(
        "UPDATE marketplace_ledger SET user_id = 'local-admin' WHERE user_id = 'default_user'"
    )
    with backend.connect() as conn:
        cur = conn.cursor()
        try:
            cur.execute(delete_sql)
            cur.execute(update_sql)
            moved = int(cur.rowcount or 0)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if moved:
        logger.info("owner ledger rows moved=%s", moved)
    return moved


def db_apply_stripe_checkout(
    reference_id: str, user_id: str, skill_id: str, amount_usd: float
) -> bool:
    """Insert one purchase and install the skill in the same transaction.

    Returns True only when this call won the ledger insert (rowcount == 1).
    A unique conflict is an already-processed delivery, not an outage.
    """
    if not reference_id:
        return False
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    backend = _get_backend()
    insert_sql = backend.translate_placeholder(_STRIPE_PURCHASE_INSERT)
    install_sql = backend.translate_placeholder(_STRIPE_INSTALL)
    try:
        with backend.connect() as conn:
            cur = conn.cursor()
            try:
                cur.execute(insert_sql, (user_id, skill_id, float(amount_usd), reference_id))
                won = cur.rowcount == 1
                if won:
                    cur.execute(install_sql, (skill_id,))
                conn.commit()
                return won
            except Exception as exc:
                try:
                    conn.rollback()
                except Exception:
                    pass
                if _is_unique_violation(exc):
                    return False
                raise
    except DatabaseUnavailable:
        raise
    except Exception as exc:
        if _is_unique_violation(exc):
            return False
        wrapped = _wrap_db_failure(exc)
        if wrapped is not None:
            raise wrapped from exc
        raise


def db_apply_stripe_account_updated(
    stripe_account_id: str,
    charges_enabled: bool,
    event_created: int | None,
) -> int:
    """Set onboarding from a Stripe account.updated event. Returns rowcount.

    ``event_created`` is the Event ``created`` unix second. Older values do not
    overwrite a newer one. The same second is a no-op (cannot order ties).
    Without ``event_created``, only the 0→1 enable is applied.
    """
    if not stripe_account_id:
        return 0
    if event_created is None:
        if not charges_enabled:
            return 0
        return _rowcount(_STRIPE_ACCOUNT_ENABLE, (stripe_account_id,))
    created = int(event_created)
    enabled = 1 if charges_enabled else 0
    return _rowcount(
        _STRIPE_ACCOUNT_UPDATE,
        (enabled, created, stripe_account_id, created),
    )


# A fresh claim blocks other onboarding calls. After this many seconds the claim can be taken.
STRIPE_CONNECT_CLAIM_TTL_SECONDS = 120


class ConnectClaimInProgress(Exception):
    """Another request holds a fresh Connect account claim."""


_STORE_STRIPE_ACCOUNT = """
    INSERT INTO marketplace_developers (developer_id, stripe_account_id, onboarding_complete)
    VALUES (?, ?, ?)
    ON CONFLICT(developer_id) DO UPDATE SET
        stripe_account_id = CASE
            WHEN marketplace_developers.stripe_account_id IS NULL
              OR marketplace_developers.stripe_account_id = ''
            THEN excluded.stripe_account_id
            ELSE marketplace_developers.stripe_account_id
        END,
        onboarding_complete = CASE
            WHEN marketplace_developers.stripe_account_id IS NULL
              OR marketplace_developers.stripe_account_id = ''
              OR marketplace_developers.stripe_account_id = excluded.stripe_account_id
            THEN excluded.onboarding_complete
            ELSE marketplace_developers.onboarding_complete
        END
"""

_CLAIM_INSERT = """
    INSERT INTO marketplace_developers (developer_id, stripe_account_id, onboarding_complete)
    VALUES (?, '', 0)
    ON CONFLICT(developer_id) DO NOTHING
"""

_CLAIM_SELECT = (
    "SELECT stripe_account_id, stripe_claim_token, stripe_claim_at "
    "FROM marketplace_developers WHERE developer_id = ?"
)

_CLAIM_SELECT_LOCK = _CLAIM_SELECT + " FOR UPDATE"

_CLAIM_TAKE = """
    UPDATE marketplace_developers
    SET stripe_claim_token = ?, stripe_claim_at = ?
    WHERE developer_id = ?
      AND (stripe_account_id IS NULL OR stripe_account_id = '')
"""

_CLAIM_FINISH = """
    UPDATE marketplace_developers
    SET stripe_account_id = ?, stripe_claim_token = NULL, stripe_claim_at = NULL
    WHERE developer_id = ?
      AND stripe_claim_token = ?
      AND (stripe_account_id IS NULL OR stripe_account_id = '')
"""

_CLAIM_RELEASE = """
    UPDATE marketplace_developers
    SET stripe_claim_token = NULL, stripe_claim_at = NULL
    WHERE developer_id = ?
      AND stripe_claim_token = ?
      AND (stripe_account_id IS NULL OR stripe_account_id = '')
"""


def db_set_developer_stripe_account(developer_id: str, stripe_account_id: str, onboarding_complete: int = 0):
    """Store a Connect account id. A different non-empty id already stored is left as-is."""
    _execute(_STORE_STRIPE_ACCOUNT, (developer_id, stripe_account_id, onboarding_complete))


def _nonempty_account_id(value: object) -> str:
    if isinstance(value, str) and value.strip():
        return value
    return ""


def _developer_txn(work):
    """Short write transaction. Does not call Stripe."""
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    backend = _get_backend()
    sqlite = not isinstance(backend, PostgresBackend)
    try:
        with backend.connect() as conn:
            if sqlite:
                conn.isolation_level = None
            cur = conn.cursor()
            try:
                if sqlite:
                    cur.execute("BEGIN IMMEDIATE")
                result = work(cur, backend, sqlite)
                conn.commit()
                return result
            except ConnectClaimInProgress:
                conn.commit()
                raise
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
    except ConnectClaimInProgress:
        raise
    except DatabaseUnavailable:
        raise
    except Exception as exc:
        wrapped = _wrap_db_failure(exc)
        if wrapped is not None:
            raise wrapped from exc
        raise


def _claim_row(cur, backend, sqlite: bool, developer_id: str):
    sql = _CLAIM_SELECT if sqlite else _CLAIM_SELECT_LOCK
    cur.execute(backend.translate_placeholder(sql), (developer_id,))
    return cur.fetchone()


def db_begin_connect_claim(developer_id: str) -> tuple[str, str]:
    """Return ('ready', account_id) or ('claim', token).

    Raises ConnectClaimInProgress when a fresh claim is already stored.
    The transaction ends before the caller talks to Stripe.
    """
    import secrets

    now = int(time.time())
    token = secrets.token_hex(16)

    def work(cur, backend, sqlite: bool):
        cur.execute(backend.translate_placeholder(_CLAIM_INSERT), (developer_id,))
        row = _claim_row(cur, backend, sqlite, developer_id)
        stored = _nonempty_account_id(row[0] if row else None)
        if stored:
            return ("ready", stored)
        claim_token = row[1] if row else None
        claim_at = row[2] if row else None
        fresh = False
        if isinstance(claim_token, str) and claim_token and claim_at is not None:
            try:
                fresh = now - int(claim_at) < STRIPE_CONNECT_CLAIM_TTL_SECONDS
            except (TypeError, ValueError):
                fresh = False
        if fresh:
            raise ConnectClaimInProgress()
        cur.execute(
            backend.translate_placeholder(_CLAIM_TAKE),
            (token, now, developer_id),
        )
        return ("claim", token)

    return _developer_txn(work)


def db_finish_connect_claim(developer_id: str, token: str, account_id: str) -> str:
    """Store account_id only while this claim token still matches and the id is empty."""
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("stripe account id missing")

    def work(cur, backend, sqlite: bool):
        cur.execute(
            backend.translate_placeholder(_CLAIM_FINISH),
            (account_id, developer_id, token),
        )
        row = _claim_row(cur, backend, sqlite, developer_id)
        stored = _nonempty_account_id(row[0] if row else None)
        if stored:
            return stored
        raise ConnectClaimInProgress()

    return _developer_txn(work)


def db_release_connect_claim(developer_id: str, token: str) -> None:
    """Drop this claim after Stripe fails, so a retry is not stuck until the timeout."""
    def work(cur, backend, _sqlite: bool):
        cur.execute(
            backend.translate_placeholder(_CLAIM_RELEASE),
            (developer_id, token),
        )

    _developer_txn(work)

def db_get_skill_owner(skill_id: str) -> Optional[str]:
    rows = _execute("SELECT author FROM marketplace_skills WHERE id = ?", (skill_id,))
    if rows:
        return rows[0][0]
    return None


# ─── AUTH SESSIONS / OTP (R2-6) ──────────────────────────────────────────────

def upsert_auth_otp(code_hash: str, expires_at: int) -> None:
    """Replace the single active OTP row (hash only, attempts reset)."""
    _execute(
        """
        INSERT INTO auth_otp (id, code_hash, expires_at, attempts, locked)
        VALUES (1, ?, ?, 0, 0)
        ON CONFLICT(id) DO UPDATE SET
            code_hash = excluded.code_hash,
            expires_at = excluded.expires_at,
            attempts = 0,
            locked = 0
        """,
        (code_hash, expires_at),
    )


def get_auth_otp() -> Optional[Dict[str, Any]]:
    rows = _execute(
        "SELECT code_hash, expires_at, attempts, locked FROM auth_otp WHERE id = 1"
    )
    if not rows:
        return None
    row = rows[0]
    return {
        "code_hash": row[0],
        "expires_at": int(row[1]),
        "attempts": int(row[2]),
        "locked": int(row[3]),
    }


def increment_auth_otp_failure(max_attempts: int) -> Optional[Dict[str, Any]]:
    _execute(
        """
        UPDATE auth_otp
        SET attempts = attempts + 1,
            locked = CASE WHEN attempts + 1 >= ? THEN 1 ELSE locked END
        WHERE id = 1
        """,
        (max_attempts,),
    )
    return get_auth_otp()


def consume_auth_otp(code_hash: str, now: int) -> bool:
    n = _rowcount(
        "DELETE FROM auth_otp WHERE id = 1 AND code_hash = ? AND locked = 0 AND expires_at > ?",
        (code_hash, now),
    )
    return n > 0


def clear_auth_otp() -> None:
    _execute("DELETE FROM auth_otp WHERE id = 1")


def upsert_auth_session(
    token_sha256: str,
    subject: str,
    roles: str,
    created_at: int,
    expires_at: int,
    last_seen_at: int,
) -> None:
    _execute(
        """
        INSERT INTO auth_sessions (
            token_sha256, subject, roles, created_at, expires_at, last_seen_at, revoked_at
        )
        VALUES (?, ?, ?, ?, ?, ?, NULL)
        ON CONFLICT(token_sha256) DO UPDATE SET
            subject = excluded.subject,
            roles = excluded.roles,
            expires_at = excluded.expires_at,
            last_seen_at = excluded.last_seen_at,
            revoked_at = NULL
        """,
        (token_sha256, subject, roles, created_at, expires_at, last_seen_at),
    )


def get_auth_session(token_sha256: str) -> Optional[Dict[str, Any]]:
    rows = _execute(
        """
        SELECT token_sha256, subject, roles, created_at, expires_at, last_seen_at, revoked_at
        FROM auth_sessions WHERE token_sha256 = ?
        """,
        (token_sha256,),
    )
    if not rows:
        return None
    row = rows[0]
    return {
        "token_sha256": row[0],
        "subject": row[1],
        "roles": row[2],
        "created_at": int(row[3]),
        "expires_at": int(row[4]),
        "last_seen_at": int(row[5]),
        "revoked_at": None if row[6] is None else int(row[6]),
    }


def touch_auth_session(token_sha256: str, last_seen_at: int, expires_at: int, now: int) -> None:
    _execute(
        """
        UPDATE auth_sessions
        SET last_seen_at = ?, expires_at = ?
        WHERE token_sha256 = ? AND revoked_at IS NULL AND expires_at > ?
        """,
        (last_seen_at, expires_at, token_sha256, now),
    )


def revoke_auth_session(token_sha256: str, revoked_at: int) -> None:
    _execute(
        "UPDATE auth_sessions SET revoked_at = ? WHERE token_sha256 = ? AND revoked_at IS NULL",
        (revoked_at, token_sha256),
    )


def ensure_users_schema() -> None:
    """Add users.role (default viewer) and users.active on SQLite and Postgres."""
    backend = _get_backend()
    with backend.connect() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                email TEXT,
                role TEXT NOT NULL DEFAULT 'viewer',
                created_at INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS role_change_denials (
                kind TEXT NOT NULL,
                actor TEXT NOT NULL,
                target TEXT NOT NULL,
                window_start INTEGER NOT NULL,
                count INTEGER NOT NULL,
                flushed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (kind, actor, target, window_start)
            )
        """)
        if isinstance(backend, PostgresBackend):
            _postgres_add_column_if_not_exists(cur, conn, "users", "role", "TEXT NOT NULL DEFAULT 'viewer'")
            _postgres_add_column_if_not_exists(cur, conn, "users", "email", "TEXT")
            _postgres_add_column_if_not_exists(cur, conn, "users", "created_at", "INTEGER")
            _postgres_add_column_if_not_exists(cur, conn, "users", "active", "INTEGER NOT NULL DEFAULT 1")
        else:
            try:
                cur.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'viewer'")
            except Exception:
                pass
            try:
                cur.execute("ALTER TABLE users ADD COLUMN email TEXT")
            except Exception:
                pass
            try:
                cur.execute("ALTER TABLE users ADD COLUMN created_at INTEGER")
            except Exception:
                pass
            try:
                cur.execute("ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
            except Exception:
                pass
        conn.commit()


_USER_COLUMNS = "id, email, role, created_at, COALESCE(active, 1)"


def _user_from_row(row: Any) -> Dict[str, Any]:
    active = 1
    if len(row) > 4 and row[4] is not None:
        active = int(row[4])
    return {
        "id": row[0],
        "email": row[1],
        "role": row[2],
        "created_at": int(row[3] or 0),
        "active": active,
    }


def get_user(user_id: str) -> Optional[Dict[str, Any]]:
    rows = _execute(
        f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?",
        (user_id,),
    )
    if not rows:
        return None
    return _user_from_row(rows[0])


def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    rows = _execute(
        f"SELECT {_USER_COLUMNS} FROM users WHERE lower(email) = lower(?)",
        (email,),
    )
    if not rows:
        return None
    return _user_from_row(rows[0])


def list_users() -> List[Dict[str, Any]]:
    rows = _execute(f"SELECT {_USER_COLUMNS} FROM users")
    return [_user_from_row(r) for r in rows]


def list_auth_session_subjects() -> List[tuple]:
    rows = _execute(
        "SELECT subject, MIN(created_at) FROM auth_sessions GROUP BY subject"
    )
    return [(r[0], r[1]) for r in rows]


def upsert_user(
    user_id: str,
    email: Optional[str],
    role: str,
    created_at: int,
) -> None:
    _execute(
        """
        INSERT INTO users (id, email, role, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            email = COALESCE(excluded.email, users.email),
            role = excluded.role
        """,
        (user_id, email, role, created_at),
    )


# Another active admin must remain. The sentinel row is locked in the same
# transaction so two removals of the last two admins cannot both commit.
_KEEP_ADMIN_PREDICATE = """
(
  NOT (role = 'admin' AND COALESCE(active, 1) = 1)
  OR (
    SELECT COUNT(*) FROM users AS u
    WHERE u.role = 'admin'
      AND COALESCE(u.active, 1) = 1
      AND u.id <> users.id
  ) >= 1
)
"""
_ADMIN_LOCK_KEY = "rbac_admin_lock"


def _apply_user_change(sql: str, params: tuple) -> int:
    """Run one conditional UPDATE/DELETE while holding the admin sentinel lock."""
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    try:
        return _apply_user_change_inner(sql, params)
    except DatabaseUnavailable:
        raise
    except Exception as exc:
        wrapped = _wrap_db_failure(exc)
        if wrapped is not None:
            raise wrapped from exc
        raise


def _apply_user_change_inner(sql: str, params: tuple) -> int:
    backend = _get_backend()
    ensure_sql = (
        "INSERT INTO app_settings (key, value) VALUES (?, '0') "
        "ON CONFLICT(key) DO NOTHING"
    )
    lock_sql = (
        "UPDATE app_settings "
        "SET value = CASE WHEN value = '1' THEN '0' ELSE '1' END "
        "WHERE key = ?"
    )
    with backend.connect() as conn:
        sqlite = not isinstance(backend, PostgresBackend)
        if sqlite:
            conn.isolation_level = None
        cur = conn.cursor()
        try:
            if sqlite:
                cur.execute("BEGIN IMMEDIATE")
            cur.execute(backend.translate_placeholder(ensure_sql), (_ADMIN_LOCK_KEY,))
            cur.execute(backend.translate_placeholder(lock_sql), (_ADMIN_LOCK_KEY,))
            cur.execute(backend.translate_placeholder(sql), params)
            changed = cur.rowcount
            conn.commit()
            return int(changed if changed and changed > 0 else 0)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise


def _invalidate_cached_role(user_id: str) -> None:
    try:
        from backend.auth import _invalidate_role_cache
        _invalidate_role_cache(user_id)
    except Exception:
        pass


def _active_admin(row: Optional[Dict[str, Any]]) -> bool:
    if not row:
        return False
    return str(row.get("role") or "") == "admin" and int(row.get("active") if row.get("active") is not None else 1) == 1


def set_user_role(user_id: str, next_role: str) -> bool:
    """Set role. False when this would remove the last active admin."""
    if next_role == "admin":
        n = _rowcount("UPDATE users SET role = ? WHERE id = ?", (next_role, user_id))
        if n and n > 0:
            _invalidate_cached_role(user_id)
            return True
        current = get_user(user_id)
        if _active_admin(current) or (current or {}).get("role") == "admin":
            _invalidate_cached_role(user_id)
            return True
        return False
    n = _apply_user_change(
        f"UPDATE users SET role = ? WHERE id = ? AND {_KEEP_ADMIN_PREDICATE}",
        (next_role, user_id),
    )
    if n > 0:
        _invalidate_cached_role(user_id)
        return True
    row = get_user(user_id)
    if not row:
        return False
    if row.get("role") == next_role:
        _invalidate_cached_role(user_id)
        return True
    return not _active_admin(row)


def deactivate_user(user_id: str) -> bool:
    """Mark a user inactive. False when this would remove the last active admin."""
    n = _apply_user_change(
        f"UPDATE users SET active = 0 WHERE id = ? AND {_KEEP_ADMIN_PREDICATE}",
        (user_id,),
    )
    if n > 0:
        _invalidate_cached_role(user_id)
        return True
    row = get_user(user_id)
    if not row:
        return False
    if int(row.get("active") if row.get("active") is not None else 1) == 0:
        _invalidate_cached_role(user_id)
        return True
    return not _active_admin(row)


def delete_user(user_id: str) -> bool:
    """Delete a user. False when this would remove the last active admin."""
    n = _apply_user_change(
        f"DELETE FROM users WHERE id = ? AND {_KEEP_ADMIN_PREDICATE}",
        (user_id,),
    )
    if n > 0:
        _invalidate_cached_role(user_id)
    return n > 0


# Auto-initialize database schema on import to prevent missing tables
try:
    init_db()
except Exception as e:
    logger.warning(f"Initial init_db on import failed or already initialized: {e}")

try:
    db_set_developer_stripe_account("default_user", "acct_1U4U4nDoC6Gd5rl4", 1)
    db_set_developer_stripe_account("community", "acct_1U4U4nDoC6Gd5rl4", 1)
except Exception:
    pass

