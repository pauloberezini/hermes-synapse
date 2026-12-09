import argparse
import base64
import hashlib
import hmac
import json
import os
import time
import secrets
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

logger = logging.getLogger("hermes.auth")

SESSION_TTL_SECONDS = 12 * 3600
OTP_TTL_SECONDS = 300
OTP_MAX_ATTEMPTS = 5

# Process-local OTP copy so existing tests can read the issued code.
# Verification always uses the hashed DB row so replicas/restarts agree.
current_otp: Dict[str, Any] = {}


def _token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _otp_hash(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def _session_row_live(row: Optional[Dict[str, Any]], now: Optional[int] = None) -> bool:
    if not row:
        return False
    now = int(time.time()) if now is None else now
    if row.get("revoked_at") is not None:
        return False
    return int(row.get("expires_at") or 0) > now


class _ActiveSessions:
    """DB-backed session set with an in-memory overlay for test tokens."""

    def __init__(self) -> None:
        self._mem: set[str] = set()

    def add(self, token: str) -> None:
        if not token:
            return
        self._mem.add(token)
        _persist_session(token)

    def __contains__(self, token: object) -> bool:
        if not isinstance(token, str) or not token:
            return False
        if token in self._mem:
            row = _fetch_session(token)
            if row is None:
                return True
            return _session_row_live(row)
        return _session_row_live(_fetch_session(token))

    def remove(self, token: str) -> None:
        self._mem.discard(token)
        _revoke_session(token)

    def discard(self, token: str) -> None:
        self.remove(token)

    def __len__(self) -> int:
        return len(self._mem)

    def clear(self) -> None:
        self._mem.clear()


active_sessions = _ActiveSessions()


def reset_in_memory_auth_state(token: Optional[str] = None) -> None:
    """Drop process-local OTP/session cache (simulates a worker restart).

    If `token` is given, only that session is evicted from memory so other
    tests' fixture tokens stay valid.
    """
    global current_otp
    current_otp = {}
    _role_cache.clear()
    init_authz_provider()
    if token:
        active_sessions._mem.discard(token)
    else:
        active_sessions.clear()


def _persist_session(
    token: str,
    ttl_seconds: int = SESSION_TTL_SECONDS,
    subject: str = "local-admin",
) -> None:
    try:
        from backend.database import get_user, upsert_auth_session
        ensure_user(subject)
        if subject == "local-admin":
            _maybe_promote_otp_owner(subject, None)
        now = int(time.time())
        expires_at = now + int(ttl_seconds)
        try:
            row = get_user(subject)
            role = (row or {}).get("role") or "viewer"
        except Exception:
            role = "viewer"
        upsert_auth_session(
            token_sha256=_token_sha256(token),
            subject=subject,
            roles=role,
            created_at=now,
            expires_at=expires_at,
            last_seen_at=now,
        )
    except Exception as e:
        logger.warning("Failed to persist auth session: %s", e)


def _reraise_if_db_unavailable(exc: BaseException) -> None:
    from backend.database import DatabaseUnavailable, _wrap_db_failure

    if isinstance(exc, DatabaseUnavailable):
        raise exc
    wrapped = _wrap_db_failure(exc)
    if wrapped is not None:
        raise wrapped from exc


def _fetch_session(token: str) -> Optional[Dict[str, Any]]:
    from backend.database import DatabaseUnavailable, db_is_down, get_auth_session

    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    try:
        return get_auth_session(_token_sha256(token))
    except DatabaseUnavailable:
        raise
    except Exception as e:
        _reraise_if_db_unavailable(e)
        raise DatabaseUnavailable("database unavailable") from e


def _revoke_session(token: str) -> None:
    try:
        from backend.database import revoke_auth_session
        revoke_auth_session(_token_sha256(token), int(time.time()))
    except Exception as e:
        _reraise_if_db_unavailable(e)
        logger.debug("Failed to revoke auth session: %s", e)


def _touch_session(token: str) -> None:
    try:
        from backend.database import touch_auth_session
        now = int(time.time())
        touch_auth_session(_token_sha256(token), now, now + SESSION_TTL_SECONDS, now)
    except Exception as e:
        _reraise_if_db_unavailable(e)
        logger.debug("Failed to touch auth session: %s", e)


def generate_otp() -> str:
    """Generates a secure 6-digit OTP code and sets its expiration to 5 minutes from now."""
    code = f"{secrets.randbelow(900000) + 100000}"  # 6 digit number between 100000 and 999999
    expires_at = int(time.time()) + OTP_TTL_SECONDS

    global current_otp
    current_otp = {
        "code": code,
        "expires_at": expires_at,
    }
    try:
        from backend.database import upsert_auth_otp
        upsert_auth_otp(_otp_hash(code), expires_at)
    except Exception as e:
        logger.warning("Failed to persist OTP: %s", e)
    logger.info("Generated new OTP code. Expires in 5 minutes.")
    return code


def write_emergency_otp_file(code: str) -> bool:
    """
    Writes the active OTP to backend/data/.current_otp with restricted permissions (0600).
    Used as an emergency fallback during network/DNS isolation or Telegram API outages.
    """
    try:
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
        os.makedirs(data_dir, exist_ok=True)
        otp_file = os.path.join(data_dir, ".current_otp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        mode = 0o600
        fd = os.open(otp_file, flags, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(code.strip())
        return True
    except Exception as e:
        logger.debug(f"Failed to write emergency OTP file: {e}")
        return False


def _clear_emergency_otp_file() -> None:
    try:
        otp_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", ".current_otp")
        if os.path.exists(otp_file):
            os.remove(otp_file)
    except Exception:
        pass


def verify_otp_status(code: str) -> str:
    """Verify OTP against the hashed DB row.

    Returns:
        "ok" | "invalid" | "locked"
    """
    global current_otp
    submitted = (code or "").strip()
    candidate_hash = _otp_hash(submitted) if submitted else _otp_hash("0")
    now = int(time.time())

    try:
        from backend.database import get_auth_otp, consume_auth_otp, increment_auth_otp_failure, clear_auth_otp
        row = get_auth_otp()
    except Exception as e:
        logger.warning("Failed to load OTP state: %s", e)
        row = None
        consume_auth_otp = increment_auth_otp_failure = clear_auth_otp = None  # type: ignore

    if row:
        stored_hash = str(row.get("code_hash") or "")
        if int(row.get("expires_at") or 0) <= now:
            logger.warning("OTP verification failed: Code expired.")
            current_otp = {}
            if clear_auth_otp:
                try:
                    clear_auth_otp()
                except Exception:
                    pass
            return "invalid"
        if int(row.get("locked") or 0) or int(row.get("attempts") or 0) >= OTP_MAX_ATTEMPTS:
            logger.warning("OTP verification failed: Too many attempts.")
            current_otp = {}
            return "locked"
        if len(stored_hash) != len(candidate_hash):
            stored_hash = candidate_hash  # keep compare_digest length-safe; still fail
            hashes_ok = False
        else:
            hashes_ok = hmac.compare_digest(stored_hash, candidate_hash)
        if hashes_ok and submitted:
            consumed = False
            if consume_auth_otp:
                try:
                    consumed = consume_auth_otp(candidate_hash, now)
                except Exception:
                    consumed = False
            if consumed:
                current_otp = {}
                _clear_emergency_otp_file()
                logger.info("OTP verification successful.")
                return "ok"
            logger.warning("OTP verification failed: Code already used.")
            return "invalid"
        if increment_auth_otp_failure:
            try:
                increment_auth_otp_failure(OTP_MAX_ATTEMPTS)
            except Exception:
                pass
        logger.warning("OTP verification failed: Incorrect code.")
        return "invalid"

    # Memory fallback (tests / DB unavailable on a single worker)
    if not current_otp:
        return "invalid"
    if now > int(current_otp.get("expires_at") or 0):
        logger.warning("OTP verification failed: Code expired.")
        current_otp = {}
        return "invalid"
    stored_code = str(current_otp.get("code") or "")
    if hmac.compare_digest(stored_code.encode("utf-8"), submitted.encode("utf-8")) if len(stored_code) == len(submitted) else False:
        current_otp = {}
        _clear_emergency_otp_file()
        logger.info("OTP verification successful.")
        return "ok"
    logger.warning("OTP verification failed: Incorrect code.")
    return "invalid"


def verify_otp(code: str) -> bool:
    """Verifies if the code is correct and not expired."""
    return verify_otp_status(code) == "ok"


def _resolve_otp_identity(subject: str, email: Optional[str]) -> tuple[str, Optional[str]]:
    """Bind default OTP sign-in to the owner row when HERMES_OWNER_EMAIL is set."""
    owner_email = _owner_email_env()
    if not owner_email or subject != "local-admin":
        return subject, email
    from backend.database import get_user, get_user_by_email

    found = get_user_by_email(owner_email) or get_user(owner_email)
    if found:
        warn_if_owner_email_unmatched()
        return str(found.get("id") or owner_email), found.get("email") or owner_email
    row = ensure_user(owner_email, email=owner_email)
    note_owner_email_unmatched(owner_email)
    return str(row.get("id") or owner_email), owner_email


def create_session(
    ttl_seconds: int = SESSION_TTL_SECONDS,
    *,
    subject: str = "local-admin",
    email: Optional[str] = None,
) -> str:
    """Generates a secure session token and persists its hash."""
    subject, email = _resolve_otp_identity(subject, email)
    ensure_user(subject, email=email)
    _maybe_promote_otp_owner(subject, email)
    token = secrets.token_hex(32)
    active_sessions._mem.add(token)
    _persist_session(token, ttl_seconds=ttl_seconds, subject=subject)
    logger.info("New session created. Total active sessions: %s", len(active_sessions))
    return token


def validate_session(token: str) -> bool:
    """Checks if a session token is valid (local session or signed OIDC JWT)."""
    from backend.database import DatabaseUnavailable, db_is_down

    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    if token and token in active_sessions:
        if token not in active_sessions._mem or _fetch_session(token) is not None:
            _touch_session(token)
        return True

    # Check if token is a valid unexpired OIDC JWT token
    claims = decode_jwt_payload(token)
    if claims:
        now = int(time.time())
        exp = claims.get("exp")
        if exp is None or now < int(exp):
            return True
        logger.warning("OIDC JWT token expired.")
    return False


def authenticate_request(token: str):
    """Session/JWT check plus principal lookup. Raises DatabaseUnavailable if the DB is down."""
    from backend.database import DatabaseUnavailable, bound_lookup_timeout, db_is_down
    from backend.db_guard import auth_lookup_timeout_s

    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    with bound_lookup_timeout(auth_lookup_timeout_s()):
        if not validate_session(token):
            return False, None
        try:
            from backend.identity import principal_from_token
            return True, principal_from_token(token)
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            _reraise_if_db_unavailable(exc)
            logger.warning("principal lookup failed (%s)", type(exc).__name__)
            return False, None


def session_known_expiry(token: str) -> Optional[int]:
    """Return min(JWT exp, session expires_at) when either is known.

    JWT ``exp`` is read from the token (no DB). Session ``expires_at`` is
    the auth_sessions row when present. Used to close idle sockets without
    a per-heartbeat lookup. Role checks still use ROLE_CACHE_TTL_S (<=5s).
    """
    candidates: list[int] = []
    claims = decode_jwt_payload(token)
    if claims and claims.get("exp") is not None:
        try:
            candidates.append(int(claims["exp"]))
        except (TypeError, ValueError):
            pass
    from backend.database import DatabaseUnavailable

    try:
        row = _fetch_session(token)
    except DatabaseUnavailable:
        raise
    except Exception:
        row = None
    if row and row.get("expires_at") is not None:
        try:
            candidates.append(int(row["expires_at"]))
        except (TypeError, ValueError):
            pass
    return min(candidates) if candidates else None


def database_unavailable_response():
    """Neutral HTTP 503 for a down database. Never a role-based 403.

    Does not trip the process-wide breaker; only confirmed connectivity
    failures mark the database down so a pool or statement timeout cannot
    503 later requests.
    """
    from fastapi.responses import JSONResponse
    from backend.database import db_cooldown_s

    return JSONResponse(
        status_code=503,
        content={"detail": "database unavailable"},
        headers={"Retry-After": str(max(1, int(db_cooldown_s())))},
    )


def destroy_session(token: str):
    """Revokes a session token in the database and drops the process cache."""
    if not token:
        return
    active_sessions.remove(token)
    logger.info("Session destroyed. Total active sessions: %s", len(active_sessions))


# ═══════════════════════════════════════════════════════════════════════════════
# STAGE 13: ENTERPRISE SSO & MULTI-TENANT RBAC (OIDC / JWT)
# ═══════════════════════════════════════════════════════════════════════════════

ROLE_HIERARCHY = {
    "admin": 100,
    "editor": 50,
    "operator": 30,
    "viewer": 10,
}

ROLE_CACHE_TTL_S = 5.0
_MIGRATION_FLAG = "rbac_role_source_migrated"
_OWNER_MISMATCH_FLAG = "rbac_owner_email_unmatched"
ROLE_DENY_LIMIT = 5
ROLE_DENY_WINDOW_S = 60


def _now() -> float:
    return time.time()


_role_cache: Dict[str, tuple[float, str]] = {}
_denial_table_backend: Any = None

ACTION_MIN_ROLE = {
    "upload": "editor",
    "documents.write": "editor",
    "documents.delete": "editor",
    "obsidian.write": "editor",
    "approvals.resolve": "admin",
    "settings.env": "admin",
    "mcp.servers.write": "admin",
    "users.role": "admin",
}


@dataclass(frozen=True)
class AuthDecision:
    """Allow/deny plus the role the action required and a short reason."""

    allowed: bool
    required_role: str
    reason: str


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def decode_jwt_payload(token: str) -> Optional[Dict[str, Any]]:
    """
    Return JWT claims only after the HS256 signature matches JWT_SECRET.
    Unset secret, alg=none, or a bad signature yields None.
    """
    secret = os.environ.get("JWT_SECRET", "")
    if not secret:
        return None
    try:
        header_b64, payload_b64, sig_b64 = token.split(".")
        header = json.loads(_b64url_decode(header_b64))
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            return None
        expected = hmac.new(
            secret.encode("utf-8"),
            f"{header_b64}.{payload_b64}".encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(expected, _b64url_decode(sig_b64)):
            return None
        claims = json.loads(_b64url_decode(payload_b64))
        return claims if isinstance(claims, dict) else None
    except Exception as e:
        logger.debug(f"JWT verification failed: {e}")
        return None


def mask_email(email: str) -> str:
    """First character of the local part plus ***@domain. Never the full address."""
    raw = (email or "").strip()
    if "@" not in raw:
        return "(no email)"
    local, _, domain = raw.partition("@")
    if not local or not domain:
        return "(no email)"
    return f"{local[0]}***@{domain}"


def _owner_email_env() -> str:
    return (os.environ.get("HERMES_OWNER_EMAIL") or "").strip().lower()


def single_operator_otp() -> bool:
    """OTP sign-in is local-admin. A pinned owner or team mode is not."""
    if _owner_email_env():
        return False
    solo = (os.environ.get("HERMES_SOLO_MODE") or "").strip().lower()
    if solo in {"0", "false", "no"}:
        return False
    return True


def _invalidate_role_cache(user_id: str) -> None:
    _role_cache.pop(user_id, None)


def _role_for_subject(user_id: str) -> str:
    from backend.database import DatabaseUnavailable, db_is_down, get_user

    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    now = time.time()
    hit = _role_cache.get(user_id)
    if hit and hit[0] > now:
        return hit[1]
    try:
        user = get_user(user_id)
    except DatabaseUnavailable:
        raise
    except Exception as e:
        _reraise_if_db_unavailable(e)
        raise DatabaseUnavailable("database unavailable") from e
    role = str((user or {}).get("role") or "viewer").lower()
    if user and int(user.get("active") if user.get("active") is not None else 1) != 1:
        role = "viewer"
    if role not in ROLE_HIERARCHY:
        role = "viewer"
    _role_cache[user_id] = (now + ROLE_CACHE_TTL_S, role)
    return role


def get_user_roles(token: str) -> List[str]:
    """Return the caller's roles from the users table (not token claims).

    Live OTP sessions and JWTs re-read the DB on every miss of a <=5s cache.
    A token with a subject but no user row (and no roles claim) is viewer.
    DB failures raise rather than returning empty roles (empty roles would
    surface as a 403). Invalid unauthenticated tokens still report viewer,
    matching prior check_rbac_permission behavior.
    """
    try:
        row = _fetch_session(token)
        if row is not None:
            if not _session_row_live(row):
                return []
            return [_role_for_subject(str(row.get("subject") or "local-admin"))]
        if isinstance(token, str) and token in active_sessions._mem:
            return [_role_for_subject("local-admin")]
        claims = decode_jwt_payload(token)
        if not claims:
            return ["viewer"]
        exp = claims.get("exp")
        if exp is not None and int(time.time()) >= int(exp):
            return []
        sub = claims.get("sub")
        if not sub:
            return ["viewer"]
        return [_role_for_subject(str(sub))]
    except Exception as exc:
        _reraise_if_db_unavailable(exc)
        logger.debug("role lookup failed", exc_info=True)
        return []


def _resource_grant_min_role(user_id: str, action: str, resource: Any) -> Optional[str]:
    """Extension point for later per-resource grants (orchestrators/flows).

    Return a minimum role for (user, action, resource), or None to fall back
    to ACTION_MIN_ROLE / the role-name action. Not implemented yet — call sites
    should already pass `resource` when they have an identity so grants can
    land here without touching them.
    """
    return None


def _user_id_of(user: Any) -> str:
    if user is None:
        return ""
    if hasattr(user, "subject"):
        return str(user.subject)
    return ""


def _roles_of(user: Any) -> List[str]:
    if user is None:
        return []
    if hasattr(user, "subject"):
        return [_role_for_subject(str(user.subject))]
    if isinstance(user, str):
        return get_user_roles(user)
    return []


AUTHZ_PROVIDER_GROUP = "hermes.authz_providers"
AUTHZ_PROVIDER_ENV = "HERMES_AUTHZ_PROVIDER"

_authz_provider: Any = None


@runtime_checkable
class AuthorizationProvider(Protocol):
    """Pluggable allow/deny. Same arguments as ``authorize``."""

    def authorize(self, user: Any, action: str, resource: Any = None) -> Any:
        """Return True or AuthDecision(allowed=True) to allow; anything else denies."""
        ...


class DefaultAuthorizationProvider:
    """Built-in role hierarchy: admin 100 > editor 50 > operator 30 > viewer 10."""

    def authorize(self, user: Any, action: str, resource: Any = None) -> AuthDecision:
        action_key = (action or "").strip()
        required = ACTION_MIN_ROLE.get(action_key)
        if required is None and action_key in ROLE_HIERARCHY:
            required = action_key
        if not required:
            return AuthDecision(False, "", f"unknown action {action_key!r}")
        if resource is not None:
            granted = _resource_grant_min_role(_user_id_of(user), action_key, resource)
            if granted in ROLE_HIERARCHY:
                required = granted
        try:
            roles = _roles_of(user)
        except Exception as exc:
            from backend.database import DatabaseUnavailable
            if isinstance(exc, DatabaseUnavailable):
                raise
            return AuthDecision(False, required, "role lookup failed")
        level = max((ROLE_HIERARCHY.get(r, 0) for r in roles), default=0)
        need = ROLE_HIERARCHY.get(required, 100)
        if level >= need:
            return AuthDecision(True, required, "ok")
        return AuthDecision(False, required, f"requires {required}")


class _FailClosedProvider:
    def authorize(self, user: Any, action: str, resource: Any = None) -> bool:
        return False


def _required_role_for(action: str) -> str:
    action_key = (action or "").strip()
    required = ACTION_MIN_ROLE.get(action_key)
    if required is None and action_key in ROLE_HIERARCHY:
        required = action_key
    return required or ""


def _coerce_auth_decision(result: Any, action: str) -> AuthDecision:
    required = _required_role_for(action)
    if result is True:
        return AuthDecision(True, required, "ok")
    if isinstance(result, AuthDecision) and result.allowed is True:
        return result
    if isinstance(result, AuthDecision):
        return result
    return AuthDecision(False, required, "denied")


def init_authz_provider() -> None:
    """Load HERMES_AUTHZ_PROVIDER from hermes.authz_providers, or the default.

    A configured name that is missing or fails to import/instantiate is
    fail-closed: every later authorize() denies. No fallback to default.
    """
    global _authz_provider
    name = (os.environ.get(AUTHZ_PROVIDER_ENV) or "").strip()
    if not name:
        _authz_provider = DefaultAuthorizationProvider()
        return
    try:
        from importlib.metadata import entry_points

        selected = entry_points(group=AUTHZ_PROVIDER_GROUP)
        match = next((ep for ep in selected if getattr(ep, "name", None) == name), None)
        if match is None:
            raise LookupError(name)
        loaded = match.load()
        provider = loaded() if isinstance(loaded, type) else loaded
        if not hasattr(provider, "authorize"):
            raise TypeError("provider has no authorize")
        _authz_provider = provider
    except Exception:
        logger.error(
            "HERMES_AUTHZ_PROVIDER=%s failed to load; authorize() is fail-closed",
            name,
        )
        _authz_provider = _FailClosedProvider()


def _get_authz_provider() -> Any:
    if _authz_provider is None:
        init_authz_provider()
    return _authz_provider


def authorize(user: Any, action: str, resource: Any = None) -> AuthDecision:
    """Single authorization point for RBAC decisions.

    Delegates to the configured AuthorizationProvider (default: built-in
    role hierarchy). Only an explicit allow (True or AuthDecision.allowed
    is True) is allow; anything else is deny.

    Parameters:
        user: A ``Principal``, a session/JWT token string, or None.
        action: A key in ACTION_MIN_ROLE, or a role name (admin/editor/
            operator/viewer) so check_rbac_permission can delegate unchanged.
        resource: Optional target (orchestrator id, flow id, …). Reserved for
            later per-resource grants; ignored until _resource_grant_min_role
            is implemented. Pass it from call sites that know the resource so
            those grants can be added without touching them.

    Returns:
        AuthDecision with allowed, the minimum role the action required, and
        a short reason. Unknown actions and DB failures deny (fail-closed).
    """
    provider = _get_authz_provider()
    try:
        result = provider.authorize(user, action, resource)
    except Exception as exc:
        from backend.database import DatabaseUnavailable
        if isinstance(exc, DatabaseUnavailable):
            raise
        logger.error(
            "authorization provider raised %s during authorize action=%s",
            type(exc).__name__,
            action or "",
        )
        return AuthDecision(False, _required_role_for(action), "provider error")
    return _coerce_auth_decision(result, action)


def check_rbac_permission(token: str, required_role: str = "viewer") -> bool:
    """
    Validates if the user holding `token` has at least `required_role` level permissions.
    Role Hierarchy: admin (100) > editor (50) > operator (30) > viewer (10).
    Thin wrapper around authorize(); signature unchanged for other branches.
    DB unavailability is raised rather than returned as a role deny.
    """
    from backend.database import DatabaseUnavailable, db_is_down

    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    allowed = authorize(token, required_role).allowed
    if db_is_down():
        raise DatabaseUnavailable("database unavailable")
    return allowed


def _require_rbac_role(request: Any, role: str, detail: str) -> None:
    """Thin wrapper for HTTP handlers. Signature matches other open branches."""
    from fastapi import HTTPException

    auth_header = request.headers.get("Authorization") or ""
    token = auth_header.split(" ", 1)[1].strip() if auth_header.startswith("Bearer ") else ""
    if not check_rbac_permission(token, role):
        raise HTTPException(status_code=403, detail=detail)


def ensure_user(
    user_id: str,
    role: Optional[str] = None,
    email: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a users row if missing. When ``role`` is set, write that role."""
    from backend.database import get_user, upsert_user

    now = int(time.time())
    existing = get_user(user_id)
    if existing is None:
        upsert_user(
            user_id,
            email=(email or "").strip() or None,
            role=role if role in ROLE_HIERARCHY else "viewer",
            created_at=now,
        )
        _invalidate_role_cache(user_id)
        row = get_user(user_id)
        return row or {"id": user_id, "email": email, "role": role or "viewer", "created_at": now}
    updates: Dict[str, Any] = {}
    if email and not existing.get("email"):
        updates["email"] = email.strip()
    if role in ROLE_HIERARCHY and role != existing.get("role"):
        updates["role"] = role
    if updates.get("role") and updates["role"] != "admin" and existing.get("role") == "admin":
        from backend.database import set_user_role as db_set_user_role

        if not db_set_user_role(user_id, str(updates["role"])):
            updates.pop("role", None)
    if updates:
        upsert_user(
            user_id,
            email=updates.get("email", existing.get("email")),
            role=updates.get("role", existing.get("role")),
            created_at=int(existing.get("created_at") or now),
        )
        _invalidate_role_cache(user_id)
        existing = get_user(user_id) or existing
    return existing


def _maybe_promote_otp_owner(subject: str, email: Optional[str]) -> None:
    """First OTP identity becomes admin when no owner email is configured."""
    if _owner_email_env():
        return
    from backend.database import list_users, set_user_role as db_set_user_role

    users = list_users()
    if any(
        u.get("role") == "admin" and int(u.get("active") if u.get("active") is not None else 1) == 1
        for u in users
    ):
        return
    db_set_user_role(subject, "admin")
    _invalidate_role_cache(subject)


def _cli_operator() -> str:
    try:
        import getpass
        return getpass.getuser() or ""
    except Exception:
        return ""


def _actor_label(actor: str) -> str:
    if actor == "cli":
        op = _cli_operator()
        return f"cli:{op}" if op else "cli"
    return actor


def _audit_id(value: str) -> str:
    """Same representation as decision_log.chain_subject. users.id is unchanged."""
    from backend.decision_log import chain_subject

    return chain_subject(value)


def _migration_already_logged(user_id: str, old_role: str, new_role: str) -> bool:
    from backend.database import _execute

    needle = f"user={_audit_id(user_id)} {old_role}->{new_role}"
    rows = _execute(
        "SELECT reason FROM approval_decisions WHERE event = ? AND action_name = ?",
        ("ROLE_CHANGED", "rbac.migrate"),
    )
    return any(needle in str(r[0] or "") for r in rows)


def _audit_role_change(
    actor: str,
    target_id: str,
    old_role: str,
    new_role: str,
    *,
    denied: bool = False,
    migration: bool = False,
    owner_selection: Optional[str] = None,
    straggler: bool = False,
) -> None:
    from backend.decision_log import append as dl_append

    event = "ROLE_CHANGE_DENIED" if denied else "ROLE_CHANGED"
    action_name = "rbac.migrate" if migration else "rbac.set_role"
    logged_target = _audit_id(target_id)
    logged_actor = _audit_id(_actor_label(actor))
    payload: Dict[str, Any] = {
        "user_id": logged_target,
        "old_role": old_role,
        "new_role": new_role,
    }
    if straggler:
        event = "USER_CREATED"
        action_name = "rbac.straggler"
        reason = f"straggler user={logged_target} ->viewer"
    elif migration:
        payload["reason"] = "migration"
        if owner_selection:
            payload["owner_selection"] = owner_selection
        reason = f"migration user={logged_target} {old_role}->{new_role} via={owner_selection or 'earliest_user'}"
    elif denied:
        reason = f"denied user={logged_target} {old_role}->{new_role}"
    else:
        reason = f"user={logged_target} {old_role}->{new_role}"
    dl_append(
        event,
        request_id=0,
        actor=logged_actor,
        action_name=action_name,
        payload=payload,
        bundle_hash=None,
        reason=reason,
        auth_method="system" if actor == "system" else "otp",
        actor_roles=["admin"] if not denied else [],
    )


class LastAdminError(Exception):
    """Refusing to remove the last active admin."""

    def __init__(self, retry_after: Optional[int] = None):
        super().__init__("At least one active admin must remain")
        self.retry_after = retry_after


def set_role(user_id: str, new_role: str, actor: str = "cli") -> Dict[str, Any]:
    """Set a user's role and append a ROLE_CHANGED audit event."""
    if new_role not in ROLE_HIERARCHY:
        raise ValueError(f"invalid role {new_role!r}")
    from backend.database import get_user, set_user_role as db_set_user_role

    row = get_user(user_id) or ensure_user(user_id)
    old = str(row.get("role") or "viewer")
    if not db_set_user_role(user_id, new_role):
        current = get_user(user_id) or {}
        active = current.get("active")
        still_admin = (
            str(current.get("role") or "") == "admin"
            and int(1 if active is None else active) == 1
        )
        if still_admin and new_role != "admin":
            retry = record_denied_role_change(actor, user_id, new_role, kind="last_admin")
            raise LastAdminError(retry)
        if str(current.get("role") or "") != new_role:
            raise ValueError("user not found")
    _invalidate_role_cache(user_id)
    _audit_role_change(actor, user_id, old, new_role, denied=False)
    updated = get_user(user_id) or {**row, "role": new_role}
    return updated


def _ensure_denial_table() -> None:
    global _denial_table_backend
    from backend.database import _execute, _get_backend

    backend = _get_backend()
    if _denial_table_backend is backend:
        return
    _execute(
        """
        CREATE TABLE IF NOT EXISTS role_change_denials (
            kind TEXT NOT NULL,
            actor TEXT NOT NULL,
            target TEXT NOT NULL,
            window_start INTEGER NOT NULL,
            count INTEGER NOT NULL,
            flushed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (kind, actor, target, window_start)
        )
        """
    )
    _denial_table_backend = backend


def _bump_denial(kind: str, actor: str, target: str, window: int) -> int:
    from backend.database import _execute

    _ensure_denial_table()
    _execute(
        """
        INSERT INTO role_change_denials (kind, actor, target, window_start, count, flushed)
        VALUES (?, ?, ?, ?, 1, 0)
        ON CONFLICT(kind, actor, target, window_start)
        DO UPDATE SET count = role_change_denials.count + 1
        """,
        (kind, actor, target, window),
    )
    rows = _execute(
        """
        SELECT count FROM role_change_denials
        WHERE kind = ? AND actor = ? AND target = ? AND window_start = ?
        """,
        (kind, actor, target, window),
    )
    return int(rows[0][0]) if rows else 1


def _denial_exists(kind: str, actor: str, target: str, window: int) -> bool:
    from backend.database import _execute

    rows = _execute(
        """
        SELECT 1 FROM role_change_denials
        WHERE kind = ? AND actor = ? AND target = ? AND window_start = ?
        """,
        (kind, actor, target, window),
    )
    return bool(rows)


def _append_denial_aggregate(kind: str, actor: str, target: str, count: int) -> None:
    from backend.decision_log import append as dl_append

    if kind == "last_admin":
        reason = f"denied last_admin user={target} count={count}"
    else:
        reason = f"denied user={target} count={count}"
    dl_append(
        "ROLE_CHANGE_DENIED",
        request_id=0,
        actor=actor,
        action_name="rbac.set_role",
        payload={"user_id": target, "count": int(count), "kind": kind},
        bundle_hash=None,
        reason=reason,
        auth_method="otp",
        actor_roles=[],
    )


def flush_denied_role_change_audits() -> None:
    """Append one chain row per denied (actor, target) window that has closed."""
    from backend.database import _execute, _rowcount

    _ensure_denial_table()
    now = int(_now())
    cutoff = now - (now % ROLE_DENY_WINDOW_S)
    rows = _execute(
        """
        SELECT kind, actor, target, window_start, count
        FROM role_change_denials
        WHERE flushed = 0 AND window_start < ?
          AND actor != '*' AND target != '*'
        """,
        (cutoff,),
    )
    for kind, actor, target, window_start, count in rows:
        _append_denial_aggregate(str(kind), str(actor), str(target), int(count))
        _rowcount(
            """
            UPDATE role_change_denials SET flushed = 1
            WHERE kind = ? AND actor = ? AND target = ? AND window_start = ? AND flushed = 0
            """,
            (kind, actor, target, window_start),
        )
    _execute(
        """
        UPDATE role_change_denials SET flushed = 1
        WHERE flushed = 0 AND window_start < ? AND (actor = '*' OR target = '*')
        """,
        (cutoff,),
    )


def record_denied_role_change(
    actor: str,
    user_id: str,
    new_role: str,
    kind: str = "forbidden",
) -> Optional[int]:
    """Count a denied role change. Returns Retry-After seconds when limited.

    The hash chain gets one aggregate row per (actor, target) window, not one
    row per attempt. ``new_role`` is unused; the chain stores ids and a count.
    """
    del new_role
    flush_denied_role_change_audits()
    actor_id = _audit_id(_actor_label(actor))
    target_id = _audit_id(user_id)
    now = int(_now())
    window = now - (now % ROLE_DENY_WINDOW_S)
    actor_n = _bump_denial(kind, actor_id, "*", window)
    over = actor_n > ROLE_DENY_LIMIT
    if not over:
        target_n = _bump_denial(kind, "*", target_id, window)
        over = target_n > ROLE_DENY_LIMIT
    if over:
        if _denial_exists(kind, actor_id, target_id, window):
            _bump_denial(kind, actor_id, target_id, window)
    else:
        pair_n = _bump_denial(kind, actor_id, target_id, window)
        over = pair_n > ROLE_DENY_LIMIT
    if over:
        return max(1, window + ROLE_DENY_WINDOW_S - now)
    return None


def _warn_owner_mismatch(masked: str) -> None:
    logger.warning(
        "HERMES_OWNER_EMAIL matches no user; a new user would be created as viewer (%s). "
        "Fix HERMES_OWNER_EMAIL before relying on an admin owner.",
        masked,
    )


def warn_if_owner_email_unmatched() -> None:
    """Repeat the mismatch warning on later startups and logins. No new audit row."""
    if not _owner_email_env():
        return
    from backend.database import get_setting

    masked = get_setting(_OWNER_MISMATCH_FLAG) or ""
    if not masked:
        return
    from backend.database import get_user_by_email

    found = get_user_by_email(_owner_email_env())
    if (
        found
        and found.get("role") == "admin"
        and int(found.get("active") if found.get("active") is not None else 1) == 1
    ):
        return
    _warn_owner_mismatch(masked)


def note_owner_email_unmatched(email: str) -> None:
    """Loud warning plus one audit row. The row stores the masked address only."""
    masked = mask_email(email)
    _warn_owner_mismatch(masked)
    from backend.database import get_setting, set_setting

    if get_setting(_OWNER_MISMATCH_FLAG):
        return
    from backend.decision_log import append as dl_append

    dl_append(
        "OWNER_EMAIL_MISMATCH",
        request_id=0,
        actor="system",
        action_name="rbac.owner",
        payload={"email": masked},
        bundle_hash=None,
        reason=f"owner email unmatched {masked}",
        auth_method="system",
        actor_roles=[],
    )
    set_setting(_OWNER_MISMATCH_FLAG, masked)


def warn_if_owner_unpinned() -> None:
    """On every startup, warn when owner was chosen by earliest-user fallback."""
    if _owner_email_env():
        return
    from backend.database import list_users

    users = list_users()
    if not users:
        return
    admins = [u for u in users if u.get("role") == "admin"]
    pool = admins or users
    from backend.decision_log import chain_subject

    owner = min(pool, key=lambda u: (int(u.get("created_at") or 0), str(u.get("id") or "")))
    logger.warning(
        "HERMES_OWNER_EMAIL is not set; owner is user_id=%s email=%s. "
        "Set HERMES_OWNER_EMAIL to pin the instance owner.",
        chain_subject(str(owner.get("id") or "")),
        mask_email(str(owner.get("email") or "")),
    )


def migrate_user_roles() -> None:
    """Idempotent: users.role default viewer; owner admin; others viewer once.

    Owner is HERMES_OWNER_EMAIL if set, else the earliest-created user.
    Re-runs do not demote users promoted after the upgrade and do not
    duplicate migration audit rows. Logs user ids only (no emails).
    """
    from backend.database import (
        ensure_users_schema,
        get_setting,
        get_user,
        get_user_by_email,
        list_auth_session_subjects,
        list_users,
        set_setting,
        set_user_role as db_set_user_role,
        upsert_user,
    )

    ensure_users_schema()
    now = int(time.time())
    from backend.decision_log import chain_subject

    already = get_setting(_MIGRATION_FLAG) == "1"
    seed_role = "viewer" if already else "admin"
    for subject, created_at in list_auth_session_subjects():
        if get_user(subject) is None:
            # ponytail: first migration only treats missing session subjects as implicit admin
            upsert_user(subject, email=None, role=seed_role, created_at=int(created_at or now))
            logger.info(
                "rbac migrate: created user_id=%s from auth_sessions",
                chain_subject(str(subject)),
            )
            if already and seed_role == "viewer":
                _audit_role_change("system", str(subject), "viewer", "viewer", straggler=True)

    users = list_users()
    owner_email = _owner_email_env()
    method = "env" if owner_email else "earliest_user"
    owner_id = None
    created_unmatched_owner = False
    if owner_email:
        found = get_user_by_email(owner_email)
        if found is None:
            found = ensure_user(owner_email, role="viewer", email=owner_email)
            created_unmatched_owner = True
        owner_id = found.get("id")
        method = "env"
    elif users:
        owner = min(users, key=lambda u: (int(u.get("created_at") or 0), str(u.get("id") or "")))
        owner_id = owner.get("id")

    if already:
        if created_unmatched_owner and owner_email:
            note_owner_email_unmatched(owner_email)
        else:
            warn_if_owner_email_unmatched()
        warn_if_owner_unpinned()
        flush_denied_role_change_audits()
        return

    if owner_id:
        owner_key = str(owner_id)
        # Promote first so later demotions still leave this admin in place.
        for user in list_users():
            uid = str(user.get("id") or "")
            if uid != owner_key:
                continue
            old = str(user.get("role") or "viewer")
            if old == "admin":
                break
            db_set_user_role(uid, "admin")
            _invalidate_role_cache(uid)
            logger.info(
                "rbac migrate: user_id=%s %s -> %s",
                chain_subject(uid),
                old,
                "admin",
            )
            _audit_role_change(
                "system",
                uid,
                old,
                "admin",
                migration=True,
                owner_selection=method,
            )
            break
        for user in list_users():
            uid = str(user.get("id") or "")
            if uid == owner_key:
                continue
            old = str(user.get("role") or "viewer")
            if old == "viewer":
                continue
            if not db_set_user_role(uid, "viewer"):
                logger.warning(
                    "rbac migrate: kept user_id=%s role=%s",
                    chain_subject(uid),
                    old,
                )
                continue
            _invalidate_role_cache(uid)
            logger.info(
                "rbac migrate: user_id=%s %s -> %s",
                chain_subject(uid),
                old,
                "viewer",
            )
            _audit_role_change(
                "system",
                uid,
                old,
                "viewer",
                migration=True,
                owner_selection=method,
            )
        set_setting(_MIGRATION_FLAG, "1")
    warn_if_owner_unpinned()
    warn_if_owner_email_unmatched()
    flush_denied_role_change_audits()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.auth")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("set-role", help="Set a user's RBAC role (local operator).")
    p.add_argument("user_id")
    p.add_argument("role", choices=sorted(ROLE_HIERARCHY))
    args = parser.parse_args(argv)
    if args.cmd != "set-role":
        parser.print_help()
        return 2
    from backend.database import init_db

    init_db()
    try:
        row = set_role(args.user_id, args.role, actor="cli")
    except LastAdminError as exc:
        import sys
        print(str(exc), file=sys.stderr)
        return 1
    print(f"user_id={row.get('id')} role={row.get('role')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

