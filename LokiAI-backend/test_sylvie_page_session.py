"""Contract tests for signed LokiAI dashboard page-session attestations.

All SylvieAI traffic is intercepted by an asynchronous fake transport. These
tests never need a SylvieAI deployment, a database, or a real application key.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any, Mapping, Optional

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, HTTPException

import sylvie_page_session as page_session
from sylvie_page_session import (
    DASHBOARD_ATTESTATION_PATH,
    DASHBOARD_PAGE_ROUTE,
    PageSessionIdentity,
    SylviePageSessionAttestor,
    install_page_session_attestation,
)


CONTROL_ORIGIN = "https://sylvie.example.test"
APP_ORIGIN = "https://dashboard.example.test"
VERIFY_URL = CONTROL_ORIGIN + "/api/runtime/page-session/verify"
HMAC_SECRET = secrets.token_urlsafe(48)
BACKEND_JWT_SECRET = secrets.token_urlsafe(48)
INVALID_BACKEND_JWT_SECRET = secrets.token_urlsafe(48)

# The real main module validates its JWT configuration at import time. Set it
# during module bootstrap, before any test imports main or reporting_main.
os.environ["JWT_SECRET_KEY"] = BACKEND_JWT_SECRET

USER_ID = "server-user-8f0bc6b0-624f-4f4e-a69f-c2fa53d1e91f"
SESSION_ID = "server-created-access-jti-4d891af82d6b4ef2"
PRODUCTION_USER_ID = str(uuid.uuid4())
PRODUCTION_SESSION_ID = "production-server-jti-2b651f83a6d44e18"

TEST_PRIVATE_KEY = Ed25519PrivateKey.generate()
TEST_PUBLIC_KEY = TEST_PRIVATE_KEY.public_key()
TEST_PRIVATE_PEM = TEST_PRIVATE_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode("ascii")

ATTESTATION_ENV = {
    "SYLVIE_CONTROL_ORIGIN": CONTROL_ORIGIN,
    "SYLVIE_WORKSPACE_ID": "workspace-lokiai-test",
    "SYLVIE_APP_ORIGIN": APP_ORIGIN,
    "SYLVIE_PRODUCT_ID": "lokiai-dashboard",
    "SYLVIE_ENVIRONMENT_ID": "staging",
    "SYLVIE_ATTESTATION_KEY_ID": "attestation-key-test",
    "SYLVIE_ATTESTATION_PRIVATE_KEY_PEM": TEST_PRIVATE_PEM,
}

TEST_IDENTITY = PageSessionIdentity(
    user_id=USER_ID,
    session_id=SESSION_ID,
    account_id="account-lokiai-test",
    role="member",
    cohort="staging-cohort",
)


class FakeClock:
    def __init__(self) -> None:
        self.wall = 1_800_000_000
        self.monotonic_value = 40_000.0

    def time(self) -> float:
        return float(self.wall)

    def monotonic(self) -> float:
        return self.monotonic_value

    def advance(self, seconds: float) -> None:
        self.wall += int(seconds)
        self.monotonic_value += seconds


@dataclass
class RecordedCall:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes
    timeout: Any

    def header(self, name: str) -> Optional[str]:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None


class FakeResponse:
    """Duck-typed response accepted by both httpx- and intake-style callers."""

    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self.status = status_code
        self.content = body
        self.body = body
        self.text = body.decode("utf-8", errors="replace")
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return json.loads(self.content)

    async def aread(self) -> bytes:
        return self.content


class FakeTransport:
    """Supports callable, request(), and post() asynchronous transport styles."""

    def __init__(
        self,
        outcomes: Optional[list[Any]] = None,
        *,
        block: Optional[asyncio.Event] = None,
    ) -> None:
        self.outcomes = list(outcomes or [])
        self.block = block
        self.calls: list[RecordedCall] = []
        self.started = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        content = kwargs.get("content", kwargs.get("body"))
        if content is None and "json" in kwargs:
            content = json.dumps(
                kwargs["json"], separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        if content is None:
            content = b""
        if isinstance(content, str):
            content = content.encode("utf-8")

        call = RecordedCall(
            method=method.upper(),
            url=str(url),
            headers=dict(kwargs.get("headers") or {}),
            body=bytes(content),
            timeout=kwargs.get("timeout"),
        )
        self.calls.append(call)
        self.started.set()

        if self.block is not None:
            await self.block.wait()

        outcome = (
            self.outcomes.pop(0)
            if self.outcomes
            else (200, b'{"context_verified":true}')
        )
        if isinstance(outcome, BaseException):
            raise outcome
        status, body = outcome
        if isinstance(body, str):
            body = body.encode("utf-8")
        elif not isinstance(body, bytes):
            body = json.dumps(body, separators=(",", ":")).encode("utf-8")
        return FakeResponse(status, body)

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return await self.request("POST", url, **kwargs)

    async def __call__(self, *args: Any, **kwargs: Any) -> FakeResponse:
        if len(args) >= 2:
            method, url = args[:2]
            if len(args) >= 3:
                kwargs.setdefault("headers", args[2])
            if len(args) >= 4:
                kwargs.setdefault("content", args[3])
            if len(args) >= 5:
                kwargs.setdefault("timeout", args[4])
        else:
            method = kwargs.pop("method")
            url = kwargs.pop("url")
        return await self.request(method, url, **kwargs)


def configure_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in ATTESTATION_ENV.items():
        monkeypatch.setenv(name, value)


def make_attestor(
    transport: FakeTransport,
    clock: FakeClock,
    *,
    hmac_secret: str = HMAC_SECRET,
) -> SylviePageSessionAttestor:
    return SylviePageSessionAttestor(
        hmac_secret=hmac_secret,
        transport=transport,
        clock=clock.time,
        monotonic=clock.monotonic,
    )


def background_tasks(attestor: SylviePageSessionAttestor) -> set[asyncio.Task]:
    tasks: set[asyncio.Task] = set()
    for value in getattr(attestor, "__dict__", {}).values():
        if isinstance(value, (set, list, tuple)):
            tasks.update(
                item for item in value if isinstance(item, asyncio.Task)
            )
        elif isinstance(value, dict):
            tasks.update(
                item for item in value.values() if isinstance(item, asyncio.Task)
            )
    return tasks


async def drain_background(attestor: SylviePageSessionAttestor) -> None:
    # Let trigger() schedule its task before inspecting the retained task set.
    for _ in range(3):
        await asyncio.sleep(0)
    tasks = background_tasks(attestor)
    if tasks:
        # Deliberately do not suppress exceptions here: the implementation must
        # consume upstream failures before they can reach a page request.
        await asyncio.gather(*tasks)
    await asyncio.sleep(0)


def b64url_decode(value: str) -> bytes:
    assert "=" not in value
    assert re.fullmatch(r"[A-Za-z0-9_-]+", value)
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def decode_envelope(call: RecordedCall) -> tuple[dict[str, Any], str]:
    header = call.header("x-sylvie-page-session")
    assert header is not None
    envelope = json.loads(b64url_decode(header))
    assert set(envelope) == {"context", "signature"}
    return envelope["context"], envelope["signature"]


def derived_identity_hmac_key() -> bytes:
    """Independently derive the domain-separated identity-hash key."""
    return hmac.new(
        HMAC_SECRET.encode("utf-8"),
        b"sylvie-page-session-v1",
        hashlib.sha256,
    ).digest()


def expected_hmac(value: str) -> str:
    return hmac.new(
        derived_identity_hmac_key(),
        value.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def assert_complete_verify_contract(
    call: RecordedCall,
    clock: FakeClock,
) -> dict[str, Any]:
    assert call.method == "POST"
    assert call.url == VERIFY_URL
    assert call.body == b"{}"
    assert call.header("content-type") == "application/json"
    assert call.header("Origin") == APP_ORIGIN
    assert call.header("authorization") is None
    assert call.header("x-sylvie-intake") is None
    assert call.header("x-sylvie-telemetry") is None
    if isinstance(call.timeout, (int, float)):
        assert 0 < call.timeout <= 10

    context, signature = decode_envelope(call)
    assert set(context) == {
        "workspace",
        "product",
        "environment",
        "account_id",
        "role",
        "kid",
        "cohort",
        "user_hash",
        "session_hash",
        "origin",
        "route",
        "purpose",
        "audience",
        "iat",
        "exp",
        "nonce",
    }
    assert context["workspace"] == ATTESTATION_ENV["SYLVIE_WORKSPACE_ID"]
    assert context["product"] == ATTESTATION_ENV["SYLVIE_PRODUCT_ID"]
    assert context["environment"] == ATTESTATION_ENV["SYLVIE_ENVIRONMENT_ID"]
    assert context["account_id"] == TEST_IDENTITY.account_id
    assert context["role"] == TEST_IDENTITY.role
    assert context["kid"] == ATTESTATION_ENV["SYLVIE_ATTESTATION_KEY_ID"]
    assert context["cohort"] == TEST_IDENTITY.cohort
    assert context["origin"] == APP_ORIGIN
    assert context["route"] == DASHBOARD_PAGE_ROUTE == "/"
    assert context["purpose"] == "attestation"
    assert context["audience"] == "sylvie.page-session.v1"
    assert context["user_hash"] == expected_hmac(USER_ID)
    assert context["session_hash"] == expected_hmac(SESSION_ID)
    assert re.fullmatch(r"[0-9a-f]{64}", context["user_hash"])
    assert re.fullmatch(r"[0-9a-f]{64}", context["session_hash"])
    assert type(context["iat"]) is int
    assert type(context["exp"]) is int
    assert context["iat"] == clock.wall
    assert context["exp"] - context["iat"] == 300
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,128}", context["nonce"])

    TEST_PUBLIC_KEY.verify(
        b64url_decode(signature),
        canonical_json(context),
    )

    serialized_envelope = json.dumps(
        {"context": context, "signature": signature},
        ensure_ascii=False,
    )
    assert USER_ID not in serialized_envelope
    assert SESSION_ID not in serialized_envelope
    assert TEST_PRIVATE_PEM not in serialized_envelope
    assert TEST_PRIVATE_PEM not in json.dumps(call.headers)
    return context


def install_test_app(
    monkeypatch: pytest.MonkeyPatch,
    attestor: SylviePageSessionAttestor,
    identity: Optional[PageSessionIdentity] = TEST_IDENTITY,
) -> FastAPI:
    monkeypatch.setattr(
        page_session,
        "SylviePageSessionAttestor",
        lambda *args, **kwargs: attestor,
    )
    app = FastAPI()

    async def current_identity() -> Optional[PageSessionIdentity]:
        return identity

    install_page_session_attestation(app, current_identity, HMAC_SECRET)
    return app


def identity_field(identity: Any, name: str) -> Any:
    if isinstance(identity, Mapping):
        return identity.get(name)
    return getattr(identity, name)


def make_access_token(
    *,
    subject: str = PRODUCTION_USER_ID,
    jti: Optional[str] = PRODUCTION_SESSION_ID,
    secret: str = BACKEND_JWT_SECRET,
) -> str:
    now = int(time.time())
    claims = {
        "sub": subject,
        "type": "access",
        "token_type": "access",
        "iat": now,
        "exp": now + 300,
    }
    if jti is not None:
        claims["jti"] = jti
    return jwt.encode(claims, secret, algorithm="HS256")


async def production_dependency_probe(
    monkeypatch: pytest.MonkeyPatch,
    token: str,
    *,
    reject_authentication: bool = False,
) -> tuple[int, list[Any]]:
    import main
    import reporting_main

    monkeypatch.setattr(main, "JWT_SECRET_KEY", BACKEND_JWT_SECRET)
    monkeypatch.setattr(main, "ALGORITHM", "HS256")

    app = FastAPI()
    captured: list[Any] = []

    if reject_authentication:
        async def authenticated_user() -> str:
            raise HTTPException(status_code=401, detail="authentication required")
    else:
        async def authenticated_user() -> str:
            return PRODUCTION_USER_ID

    app.dependency_overrides[main.get_current_user] = authenticated_user

    @app.post("/identity-probe", status_code=204)
    async def identity_probe(
        identity: Any = Depends(reporting_main.page_session_current_identity),
    ) -> None:
        captured.append(identity)

    malicious = {
        "user_id": "browser-user",
        "session_id": "browser-session",
        "account_id": "browser-account",
        "role": "administrator",
        "route": "/admin",
        "origin": "https://attacker.example",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/identity-probe"
            "?user_id=browser-user&session_id=browser-session"
            "&account_id=browser-account&role=administrator"
            "&route=/admin&origin=https://attacker.example",
            json=malicious,
            headers={
                "Authorization": f"Bearer {token}",
                "Origin": "https://attacker.example",
            },
        )
    return response.status_code, captured


def test_callable_secret_source_is_lazy_and_a_later_value_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_environment(monkeypatch)
    reads: list[str] = []
    secret_value: dict[str, Optional[str]] = {"value": None}

    def secret_source() -> Optional[str]:
        reads.append("read")
        return secret_value["value"]

    async def scenario() -> None:
        transport = FakeTransport()
        clock = FakeClock()
        attestor = SylviePageSessionAttestor(
            hmac_secret=secret_source,
            transport=transport,
            clock=clock.time,
            monotonic=clock.monotonic,
        )
        assert reads == []

        monkeypatch.setattr(
            page_session,
            "SylviePageSessionAttestor",
            lambda *args, **kwargs: attestor,
        )
        app = FastAPI()

        async def current_identity() -> PageSessionIdentity:
            return TEST_IDENTITY

        install_page_session_attestation(app, current_identity, secret_source)
        assert reads == []

        async def post_dashboard() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                return await client.post(DASHBOARD_ATTESTATION_PATH)

        # An unresolved provider is a quiet no-op and must not be permanently
        # cached as an empty secret.
        response = await post_dashboard()
        await drain_background(attestor)
        assert response.status_code == 204
        assert transport.calls == []
        first_read_count = len(reads)

        secret_value["value"] = HMAC_SECRET
        # Bypass a throttle slot even if the unsuccessful attempt reserved one.
        clock.advance(301)
        response = await post_dashboard()
        await drain_background(attestor)

        assert response.status_code == 204
        assert len(transport.calls) == 1
        assert len(reads) > first_read_count
        context, _ = decode_envelope(transport.calls[0])
        assert context["user_hash"] == expected_hmac(USER_ID)
        assert context["session_hash"] == expected_hmac(SESSION_ID)

    asyncio.run(scenario())


def test_identity_hashes_use_derived_key_not_raw_server_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_environment(monkeypatch)

    async def scenario() -> None:
        transport = FakeTransport()
        attestor = make_attestor(transport, FakeClock())
        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)

        assert len(transport.calls) == 1
        context, _ = decode_envelope(transport.calls[0])
        for raw_value, claim_name in (
            (USER_ID, "user_hash"),
            (SESSION_ID, "session_hash"),
        ):
            direct_raw_secret_hash = hmac.new(
                HMAC_SECRET.encode("utf-8"),
                raw_value.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            assert context[claim_name] == expected_hmac(raw_value)
            assert context[claim_name] != direct_raw_secret_hash

    asyncio.run(scenario())


def test_verify_request_has_exact_body_headers_context_and_valid_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_environment(monkeypatch)

    async def scenario() -> None:
        transport = FakeTransport()
        clock = FakeClock()
        attestor = make_attestor(transport, clock)

        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)

        assert len(transport.calls) == 1
        assert_complete_verify_contract(transport.calls[0], clock)

    asyncio.run(scenario())


@pytest.mark.parametrize("missing_name", sorted(ATTESTATION_ENV))
def test_each_missing_configuration_value_is_a_quiet_noop(
    monkeypatch: pytest.MonkeyPatch,
    missing_name: str,
) -> None:
    configure_environment(monkeypatch)
    monkeypatch.delenv(missing_name)

    async def scenario() -> None:
        transport = FakeTransport()
        attestor = make_attestor(transport, FakeClock())
        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)
        assert transport.calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("private_key", "secret"),
    [
        ("not-an-ed25519-pkcs8-pem", HMAC_SECRET),
        (TEST_PRIVATE_PEM, ""),
    ],
    ids=["invalid-attestation-key", "missing-server-hmac-secret"],
)
def test_invalid_key_material_is_a_quiet_noop(
    monkeypatch: pytest.MonkeyPatch,
    private_key: str,
    secret: str,
) -> None:
    configure_environment(monkeypatch)
    monkeypatch.setenv("SYLVIE_ATTESTATION_PRIVATE_KEY_PEM", private_key)

    async def scenario() -> None:
        transport = FakeTransport()
        attestor = make_attestor(transport, FakeClock(), hmac_secret=secret)
        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)
        assert transport.calls == []

    asyncio.run(scenario())


def test_trigger_reserves_throttle_slot_before_blocked_upstream_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_environment(monkeypatch)

    async def scenario() -> None:
        gate = asyncio.Event()
        transport = FakeTransport(block=gate)
        attestor = make_attestor(transport, FakeClock())

        attestor.trigger(TEST_IDENTITY)
        await asyncio.wait_for(transport.started.wait(), timeout=1)
        attestor.trigger(TEST_IDENTITY)
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(transport.calls) == 1

        gate.set()
        await drain_background(attestor)
        assert len(transport.calls) == 1

    asyncio.run(scenario())


def test_throttle_is_per_user_and_later_attempt_uses_a_fresh_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_environment(monkeypatch)

    async def scenario() -> None:
        transport = FakeTransport()
        clock = FakeClock()
        attestor = make_attestor(transport, clock)

        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)
        assert len(transport.calls) == 1
        first_context, first_signature = decode_envelope(transport.calls[0])

        # A different session for the same authenticated user does not bypass
        # the per-user throttle, while another user has an independent slot.
        attestor.trigger(
            PageSessionIdentity(
                user_id=USER_ID,
                session_id="another-server-jti-91b837acbe774bf2",
                account_id=TEST_IDENTITY.account_id,
                role=TEST_IDENTITY.role,
                cohort=TEST_IDENTITY.cohort,
            )
        )
        await drain_background(attestor)
        assert len(transport.calls) == 1

        other_user = PageSessionIdentity(
            user_id="other-server-user-cf378c73df834b39",
            session_id="other-server-jti-2dd0b286e5044c4e",
            account_id="other-account",
            role="member",
            cohort="",
        )
        attestor.trigger(other_user)
        await drain_background(attestor)
        assert len(transport.calls) == 2

        clock.advance(301)
        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)
        assert len(transport.calls) == 3

        later_context, later_signature = decode_envelope(transport.calls[2])
        assert later_context["nonce"] != first_context["nonce"]
        assert later_signature != first_signature
        assert later_context["route"] == "/"
        assert later_context["user_hash"] == first_context["user_hash"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "outcome",
    [
        (401, b'{"error":"bad attestation"}'),
        (409, b'{"error":"replayed nonce"}'),
        (500, b'{"error":"upstream failed"}'),
        (200, b'{"context_verified":false}'),
        (200, b"not-json"),
        httpx.TimeoutException("upstream timed out"),
        OSError("network unavailable"),
    ],
    ids=[
        "unauthorized",
        "nonce-conflict",
        "server-error",
        "verification-false",
        "malformed-success",
        "timeout",
        "network-error",
    ],
)
def test_upstream_failures_are_fail_open_and_never_replay_an_envelope(
    monkeypatch: pytest.MonkeyPatch,
    outcome: Any,
) -> None:
    configure_environment(monkeypatch)

    async def scenario() -> None:
        transport = FakeTransport([outcome])
        clock = FakeClock()
        attestor = make_attestor(transport, clock)

        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)
        assert len(transport.calls) == 1
        first_header = transport.calls[0].header("x-sylvie-page-session")
        first_context, _ = decode_envelope(transport.calls[0])

        # The failed attempt still consumes its throttle slot. There is no
        # immediate retry, and a later real attempt must be signed afresh.
        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)
        assert len(transport.calls) == 1

        clock.advance(301)
        attestor.trigger(TEST_IDENTITY)
        await drain_background(attestor)
        assert len(transport.calls) == 2
        second_header = transport.calls[1].header("x-sylvie-page-session")
        second_context, _ = decode_envelope(transport.calls[1])
        assert second_header != first_header
        assert second_context["nonce"] != first_context["nonce"]

    asyncio.run(scenario())


def test_dashboard_endpoint_returns_204_without_awaiting_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_environment(monkeypatch)

    async def scenario() -> None:
        gate = asyncio.Event()
        transport = FakeTransport(block=gate)
        attestor = make_attestor(transport, FakeClock())
        app = install_test_app(monkeypatch, attestor)

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                response = await asyncio.wait_for(
                    client.post(
                        DASHBOARD_ATTESTATION_PATH
                        + "?route=/admin&user_id=browser-user",
                        json={
                            "session_id": "browser-session",
                            "account_id": "browser-account",
                            "role": "administrator",
                            "origin": "https://attacker.example",
                        },
                        headers={"Origin": "https://attacker.example"},
                    ),
                    timeout=0.5,
                )
            assert response.status_code == 204
            assert response.content == b""
            await asyncio.wait_for(transport.started.wait(), timeout=1)
        finally:
            gate.set()

        await drain_background(attestor)
        assert len(transport.calls) == 1
        call = transport.calls[0]
        context, _ = decode_envelope(call)
        assert call.header("Origin") == APP_ORIGIN
        assert context["route"] == "/"
        assert context["origin"] == APP_ORIGIN
        assert context["account_id"] == TEST_IDENTITY.account_id
        assert context["role"] == TEST_IDENTITY.role
        assert context["session_hash"] == expected_hmac(SESSION_ID)

    asyncio.run(scenario())


def test_unconfigured_dashboard_endpoint_is_a_204_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_environment(monkeypatch)
    monkeypatch.delenv("SYLVIE_ATTESTATION_PRIVATE_KEY_PEM")

    async def scenario() -> None:
        transport = FakeTransport()
        attestor = make_attestor(transport, FakeClock())
        app = install_test_app(monkeypatch, attestor)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            response = await client.post(DASHBOARD_ATTESTATION_PATH)
        await drain_background(attestor)
        assert response.status_code == 204
        assert response.content == b""
        assert transport.calls == []

    asyncio.run(scenario())


def test_install_is_idempotent_and_route_has_no_body_or_query_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_environment(monkeypatch)
    transport = FakeTransport()
    attestor = make_attestor(transport, FakeClock())
    created: list[SylviePageSessionAttestor] = []

    def factory(*args: Any, **kwargs: Any) -> SylviePageSessionAttestor:
        created.append(attestor)
        return attestor

    monkeypatch.setattr(page_session, "SylviePageSessionAttestor", factory)
    app = FastAPI()

    async def current_identity() -> PageSessionIdentity:
        return TEST_IDENTITY

    install_page_session_attestation(app, current_identity, HMAC_SECRET)
    install_page_session_attestation(app, current_identity, HMAC_SECRET)

    assert len(created) == 1
    routes = [
        route
        for route in app.routes
        if getattr(route, "path", None) == DASHBOARD_ATTESTATION_PATH
    ]
    assert len(routes) == 1
    assert "POST" in routes[0].methods
    assert "GET" not in routes[0].methods
    assert routes[0].dependant.body_params == []
    assert routes[0].dependant.query_params == []

    state = getattr(app.state, "_state", {})
    assert any(value is attestor for value in state.values())


def test_production_identity_comes_from_login_and_validated_server_jwt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = make_access_token()
    status, captured = asyncio.run(
        production_dependency_probe(monkeypatch, token)
    )

    assert status == 204
    assert len(captured) == 1
    identity = captured[0]
    assert identity is not None

    import reporting_main
    import sylvie_reporting

    expected_user, expected_account, expected_role = (
        sylvie_reporting._authenticated_signing_parts(
            reporting_main._normalize_reporting_user(PRODUCTION_USER_ID)
        )
    )
    assert identity_field(identity, "user_id") == expected_user
    assert identity_field(identity, "session_id") == PRODUCTION_SESSION_ID
    assert identity_field(identity, "account_id") == expected_account
    assert identity_field(identity, "role") == expected_role
    assert (identity_field(identity, "cohort") or "") == ""

    representation = repr(identity)
    assert token not in representation
    for browser_value in (
        "browser-user",
        "browser-session",
        "browser-account",
        "administrator",
        "/admin",
        "https://attacker.example",
    ):
        assert browser_value not in representation


@pytest.mark.parametrize(
    "token",
    [
        make_access_token(jti=None),
        make_access_token(subject="a-different-authenticated-subject"),
        make_access_token(secret=INVALID_BACKEND_JWT_SECRET),
    ],
    ids=["missing-jti", "subject-mismatch", "invalid-signature"],
)
def test_production_identity_quietly_skips_unusable_session_claims(
    monkeypatch: pytest.MonkeyPatch,
    token: str,
) -> None:
    status, captured = asyncio.run(
        production_dependency_probe(monkeypatch, token)
    )
    assert status == 204
    assert captured == [None]


def test_production_authentication_failure_is_not_hidden_by_attestation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status, captured = asyncio.run(
        production_dependency_probe(
            monkeypatch,
            make_access_token(),
            reject_authentication=True,
        )
    )
    assert status == 401
    assert captured == []


def test_production_entry_point_installs_the_fixed_route_once() -> None:
    import reporting_main

    routes = [
        route
        for route in reporting_main.app.routes
        if getattr(route, "path", None) == DASHBOARD_ATTESTATION_PATH
    ]
    assert len(routes) == 1
    assert "POST" in routes[0].methods
