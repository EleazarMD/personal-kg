"""Authentication for PIC endpoints.

Static-key auth (X-PIC-Read-Key / X-PIC-Admin-Key) plus an optional JIT
(zero-tolerance) grant check against the approval-service for write operations.

Reads use the static key only. Writes (POST/PUT/PATCH/DELETE) require the admin
key and -- when the caller presents a JIT grant id via the X-JIT-Grant-Id
header -- the approval-service is consulted to confirm the grant is still
active (status == 'approved' and not expired).

Graceful degradation: if the approval-service is unreachable (connection error,
timeout, or 5xx) the JIT check is SKIPPED and the request is allowed on the
strength of the static admin key alone -- the approval infrastructure must not
become a hard dependency that blocks every write when it is down. Only a grant
that is presented but definitively invalid/expired/not-found causes a write to
be rejected.

Set JIT_REQUIRE_GRANT=true to enforce that *every* write present a valid grant
(full zero-tolerance). With the default (false) writes without a grant header
continue to work, but any grant that IS presented must be valid/active.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import Request, HTTPException

from config import get_settings

# Unified user-token verification. Loads unified_token.py by file path so the
# CIG directory is never added to sys.path — importing pic_auth happens early
# in api.py's import chain and a prepended CIG path would shadow this
# package's own `api`/`events` modules.
try:
    import importlib.util as _ilu
    _ut_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "cig", "unified_token.py")
    )
    import sys as _sys
    _spec = _ilu.spec_from_file_location("unified_token", _ut_path)
    _mod = _ilu.module_from_spec(_spec)
    _sys.modules["unified_token"] = _mod  # register before exec: @dataclass looks up sys.modules[__module__]
    _spec.loader.exec_module(_mod)
    _verify_unified = _mod.verify_token
    _UNIFIED_AVAILABLE = True
except Exception:
    _UNIFIED_AVAILABLE = False

logger = logging.getLogger("pic_auth")

settings = get_settings()

# HTTP methods that mutate state -> require the admin key (+ JIT grant check).
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Header a caller uses to present an active JIT grant (an approval-service
# approval id whose status is 'approved').
JIT_GRANT_HEADER = "X-JIT-Grant-Id"


def _nextauth_secret() -> str:
    """Resolve the unified-token signing secret: env, then Infisical /shared."""
    s = os.environ.get("NEXTAUTH_SECRET", "")
    if s:
        return s
    try:
        import sys as _s
        _inf = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "infisical")
        )
        _added = os.path.isdir(_inf) and _inf not in _s.path
        if _added:
            _s.path.insert(0, _inf)
        try:
            from infisical_client import get_shared_secret
        finally:
            if _added:
                _s.path.remove(_inf)
        return get_shared_secret("NEXTAUTH_SECRET") or ""
    except Exception:
        return ""


def _verify_unified_bearer(request: Request) -> Optional[str]:
    """Verify a unified user JWT from the Authorization header.

    Returns the token's user_id when the signature is valid, else None.
    Identity derived here is authoritative — handlers resolve user_id from
    the same token, so a forged X-User-Id cannot redirect access.
    """
    if not _UNIFIED_AVAILABLE:
        return None
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    secret = _nextauth_secret()
    if not secret:
        return None
    try:
        ctx = _verify_unified(
            auth[len("Bearer "):],
            secret=secret,
            revocation_checker=_make_jti_checker(),
        )
        return ctx.userId if ctx else None
    except Exception:
        return None


def _make_jti_checker():
    """JTI revocation checker against the revoked_tokens table (same as pic_routes)."""
    try:
        import psycopg2
        _dsn = os.environ.get("DATABASE_URL", "postgresql://eleazar@localhost/ecosystem_unified")

        def _check(jti: str) -> bool:
            try:
                conn = psycopg2.connect(_dsn)
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1 FROM revoked_tokens WHERE jti = %s LIMIT 1", (jti,))
                        return cur.fetchone() is not None
                finally:
                    conn.close()
            except Exception:
                return False

        return _check
    except ImportError:
        return None


async def _check_jit_grant(request: Request) -> str:
    """Consult the approval-service for an active JIT grant on a write.

    Returns one of:
      * "passed"  - a grant id was presented and verified active (approved, not
                    expired); the write is allowed.
      * "failed"  - a grant id was presented but is not active / not found, OR
                    no grant was presented while JIT_REQUIRE_GRANT is enabled;
                    the write is rejected.
      * "skipped" - the check could not be performed (no grant presented while
                    enforcement is disabled, or the approval-service was
                    unreachable / returned an error); the write is allowed.
    """
    grant_id = request.headers.get(JIT_GRANT_HEADER)

    # No grant presented.
    if not grant_id:
        if settings.jit_require_grant:
            logger.info(
                "JIT check failed: no %s header presented (JIT_REQUIRE_GRANT enabled)",
                JIT_GRANT_HEADER,
            )
            return "failed"
        logger.info(
            "JIT check skipped: no %s header presented (JIT_REQUIRE_GRANT disabled)",
            JIT_GRANT_HEADER,
        )
        return "skipped"

    base_url = (settings.approval_service_url or "").rstrip("/")
    url = f"{base_url}/api/approvals/{grant_id}"
    headers = {"X-API-Key": settings.approval_api_key}

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(url, headers=headers)
    except Exception as exc:  # network / connection / timeout errors
        logger.warning("JIT check skipped: approval-service unreachable (%s)", exc)
        return "skipped"

    # Service-side failures are treated as "unreachable" -> degrade gracefully.
    if resp.status_code >= 500:
        logger.warning(
            "JIT check skipped: approval-service returned HTTP %s", resp.status_code
        )
        return "skipped"

    if resp.status_code == 404:
        logger.info("JIT check failed: grant %s not found", grant_id)
        return "failed"

    if resp.status_code != 200:
        # Unexpected non-success (e.g. 401 from misconfigured key): don't
        # hard-block writes, but surface it so it can be fixed.
        logger.warning(
            "JIT check skipped: approval-service returned HTTP %s for grant %s",
            resp.status_code,
            grant_id,
        )
        return "skipped"

    try:
        body = resp.json()
        approval = body.get("approval", body) if isinstance(body, dict) else {}
        status = approval.get("status")
        expires_at = approval.get("expires_at")
    except Exception as exc:
        logger.warning(
            "JIT check skipped: could not parse approval-service response (%s)", exc
        )
        return "skipped"

    expired = False
    if expires_at:
        try:
            exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            expired = exp < datetime.now(timezone.utc)
        except Exception:
            # Unparseable expiry -> don't assume expired.
            expired = False

    if status == "approved" and not expired:
        logger.info("JIT check passed: grant %s is active (status=approved)", grant_id)
        return "passed"

    logger.info(
        "JIT check failed: grant %s is not active (status=%s, expired=%s)",
        grant_id,
        status,
        expired,
    )
    return "failed"


async def verify_pic_auth(request: Request):
    """Verify PIC authentication headers.

    All protected endpoints require a static X-PIC-Read-Key or X-PIC-Admin-Key.
    Write operations additionally require the admin key, and then perform an
    optional JIT grant check against the approval-service (see
    _check_jit_grant).
    """
    if request.url.path == "/health":
        return

    # Protect both the legacy /api/pic namespace and the current /api/pcg one.
    # Same keys (X-PIC-Read-Key / X-PIC-Admin-Key) -- see AGENTIFICATION_PLAN.md.
    if not (
        request.url.path.startswith("/api/pic")
        or request.url.path.startswith("/api/pcg")
    ):
        return

    # --- Verified user-token path ---
    # A unified JWT (issued by auth-service/mobile-login) authenticates the
    # caller without the static PIC keys. The resolved user is bound to the
    # token subject inside pic_routes._resolve_user_id, so every read and
    # write is scoped to the token's own user — X-User-Id cannot redirect
    # it, and the admin key never needs to ship in the iOS app.
    unified_user = _verify_unified_bearer(request)
    if unified_user:
        request.state.unified_user_id = unified_user
        return

    auth_header = request.headers.get("X-PIC-Read-Key") or request.headers.get("X-PIC-Admin-Key")

    if not auth_header:
        raise HTTPException(
            status_code=401,
            detail="Missing PIC authentication header (X-PIC-Read-Key or X-PIC-Admin-Key)"
        )

    if auth_header not in [settings.pic_read_key, settings.pic_admin_key]:
        raise HTTPException(
            status_code=403,
            detail="Invalid PIC authentication key"
        )

    if request.method in WRITE_METHODS:
        if auth_header != settings.pic_admin_key:
            raise HTTPException(
                status_code=403,
                detail="Admin key required for write operations"
            )

        # --- JIT / zero-tolerance integration ---
        # After the static admin key check passes, consult the approval-service
        # to verify the caller has an active JIT grant (when one is presented).
        # Graceful degradation: an unreachable approval-service never blocks
        # writes -- only a presented-but-invalid grant does.
        jit_result = await _check_jit_grant(request)
        if jit_result == "failed":
            raise HTTPException(
                status_code=403,
                detail="JIT grant check failed: no active approval-service grant for this write operation"
            )
