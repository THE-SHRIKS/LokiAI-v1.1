"""Contract tests for signed, best-effort SylvieAI HTTP telemetry.

Both Ed25519 keys are generated for the test process. The intake key is a
decoy: telemetry must use its own key and context. RecordingTransport
intercepts every outgoing request, so these tests need no credentials, real
database, network access, SylvieAI inbox, or import of the real main module.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import inspect
import json
import math
import os
import re
import sys
import threading
import time
import types
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator

import httpx
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

import sylvie_telemetry
from sylvie_telemetry import SylvieTelemetryMiddleware
from sylvie_telemetry import SylvieTelemetrySender
from sylvie_telemetry import install_sylvie_telemetry


CONTROL_ORIGIN = "https://sylvie.example.com"
APP_ORIGIN = "https://app.example.com"
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

TELEMETRY_PRIVATE_KEY = Ed25519PrivateKey.generate()
TELEMETRY_PUBLIC_KEY = TELEMETRY_PRIVATE_KEY.public_key()
TELEMETRY_PRIVATE_PEM = TELEMETRY_PRIVATE_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode("ascii")

DECOY_INTAKE_PRIVATE_KEY = Ed25519PrivateKey.generate()
DECOY_INTAKE_PUBLIC_KEY = DECOY_INTAKE_PRIVATE_KEY.public_key()
DECOY_INTAKE_PRIVATE_PEM = DECOY_INTAKE_PRIVATE_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode("ascii")

TELEMETRY_ENV = {
    "SYLVIE_CONTROL_ORIGIN": CONTROL_ORIGIN,
    "SYLVIE_WORKSPACE_ID": "workspace-test",
    "SYLVIE_APP_ORIGIN": APP_ORIGIN,
    "SYLVIE_ENVIRONMENT_ID": "environment-test",
    "SYLVIE_TELEMETRY_KEY_ID": "telemetry-key-1",
    "SYLVIE_TELEMETRY_PRIVATE_KEY_PEM": TELEMETRY_PRIVATE_PEM,
}

DECOY_INTAKE_ENV = {
    "SYLVIE_INTAKE_KEY_ID": "intake-key-must-not-sign-telemetry",
    "SYLVIE_INTAKE_PRIVATE_KEY_PEM": DECOY_INTAKE_PRIVATE_PEM,
}

EVENT_KEYS = {
    "schema_version",
    "source",
    "event_id",
    "occurred_at",
    "route",
    "method",
    "status",
    "duration_ms",
    "error",
    "trace_id",
    "sampling",
}

CONTEXT_KEYS = {
    "workspace",
    "user",
    "account",
    "role",
    "kid",
    "origin",
    "route",
    "purpose",
    "audience",
    "iat",
    "exp",
    "nonce",
    "body_hash",
    "environment",
}


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def b64url_decode(value: str) -> bytes:
    assert "=" not in value, "base64url values must not be padded"
    assert re.fullmatch(r"[A-Za-z0-9_-]+", value)
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def configure_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    *,
    configured: bool = True,
    overrides: dict[str, str | None] | None = None,
) -> None:
    for key in set(TELEMETRY_ENV) | set(DECOY_INTAKE_ENV):
        monkeypatch.delenv(key, raising=False)

    # Valid intake credentials alone must never enable or sign telemetry.
    for key, value in DECOY_INTAKE_ENV.items():
        monkeypatch.setenv(key, value)
    if configured:
        for key, value in TELEMETRY_ENV.items():
            monkeypatch.setenv(key, value)

    for key, value in (overrides or {}).items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


class RecordedCall:
    def __init__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        self.method = method.upper()
        self.url = url
        self.headers = {key.lower(): value for key, value in headers.items()}
        self.body = body

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class RecordingTransport:
    """An httpx-style async transport which records exact outgoing bytes."""

    def __init__(self) -> None:
        self.calls: list[RecordedCall] = []
        self.response_status = 202
        self.response_payload: dict[str, Any] | None = {"accepted": True}
        self.failure: Exception | None = None
        self._condition = threading.Condition()

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | httpx.Headers | None = None,
        content: bytes | str | None = None,
        body: bytes | str | None = None,
        json: Any = None,
        **_: Any,
    ) -> httpx.Response:
        raw_body = content if content is not None else body
        if raw_body is None and json is not None:
            raw_body = canonical_json(json)
        if isinstance(raw_body, str):
            raw_body = raw_body.encode("utf-8")
        request = httpx.Request(
            method,
            url,
            headers=headers,
            content=raw_body or b"",
        )
        return self._respond(request)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def send(self, request: httpx.Request, **_: Any) -> httpx.Response:
        return self._respond(request)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return self._respond(request)

    async def __call__(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request(method, url, **kwargs)

    async def aclose(self) -> None:
        return None

    def _respond(self, request: httpx.Request) -> httpx.Response:
        call = RecordedCall(
            request.method,
            str(request.url),
            dict(request.headers),
            request.content,
        )
        with self._condition:
            self.calls.append(call)
            self._condition.notify_all()

        if self.failure is not None:
            raise self.failure
        if self.response_payload is None:
            return httpx.Response(
                self.response_status,
                content=b"",
                request=request,
            )
        return httpx.Response(
            self.response_status,
            headers={"content-type": "application/json"},
            content=json.dumps(self.response_payload).encode("utf-8"),
            request=request,
        )

    def wait_for_calls(self, count: int, timeout: float = 4.0) -> bool:
        with self._condition:
            return self._condition.wait_for(
                lambda: len(self.calls) >= count,
                timeout=timeout,
            )


def make_sender(
    transport: RecordingTransport,
    *,
    clock: Callable[[], float] | None = None,
) -> SylvieTelemetrySender:
    """Inject the test seam without prescribing unrelated constructor details."""

    parameters = inspect.signature(SylvieTelemetrySender).parameters
    accepts_kwargs = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    kwargs: dict[str, Any] = {}
    transport_injected = False
    if "transport" in parameters or accepts_kwargs:
        kwargs["transport"] = transport
        transport_injected = True
    elif "http_transport" in parameters:
        kwargs["http_transport"] = transport
        transport_injected = True

    environment = dict(os.environ)
    if "environ" in parameters:
        kwargs["environ"] = environment
    elif "env" in parameters:
        kwargs["env"] = environment

    if clock is not None:
        for name in ("clock", "time_fn", "monotonic"):
            if name in parameters:
                kwargs[name] = clock
                break

    sender = SylvieTelemetrySender(**kwargs)
    if not transport_injected:
        # Also support a sender which creates its transport lazily but exposes
        # the same instance attribute as its test seam.
        for name in ("transport", "_transport", "http_transport", "_http_transport"):
            if hasattr(sender, name):
                setattr(sender, name, transport)
                transport_injected = True
                break
    assert transport_injected, "The sender must expose an async HTTP transport test seam"
    return sender


async def close_sender(sender: SylvieTelemetrySender) -> None:
    for name in ("aclose", "close", "shutdown"):
        method = getattr(sender, name, None)
        if method is None:
            continue
        result = method()
        if inspect.isawaitable(result):
            await result
        return


class TelemetryHarness:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        configured: bool = True,
        overrides: dict[str, str | None] | None = None,
    ) -> None:
        configure_telemetry(
            monkeypatch,
            configured=configured,
            overrides=overrides,
        )
        self.transport = RecordingTransport()
        self.sender = make_sender(self.transport)
        self.app = FastAPI()
        self._add_routes()
        install_sylvie_telemetry(self.app, sender=self.sender)
        assert self.transport.calls == [], "Installation must not perform network I/O"
        self.http = TestClient(self.app, raise_server_exceptions=False)
        self.http.__enter__()

    @staticmethod
    def _observed_response(request: Request) -> PlainTextResponse:
        if request.headers.get("x-test-raise") == "1":
            raise RuntimeError("deliberate telemetry test failure")
        status = int(request.headers.get("x-test-status", "200"))
        return PlainTextResponse("ok", status_code=status)

    @staticmethod
    def _excluded_response() -> PlainTextResponse:
        return PlainTextResponse("excluded")

    def _add_routes(self) -> None:
        async def observed(request: Request) -> PlainTextResponse:
            return self._observed_response(request)

        async def observed_device(
            device_id: str,
            request: Request,
        ) -> PlainTextResponse:
            assert device_id
            return self._observed_response(request)

        async def excluded() -> PlainTextResponse:
            return self._excluded_response()

        self.app.add_api_route("/devices", observed, methods=METHODS)
        self.app.add_api_route(
            "/devices/{device_id}",
            observed_device,
            methods=METHODS,
        )
        self.app.add_api_route("/deployments", observed, methods=METHODS)

        # These routes are deliberately successful so exclusion cannot be
        # mistaken for telemetry merely omitting an error response.
        self.app.add_api_route(
            "/devices/{device_id}/logs",
            excluded,
            methods=["GET"],
        )
        self.app.add_api_route(
            "/deployments/{deployment_id}",
            excluded,
            methods=["GET"],
        )
        self.app.add_api_route("/feedback", excluded, methods=["GET"])
        self.app.add_api_route("/models", excluded, methods=["GET"])
        self.app.add_api_route("/api/devices", excluded, methods=["GET"])

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("follow_redirects", False)
        return self.http.request(method, path, **kwargs)

    def wait_for_calls(self, count: int) -> None:
        assert self.transport.wait_for_calls(count), (
            f"Expected at least {count} telemetry calls; "
            f"recorded {len(self.transport.calls)}"
        )

    @staticmethod
    def settle(seconds: float = 0.08) -> None:
        time.sleep(seconds)

    def close(self) -> None:
        self.http.__exit__(None, None, None)


@pytest.fixture
def make_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., TelemetryHarness]]:
    instances: list[TelemetryHarness] = []

    def factory(**kwargs: Any) -> TelemetryHarness:
        instance = TelemetryHarness(monkeypatch, **kwargs)
        instances.append(instance)
        return instance

    yield factory
    for instance in reversed(instances):
        instance.close()


def decode_and_verify(call: RecordedCall) -> tuple[dict[str, Any], str]:
    encoded_envelope = call.headers["x-sylvie-telemetry"]
    envelope = json.loads(b64url_decode(encoded_envelope).decode("utf-8"))
    assert set(envelope) == {"context", "signature"}
    context = envelope["context"]
    signature = envelope["signature"]
    signature_bytes = b64url_decode(signature)
    canonical_context = canonical_json(context)

    TELEMETRY_PUBLIC_KEY.verify(signature_bytes, canonical_context)
    with pytest.raises(InvalidSignature):
        DECOY_INTAKE_PUBLIC_KEY.verify(signature_bytes, canonical_context)

    assert set(context) == CONTEXT_KEYS
    return context, signature


def assert_common_context(call: RecordedCall, *, route: str) -> dict[str, Any]:
    context, _ = decode_and_verify(call)
    assert context["workspace"] == "workspace-test"
    assert context["user"] == "lokiai"
    assert context["account"] == "lokiai"
    assert context["role"] == "service"
    assert context["kid"] == "telemetry-key-1"
    assert context["origin"] == APP_ORIGIN
    assert context["environment"] == "environment-test"
    assert context["route"] == route
    assert context["purpose"] == "telemetry"
    assert context["audience"] == "sylvie.telemetry.v1"
    assert type(context["iat"]) is int
    assert type(context["exp"]) is int
    assert 0 < context["exp"] - context["iat"] <= 300
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,128}", context["nonce"])
    assert context["body_hash"] == hashlib.sha256(call.body).hexdigest()
    assert context["body_hash"] == context["body_hash"].lower()
    return context


def parse_utc_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)
    return parsed


def assert_event(
    call: RecordedCall,
    *,
    route: str,
    method: str,
    status: int,
    error: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    assert call.method == "POST"
    assert call.url == f"{CONTROL_ORIGIN}/api/ingest/telemetry"
    assert call.headers["content-type"].split(";", 1)[0] == "application/json"
    assert "x-sylvie-intake" not in call.headers

    event = call.json()
    assert call.body == canonical_json(event)
    assert set(event) == EVENT_KEYS
    assert event["schema_version"] == 1
    assert type(event["schema_version"]) is int
    assert event["source"] == "lokiai_http"
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,128}", event["event_id"])
    parse_utc_timestamp(event["occurred_at"])
    assert event["route"] == route
    assert event["method"] == method
    assert event["status"] == status
    assert type(event["status"]) is int
    assert isinstance(event["duration_ms"], (int, float))
    assert not isinstance(event["duration_ms"], bool)
    assert math.isfinite(event["duration_ms"])
    assert event["duration_ms"] >= 0
    assert event["error"] is error
    assert event["trace_id"] == "0" * 32
    assert event["sampling"] == {"mode": "all", "rate": 1}

    context = assert_common_context(call, route=route)
    return event, context


def test_event_has_exact_body_and_valid_telemetry_only_envelope(
    make_harness: Callable[..., TelemetryHarness],
) -> None:
    harness = make_harness()
    before = datetime.now(timezone.utc) - timedelta(seconds=1)
    response = harness.request("GET", "/devices")
    after = datetime.now(timezone.utc) + timedelta(seconds=1)

    assert response.status_code == 200
    assert response.text == "ok"
    harness.wait_for_calls(1)
    event, _ = assert_event(
        harness.transport.calls[0],
        route="/devices",
        method="GET",
        status=200,
        error=False,
    )
    occurred_at = parse_utc_timestamp(event["occurred_at"])
    assert before <= occurred_at <= after


@pytest.mark.parametrize(
    ("path", "route", "method", "secrets"),
    [
        (
            "/devices?private_query=query-secret-devices",
            "/devices",
            "GET",
            ["query-secret-devices"],
        ),
        (
            "/devices/device-secret-9f28?token=query-secret-device",
            "/devices/:id",
            "PATCH",
            ["device-secret-9f28", "query-secret-device"],
        ),
        (
            "/deployments?token=query-secret-deployments",
            "/deployments",
            "POST",
            ["query-secret-deployments"],
        ),
    ],
)
def test_route_templates_never_leak_ids_queries_or_user_data(
    make_harness: Callable[..., TelemetryHarness],
    path: str,
    route: str,
    method: str,
    secrets: list[str],
) -> None:
    harness = make_harness()
    response = harness.request(method, path)
    assert response.status_code == 200
    harness.wait_for_calls(1)

    call = harness.transport.calls[0]
    assert_event(call, route=route, method=method, status=200, error=False)
    decoded_envelope = b64url_decode(call.headers["x-sylvie-telemetry"]).decode(
        "utf-8"
    )
    for secret in secrets:
        assert secret not in call.url
        assert secret not in call.body.decode("utf-8")
        assert secret not in decoded_envelope


def test_every_event_uses_fresh_ids_nonces_and_signatures(
    make_harness: Callable[..., TelemetryHarness],
) -> None:
    harness = make_harness()
    assert harness.request("GET", "/devices").status_code == 200
    assert harness.request("GET", "/devices").status_code == 200
    harness.wait_for_calls(2)

    first, second = harness.transport.calls
    first_context, first_signature = decode_and_verify(first)
    second_context, second_signature = decode_and_verify(second)
    assert first.json()["event_id"] != second.json()["event_id"]
    assert first_context["nonce"] != second_context["nonce"]
    assert first_signature != second_signature
    assert (
        first.headers["x-sylvie-telemetry"]
        != second.headers["x-sylvie-telemetry"]
    )


@pytest.mark.parametrize("method", METHODS)
def test_contract_methods_are_recorded_verbatim(
    make_harness: Callable[..., TelemetryHarness],
    method: str,
) -> None:
    harness = make_harness()
    response = harness.request(method, "/devices")
    assert response.status_code == 200
    harness.wait_for_calls(1)
    assert_event(
        harness.transport.calls[0],
        route="/devices",
        method=method,
        status=200,
        error=False,
    )


@pytest.mark.parametrize(
    ("status", "expected_error"),
    [(200, False), (404, False), (500, True), (503, True)],
)
def test_response_status_duration_and_error_flag(
    make_harness: Callable[..., TelemetryHarness],
    status: int,
    expected_error: bool,
) -> None:
    harness = make_harness()
    response = harness.request(
        "GET",
        "/devices/device-for-status",
        headers={"x-test-status": str(status)},
    )
    assert response.status_code == status
    harness.wait_for_calls(1)
    assert_event(
        harness.transport.calls[0],
        route="/devices/:id",
        method="GET",
        status=status,
        error=expected_error,
    )


def test_unhandled_failure_emits_500_then_reraises_without_changing_response(
    make_harness: Callable[..., TelemetryHarness],
) -> None:
    harness = make_harness()
    response = harness.request(
        "GET",
        "/deployments",
        headers={"x-test-raise": "1"},
    )
    assert response.status_code == 500
    harness.wait_for_calls(1)
    harness.settle()
    assert len(harness.transport.calls) == 1
    assert_event(
        harness.transport.calls[0],
        route="/deployments",
        method="GET",
        status=500,
        error=True,
    )


def test_excluded_routes_subroutes_and_trailing_slashes_emit_nothing(
    make_harness: Callable[..., TelemetryHarness],
) -> None:
    harness = make_harness()
    paths = [
        "/devices/device-secret/logs",
        "/devices/device-secret/extra",
        "/deployments/deployment-secret",
        "/feedback",
        "/models",
        "/api/devices",
        "/devices/",
        "/deployments/",
        "/not-a-telemetry-route",
    ]
    for path in paths:
        response = harness.request("GET", path)
        assert response.status_code in {200, 307, 404}
    harness.settle()
    assert harness.transport.calls == []


def http_scope(path: str, method: str = "GET") -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": ("test-client", 1234),
        "server": ("test-server", 443),
    }


async def drain_transport(transport: RecordingTransport, count: int) -> None:
    for _ in range(2000):
        if len(transport.calls) >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"Expected {count} calls, got {len(transport.calls)}")


async def settle_async() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


def test_repeated_schedule_discards_completed_tasks_and_close_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_telemetry(monkeypatch)
    transport = RecordingTransport()

    async def exercise() -> None:
        sender = make_sender(transport)
        try:
            event = {
                "schema_version": 1,
                "source": "lokiai_http",
                "occurred_at": "2026-08-07T12:34:56.000Z",
                "route": "/devices",
                "method": "GET",
                "status": 200,
                "duration_ms": 1.25,
                "error": False,
                "trace_id": "0" * 32,
                "sampling": {"mode": "all", "rate": 1},
            }
            # There is no await between these calls, so the second schedule()
            # runs while the first delivery is still pending.
            first = sender.schedule(
                {**event, "event_id": uuid.uuid4().hex},
            )
            second = sender.schedule(
                {
                    **event,
                    "event_id": uuid.uuid4().hex,
                    "route": "/deployments",
                },
            )
            assert first is not None
            assert second is not None
            assert transport.calls == []

            delivery_results = await asyncio.gather(first, second)
            assert delivery_results == [True, True]
            await settle_async()

            assert len(transport.calls) == 2
            # Fail here, before aclose(), on implementations whose second
            # schedule() orphans the first task's completion callback.
            assert sender._tasks == set(), (
                "Completed deliveries must not remain in the sender's live task set"
            )

            await asyncio.wait_for(sender.aclose(), timeout=1.0)
            await settle_async()
            assert len(transport.calls) == 2
        finally:
            # Cleanup must not mask the stale-task regression by entering the
            # old implementation's non-yielding drain loop.
            for task in tuple(sender._tasks):
                if task.done():
                    sender._tasks.discard(task)
            await asyncio.wait_for(close_sender(sender), timeout=1.0)

    asyncio.run(exercise())


def test_network_delivery_is_scheduled_only_after_terminal_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_telemetry(monkeypatch)
    transport = RecordingTransport()

    async def exercise() -> None:
        sender = make_sender(transport)
        terminal_message_sent = False

        async def downstream(
            scope: dict[str, Any],
            receive: Callable[..., Any],
            send: Callable[..., Any],
        ) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send(
                {"type": "http.response.body", "body": b"first", "more_body": True}
            )
            assert transport.calls == []
            await send(
                {"type": "http.response.body", "body": b"last", "more_body": False}
            )

        middleware = SylvieTelemetryMiddleware(downstream, sender=sender)

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            nonlocal terminal_message_sent
            assert transport.calls == []
            if message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                terminal_message_sent = True

        try:
            await middleware(http_scope("/devices"), receive, send)
            assert terminal_message_sent
            assert transport.calls == [], "The ASGI request must not await delivery"
            await drain_transport(transport, 1)
            assert_event(
                transport.calls[0],
                route="/devices",
                method="GET",
                status=200,
                error=False,
            )
        finally:
            await close_sender(sender)

    asyncio.run(exercise())


def test_missing_configuration_is_quiet_and_preserves_the_user_response(
    make_harness: Callable[..., TelemetryHarness],
) -> None:
    harness = make_harness(configured=False)
    response = harness.request("GET", "/devices")
    assert response.status_code == 200
    assert response.text == "ok"
    harness.settle()
    assert harness.transport.calls == []


def test_invalid_signing_configuration_is_quiet(
    make_harness: Callable[..., TelemetryHarness],
) -> None:
    harness = make_harness(
        overrides={"SYLVIE_TELEMETRY_PRIVATE_KEY_PEM": "not a private key"}
    )
    response = harness.request("POST", "/deployments")
    assert response.status_code == 200
    assert response.text == "ok"
    harness.settle()
    assert harness.transport.calls == []


def test_unreachable_sylvie_is_silent_and_is_not_retried(
    make_harness: Callable[..., TelemetryHarness],
) -> None:
    harness = make_harness()
    harness.transport.failure = httpx.ConnectError("SylvieAI is unreachable")
    response = harness.request("GET", "/devices/device-offline")
    assert response.status_code == 200
    assert response.text == "ok"
    harness.wait_for_calls(1)
    harness.settle()
    assert len(harness.transport.calls) == 1


def test_rejected_telemetry_is_silent_and_is_not_retried(
    make_harness: Callable[..., TelemetryHarness],
) -> None:
    harness = make_harness()
    harness.transport.response_status = 503
    harness.transport.response_payload = {"error": "temporarily unavailable"}
    response = harness.request("POST", "/deployments")
    assert response.status_code == 200
    assert response.text == "ok"
    harness.wait_for_calls(1)
    harness.settle()
    assert len(harness.transport.calls) == 1


class FakeMonotonicClock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value


def test_sliding_window_admits_120_per_origin_and_recovers_after_60_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_telemetry(monkeypatch)
    clock = FakeMonotonicClock()

    # Support either ``time.monotonic()`` or an imported ``monotonic`` in the
    # implementation. The constructor clock seam, when present, is also used.
    if hasattr(sylvie_telemetry, "time"):
        monkeypatch.setattr(sylvie_telemetry.time, "monotonic", clock)
    if hasattr(sylvie_telemetry, "monotonic"):
        monkeypatch.setattr(sylvie_telemetry, "monotonic", clock)

    transport = RecordingTransport()

    async def exercise() -> None:
        sender = make_sender(transport, clock=clock)

        async def downstream(
            scope: dict[str, Any],
            receive: Callable[..., Any],
            send: Callable[..., Any],
        ) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = SylvieTelemetryMiddleware(downstream, sender=sender)

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            return None

        async def emit() -> None:
            await middleware(http_scope("/devices"), receive, send)

        try:
            # Drain each admitted request so this exercises the rate limit rather
            # than the sender's independent bounded-concurrency safeguard.
            for expected_count in range(1, 121):
                await emit()
                await drain_transport(transport, expected_count)

            for _ in range(5):
                await emit()
            await settle_async()
            assert len(transport.calls) == 120

            clock.value += 30
            await emit()
            await settle_async()
            assert len(transport.calls) == 120

            clock.value += 31
            await emit()
            await drain_transport(transport, 121)
            await settle_async()
            assert len(transport.calls) == 121
            assert_event(
                transport.calls[-1],
                route="/devices",
                method="GET",
                status=200,
                error=False,
            )
        finally:
            await close_sender(sender)

    asyncio.run(exercise())


def test_install_is_idempotent_across_repeated_calls_and_entrypoint_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_telemetry(monkeypatch)
    app = FastAPI()
    transport = RecordingTransport()
    sender = make_sender(transport)

    install_sylvie_telemetry(app, sender=sender)
    install_sylvie_telemetry(app, sender=make_sender(RecordingTransport()))

    def middleware_count() -> int:
        return sum(
            getattr(middleware, "cls", None) is SylvieTelemetryMiddleware
            for middleware in app.user_middleware
        )

    assert app.state.sylvie_telemetry_installed is True
    assert app.state.sylvie_telemetry_sender is sender
    assert middleware_count() == 1

    stub_main = types.ModuleType("main")
    stub_main.app = app
    stub_main.get_current_user = lambda: str(uuid.uuid4())
    stub_main.db_pool = object()
    previous_reporting_main = sys.modules.get("reporting_main")
    monkeypatch.setitem(sys.modules, "main", stub_main)
    monkeypatch.delitem(sys.modules, "reporting_main", raising=False)

    try:
        reporting_main = importlib.import_module("reporting_main")
        importlib.reload(reporting_main)

        assert reporting_main.app is app
        assert app.state.sylvie_telemetry_installed is True
        assert app.state.sylvie_telemetry_sender is sender
        assert middleware_count() == 1
        assert transport.calls == []
    finally:
        if previous_reporting_main is None:
            sys.modules.pop("reporting_main", None)
        else:
            sys.modules["reporting_main"] = previous_reporting_main
