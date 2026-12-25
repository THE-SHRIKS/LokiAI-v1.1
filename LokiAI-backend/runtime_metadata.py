"""Public running-build metadata and SylvieAI ownership verification.

Both endpoints are deliberately independent of LokiAI authentication. They
expose only deploy-provided build identity and explicitly configured ownership
challenges; incomplete or invalid build configuration is never replaced with
guessed values.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Mapping, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse


_COMMIT_ENVIRONMENT_NAMES = (
    "LOKIAI_BUILD_SHA",
    "RENDER_GIT_COMMIT",
    "VERCEL_GIT_COMMIT_SHA",
    "GITHUB_SHA",
)
_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_ENVIRONMENT_LENGTH = 128
_MAX_BUILT_AT_LENGTH = 128
_NO_STORE_HEADERS = {"cache-control": "no-store"}


def _normalized_commit(environ: Mapping[str, str]) -> Optional[str]:
    """Return the first configured commit, or None when it is invalid."""
    for name in _COMMIT_ENVIRONMENT_NAMES:
        configured = environ.get(name)
        if configured is None:
            continue
        if not isinstance(configured, str):
            return None
        if not configured.strip():
            continue

        # An explicitly configured but malformed higher-priority value must
        # not silently select a different build identity from another source.
        candidate = configured.strip().lower()
        if _SHA_RE.fullmatch(candidate) is None:
            return None
        return candidate
    return None


def _configured_environment(environ: Mapping[str, str]) -> Optional[str]:
    configured = environ.get("SYLVIE_ENVIRONMENT")
    if not isinstance(configured, str):
        return None
    if configured != configured.strip():
        return None
    if (
        not configured
        or len(configured) > _MAX_ENVIRONMENT_LENGTH
        or _CONTROL_RE.search(configured)
    ):
        return None
    return configured


def _configured_build_time(environ: Mapping[str, str]) -> Optional[str]:
    """Validate the optional timestamp while preserving its ISO-8601 form."""
    configured = environ.get("LOKIAI_BUILD_TIMESTAMP")
    if configured is None:
        return None
    if not isinstance(configured, str):
        return None

    candidate = configured.strip()
    if not candidate:
        return None
    if len(candidate) > _MAX_BUILT_AT_LENGTH or _CONTROL_RE.search(candidate):
        return None

    # datetime.fromisoformat accepts ISO-8601 offsets. Convert the UTC Z
    # designator explicitly for compatibility with older supported Python
    # versions, without changing the value returned to the caller.
    parseable = candidate
    if candidate.endswith(("Z", "z")):
        parseable = f"{candidate[:-1]}+00:00"
    try:
        datetime.fromisoformat(parseable)
    except ValueError:
        return None
    return candidate


def _metadata_unavailable() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": "Running build metadata is unavailable"},
        headers=_NO_STORE_HEADERS,
    )


def install_runtime_metadata(
    app: FastAPI,
    environ: Optional[Mapping[str, str]] = None,
) -> None:
    """Install the public metadata routes once on a FastAPI application.

    When ``environ`` is omitted, values are read from ``os.environ`` at request
    time so deployment configuration is not captured during module import.
    A supplied mapping is useful for isolated tests and embedding.
    """
    if getattr(app.state, "lokiai_runtime_metadata_installed", False):
        return

    configuration = environ if environ is not None else os.environ

    @app.get("/version", include_in_schema=False)
    async def running_build() -> JSONResponse:
        sha = _normalized_commit(configuration)
        environment = _configured_environment(configuration)
        if sha is None or environment is None:
            return _metadata_unavailable()

        body = {"sha": sha, "environment": environment}
        built_at = _configured_build_time(configuration)
        if built_at is not None:
            body["built_at"] = built_at

        # JSONResponse uses compact JSON separators. The fixed-length SHA and
        # bounded environment/timestamp keep this successful body far below
        # SylvieAI's 8 KB limit.
        return JSONResponse(content=body, headers=_NO_STORE_HEADERS)

    @app.get(
        "/.well-known/sylvie-verification/{challenge}",
        include_in_schema=False,
    )
    async def sylvie_ownership(challenge: str) -> PlainTextResponse:
        configured = configuration.get("SYLVIE_OWNERSHIP_CHALLENGES", "")
        challenges = (
            {
                item.strip()
                for item in configured.split(",")
                if item.strip()
            }
            if isinstance(configured, str)
            else set()
        )
        if challenge not in challenges:
            # Do not reveal which challenges are configured, and never echo an
            # unlisted request path back as a successful verification.
            raise HTTPException(status_code=404, detail="Not Found")
        return PlainTextResponse(challenge, headers=_NO_STORE_HEADERS)

    app.state.lokiai_runtime_metadata_installed = True


__all__ = ["install_runtime_metadata"]
