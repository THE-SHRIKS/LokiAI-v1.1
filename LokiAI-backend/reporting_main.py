"""LokiAI backend entry point with SylvieAI in-app reporting enabled.

Start the existing application with ``uvicorn reporting_main:app``. This module
only adds the reporting router; authentication, middleware, CORS, startup
behaviour, and all existing API routes continue to come from ``main``.
"""

from main import app, get_current_user, get_db_connection
from sylvie_reporting import create_reporting_router


def _install_reporting_router() -> None:
    """Install the reporting routes once, including across test re-imports."""
    if getattr(app.state, "sylvie_reporting_router_installed", False):
        return

    app.include_router(
        create_reporting_router(get_current_user, get_db_connection)
    )
    app.state.sylvie_reporting_router_installed = True


_install_reporting_router()

__all__ = ["app"]
