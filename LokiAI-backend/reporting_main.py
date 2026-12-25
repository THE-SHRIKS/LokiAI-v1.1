"""LokiAI backend entry point with SylvieAI reporting and telemetry enabled.

Start the existing application with ``uvicorn reporting_main:app``. The
application, authentication, database lifecycle, middleware, and existing API
routes remain owned by :mod:`main`; this module installs reporting routes,
adapts main's authenticated user id for the reporting identity contract, and
installs background telemetry for the selected API routes.
"""

from typing import Any

from fastapi import Depends, HTTPException

import main
from sylvie_reporting import create_reporting_router
from sylvie_telemetry import install_sylvie_telemetry


app = main.app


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

__all__ = ["app"]
