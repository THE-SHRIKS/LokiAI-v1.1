"""LokiAI backend entry point with SylvieAI reporting and telemetry enabled.

Start the existing application with ``uvicorn reporting_main:app``. The
application, authentication, database lifecycle, middleware, and existing API
routes remain owned by :mod:`main`; this module installs reporting routes,
adapts main's authenticated user id for the reporting identity contract,
installs background telemetry for the selected API routes, and installs the
optional signed dashboard page-session verification hook.
"""

from typing import Any, Optional

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

import main
from sylvie_page_session import PageSessionIdentity, install_page_session_attestation
from sylvie_reporting import _authenticated_signing_parts, create_reporting_router
from sylvie_telemetry import install_sylvie_telemetry


app = main.app
_page_session_security = HTTPBearer(auto_error=False)


def _page_session_hmac_secret() -> Optional[str]:
    """Resolve the JWT secret only for a request-triggered attestation."""
    secret = getattr(main, "JWT_SECRET_KEY", None)
    if not isinstance(secret, str) or not secret:
        return None
    return secret


def _normalize_reporting_user(user: Any) -> Any:
    """Adapt main's plain string user id without changing other user shapes."""
    if not isinstance(user, str):
        return user
    if not user.strip():
        raise HTTPException(
            status_code=401,
            detail="The authenticated user has no stable id.",
        )
    return {
        "id": user,
        "user_id": user,
        "sub": user,
    }


async def reporting_current_user(
    user: Any = Depends(main.get_current_user),
) -> Any:
    """Provide the reporting router with main's authenticated user identity."""
    return _normalize_reporting_user(user)


async def page_session_current_identity(
    user: Any = Depends(main.get_current_user),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(
        _page_session_security
    ),
) -> Optional[PageSessionIdentity]:
    """Derive page-session identity from login and its validated access JWT.

    The browser supplies no session, account, role, route, or origin claims.
    Authentication remains owned by main; a missing or unusable ``jti`` only
    disables the optional attestation.
    """
    normalized_user = _normalize_reporting_user(user)
    user_id, account_id, role = _authenticated_signing_parts(normalized_user)

    if credentials is None or not credentials.credentials:
        return None

    jwt_secret = getattr(main, "JWT_SECRET_KEY", None)
    algorithm = getattr(main, "ALGORITHM", None)
    if not isinstance(jwt_secret, str) or not jwt_secret:
        return None
    if not isinstance(algorithm, str) or not algorithm:
        return None

    try:
        payload = jwt.decode(
            credentials.credentials,
            jwt_secret,
            algorithms=[algorithm],
        )
    except Exception:
        # Attestation is fail-open and must never alter normal authentication.
        return None

    if not isinstance(payload, dict) or payload.get("sub") != user_id:
        return None

    session_id = payload.get("jti")
    if not isinstance(session_id, str) or not session_id.strip():
        return None

    return PageSessionIdentity(
        user_id=user_id,
        session_id=session_id,
        account_id=account_id,
        role=role,
    )


def reporting_database() -> Any:
    """Return main's startup-managed database pool without creating another.

    Resolve the pool lazily so importing this module performs no database work
    and so the dependency observes the pool initialized by main's startup hook.
    """
    pool = getattr(main, "db_pool", None)
    if pool is None:
        pool = getattr(main, "pool", None)
    if pool is None:
        pool = getattr(app.state, "db_pool", None)
    if pool is None:
        pool = getattr(app.state, "pool", None)
    if pool is None:
        raise RuntimeError("LokiAI's database pool has not been initialized")
    return pool


def _install_reporting_router() -> None:
    """Install the reporting routes once, including across module reloads."""
    if getattr(app.state, "sylvie_reporting_router_installed", False):
        return

    router = create_reporting_router(reporting_current_user, reporting_database)
    app.include_router(router)
    app.state.sylvie_reporting_router_installed = True


_install_reporting_router()
install_sylvie_telemetry(app)
install_page_session_attestation(
    app,
    page_session_current_identity,
    _page_session_hmac_secret,
)

__all__ = ["app"]
