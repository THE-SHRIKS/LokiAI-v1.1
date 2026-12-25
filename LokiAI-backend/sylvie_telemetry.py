"""Signed, best-effort HTTP telemetry for SylvieAI.

The ASGI middleware in this module only observes the small set of route
templates for which LokiAI provides server evidence. Telemetry is serialized,
signed, and delivered in bounded background tasks after the user's response;
configuration and upstream failures never affect that response.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import os
import re
import secrets
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, Mapping, Optional
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from runtime_metadata import install_runtime_metadata


TELEMETRY_PATH = "/api/ingest/telemetry"
TELEMETRY_AUDIENCE = "sylvie.telemetry.v1"
TELEMETRY_RATE_LIMIT = 120
TELEMETRY_RATE_WINDOW_SECONDS = 60.0
DEFAULT_TIMEOUT_SECONDS = 2.0
DEFAULT_MAX_BACKGROUND_TASKS = 128

_ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ENVIRONMENT_NAMES = (
    "SYLVIE_CONTROL_ORIGIN",
    "SYLVIE_WORKSPACE_ID",
    "SYLVIE_APP_ORIGIN",
    "SYLVIE_ENVIRONMENT_ID",
    "SYLVIE_TELEMETRY_KEY_ID",
    "SYLVIE_TELEMETRY_PRIVATE_KEY_PEM",
)


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _identity_string(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("identity value must be a string")
    if not value or not value.strip() or len(value) > 256:
        raise ValueError("identity value has an invalid length")
    if _CONTROL_RE.search(value):
        raise ValueError("identity value contains control characters")
    return value


def _http_origin(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise ValueError("origin has an invalid length")
    if _CONTROL_RE.search(value):
        raise ValueError("origin contains control characters")

    candidate = value.strip()
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("origin must be an absolute HTTP(S) origin")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("origin must not contain user information")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("origin must not contain a path, query, or fragment")
    # Accessing port also validates malformed and out-of-range port values.
    parsed.port
    return candidate.rstrip("/")


@dataclass(frozen=True)
class _TelemetryConfiguration:
    control_origin: str
    workspace: str
    app_origin: str
    environment: str
    key_id: str
    private_key: [secret_redacted] = field(repr=False)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _route_template(path: Any) -> Optional[str]:
    """Return an allowed route template without retaining request identifiers."""
    if path == "/devices" or path == "/deployments":
        return path
    if not isinstance(path, str) or not path.startswith("/devices/"):
        return None

    remainder = path[len("/devices/") :]
    if remainder and "/" not in remainder:
        return "/devices/:id"
    return None


class SylvieTelemetrySender:
    """Sign and send telemetry with quiet failure and bounded background work.

    Environment and key material are resolved on the first attempted delivery,
    not when the sender or application middleware is installed. ``transport``
    is an optional httpx-style test seam; production uses a lazily created
    AsyncClient with a short timeout and no retries.
    """

    def __init__(
        self,
        transport: Any = None,
        *,
        http_transport: Any = None,
        environ: Optional[Mapping[str, str]] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_background_tasks: int = DEFAULT_MAX_BACKGROUND_TASKS,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if transport is None:
            transport = http_transport
        self._transport = transport
        self._environ = environ if environ is not None else env
        self._timeout = max(0.1, float(timeout))
        self._max_background_tasks = max(1, int(max_background_tasks))
        self._clock = clock

        self._configuration_values: Any = object()
        self._configuration: Optional[_TelemetryConfiguration] = None
        self._client: Optional[httpx.AsyncClient] = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._rate_windows: Dict[str, Deque[float]] = {}
        self._rate_limit_lock = threading.Lock()

    def _read_configuration(self) -> Optional[_TelemetryConfiguration]:
        environment = self._environ if self._environ is not None else os.environ
        values = tuple(environment.get(name) for name in _ENVIRONMENT_NAMES)
        if values == self._configuration_values:
            return self._configuration

        configuration: Optional[_TelemetryConfiguration] = None
        try:
            control_origin = _http_origin(values[0])
            workspace = _identity_string(values[1])
            app_origin = _http_origin(values[2])
            environment_id = _identity_string(values[3])
            key_id = _identity_string(values[4])
            private_pem = values[5]
            if not isinstance(private_pem, str) or not private_pem.strip():
                raise ValueError("telemetry private key is missing")
            private_key = serialization.load_pem_private_key(
                private_pem.encode("utf-8"),
                password=None,
            )
            if not isinstance(private_key, Ed25519PrivateKey):
                raise ValueError("telemetry key must be Ed25519")
            configuration = _TelemetryConfiguration(
                control_origin=control_origin,
                workspace=workspace,
                app_origin=app_origin,
                environment=environment_id,
                key_id=key_id,
                private_key=private_key,
            )
        except Exception:
            # Telemetry is optional evidence. Invalid or incomplete deployment
            # configuration disables it without affecting application startup.
            configuration = None

        self._configuration_values = values
        self._configuration = configuration
        return configuration

    def _monotonic(self) -> float:
        if self._clock is not None:
            return self._clock()
        # Resolve the module function at call time so tests can advance a
        # monkeypatched clock without replacing the sender.
        return time.monotonic()

    def _claim_rate_slot(self, origin: str) -> bool:
        now = self._monotonic()
        cutoff = now - TELEMETRY_RATE_WINDOW_SECONDS
        with self._rate_limit_lock:
            window = self._rate_windows.setdefault(origin, deque())
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= TELEMETRY_RATE_LIMIT:
                return False
            window.append(now)
            return True

    def _http_client(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: Dict[str, Any] = {"timeout": self._timeout}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def _post(
        self,
        url: str,
        *,
        headers: Dict[str, str],
        body: bytes,
    ) -> Any:
        if self._transport is not None:
            request = getattr(self._transport, "request", None)
            if callable(request):
                return await _maybe_await(
                    request("POST", url, headers=headers, content=body)
                )
        return await self._http_client().request(
            "POST",
            url,
            headers=headers,
            content=body,
        )

    async def _deliver(
        self,
        event: Mapping[str, Any],
        configuration: _TelemetryConfiguration,
    ) -> bool:
        try:
            body = _canonical_json_bytes(dict(event))
            issued_at = int(time.time())
            context = {
                "workspace": configuration.workspace,
                "user": "lokiai",
                "account": "lokiai",
                "role": "service",
                "kid": configuration.key_id,
                "origin": configuration.app_origin,
                "route": event["route"],
                "purpose": "telemetry",
                "audience": TELEMETRY_AUDIENCE,
                "iat": issued_at,
                "exp": issued_at + 300,
                "nonce": secrets.token_urlsafe(24),
                "body_hash": hashlib.sha256(body).hexdigest(),
                "environment": configuration.environment,
            }
            signature = configuration.private_key.sign(_canonical_json_bytes(context))
            envelope = _base64url(
                _canonical_json_bytes(
                    {
                        "context": context,
                        "signature": _base64url(signature),
                    }
                )
            )
            response = await self._post(
                f"{configuration.control_origin}{TELEMETRY_PATH}",
                headers={
                    "content-type": "application/json",
                    "x-sylvie-telemetry": envelope,
                },
                body=body,
            )
            status_code = getattr(response, "status_code", None)
            return isinstance(status_code, int) and 200 <= status_code < 300
        except asyncio.CancelledError:
            raise
        except Exception:
            # Signing, serialization, transport, and malformed upstream
            # responses are all deliberately best-effort and silent.
            return False

    async def send(self, event: Mapping[str, Any]) -> bool:
        """Deliver one event immediately, returning whether upstream accepted it."""
        configuration = self._read_configuration()
        if configuration is None:
            return False
        if not self._claim_rate_slot(configuration.app_origin):
            return False
        return await self._deliver(event, configuration)

    async def send_event(self, event: Mapping[str, Any]) -> bool:
        return await self.send(event)

    def schedule(self, event: Mapping[str, Any]) -> Optional[asyncio.Task[Any]]:
        """Schedule delivery without awaiting network I/O in the request path."""
        # Prune in place because each done callback is bound to this exact set.
        # Replacing the set would let older tasks remain in the new set forever.
        for task in tuple(self._tasks):
            if task.done():
                self._tasks.discard(task)
        if len(self._tasks) >= self._max_background_tasks:
            return None

        configuration = self._read_configuration()
        if configuration is None:
            return None
        if not self._claim_rate_slot(configuration.app_origin):
            return None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        delivery = self._deliver(event, configuration)
        try:
            task = loop.create_task(delivery)
        except Exception:
            delivery.close()
            return None
        self._tasks.add(task)
        # The set retains every in-flight task even if the event loop otherwise
        # has no strong reference to it.
        task.add_done_callback(self._tasks.discard)
        return task

    def schedule_event(
        self,
        event: Mapping[str, Any],
    ) -> Optional[asyncio.Task[Any]]:
        return self.schedule(event)

    async def drain(self) -> None:
        """Wait for currently scheduled work; useful for shutdown and tests."""
        while self._tasks:
            # Never gather completed entries repeatedly: gathering only done
            # tasks can return without yielding, causing a shutdown busy-loop.
            for task in tuple(self._tasks):
                if task.done():
                    self._tasks.discard(task)

            tasks = tuple(task for task in self._tasks if not task.done())
            if not tasks:
                if not self._tasks:
                    return
                # Let task state and completion callbacks advance before looking
                # again rather than spinning on tracked, non-pending entries.
                await asyncio.sleep(0)
                continue

            await asyncio.gather(*tasks, return_exceptions=True)

    async def wait_for_idle(self) -> None:
        await self.drain()

    async def aclose(self) -> None:
        try:
            await self.drain()
            client = self._client
            self._client = None
            if client is not None:
                await client.aclose()
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    async def close(self) -> None:
        await self.aclose()


class SylvieTelemetryMiddleware:
    """Pure ASGI middleware which emits evidence only for selected routes."""

    def __init__(self, app: Any, sender: Optional[SylvieTelemetrySender] = None) -> None:
        self.app = app
        self.sender = sender if sender is not None else SylvieTelemetrySender()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        route = _route_template(scope.get("path"))
        method = str(scope.get("method", "")).upper()
        if route is None or method not in _ALLOWED_METHODS:
            await self.app(scope, receive, send)
            return

        occurred_at = (
            datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        started_monotonic = time.monotonic()
        response_status: Optional[int] = None
        scheduled = False

        def finish(failed: bool) -> None:
            nonlocal scheduled
            if scheduled:
                return
            scheduled = True
            try:
                status = response_status if response_status is not None else 500
                duration_ms = round(
                    max(0.0, (time.monotonic() - started_monotonic) * 1000.0),
                    3,
                )
                event = {
                    "schema_version": 1,
                    "source": "lokiai_http",
                    "event_id": uuid.uuid4().hex,
                    "occurred_at": occurred_at,
                    "route": route,
                    "method": method,
                    "status": int(status),
                    "duration_ms": duration_ms,
                    "error": bool(failed or status >= 500),
                    "trace_id": "0" * 32,
                    "sampling": {"mode": "all", "rate": 1},
                }
                self.sender.schedule(event)
            except Exception:
                # Observability must never change the user's response or mask
                # an application exception.
                return

        async def send_wrapper(message: Any) -> None:
            nonlocal response_status
            if message.get("type") == "http.response.start":
                response_status = int(message.get("status", 500))
            await send(message)
            if message.get("type") == "http.response.body" and not message.get(
                "more_body", False
            ):
                # Schedule only after the terminal response message has been
                # passed to the server. No network operation is awaited here.
                finish(False)

        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            # Emit a failed event, then preserve the original failure exactly.
            finish(True)
            raise


def install_sylvie_telemetry(app: Any, sender: Any = None) -> Any:
    """Install one middleware instance and retain its sender on app state."""
    install_runtime_metadata(app)
    if getattr(app.state, "sylvie_telemetry_installed", False):
        return getattr(app.state, "sylvie_telemetry_sender", None)

    telemetry_sender = sender if sender is not None else SylvieTelemetrySender()
    app.add_middleware(SylvieTelemetryMiddleware, sender=telemetry_sender)
    app.state.sylvie_telemetry_sender = telemetry_sender
    app.state.sylvie_telemetry_installed = True

    close = getattr(telemetry_sender, "aclose", None)
    add_event_handler = getattr(app, "add_event_handler", None)
    if callable(close) and callable(add_event_handler):
        add_event_handler("shutdown", close)
    return telemetry_sender


__all__ = [
    "SylvieTelemetrySender",
    "SylvieTelemetryMiddleware",
    "install_sylvie_telemetry",
]
