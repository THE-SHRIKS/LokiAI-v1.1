"""Contract tests for SylvieAI-backed in-app reporting.

The SylvieAI private key here is generated specifically for the test process.
Every HTTP request is intercepted by RecordingTransport: the suite never needs
real credentials, a real database, network access, or a SylvieAI inbox.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import inspect
import json
import re
import sys
import types
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

import sylvie_reporting
from sylvie_reporting import SylvieIntakeClient, create_reporting_router


CONTROL_ORIGIN = "https://sylvie.example.com"
APP_ORIGIN = "https://app.example.com"
USER_A_ID = str(uuid.uuid4())
USER_B_ID = str(uuid.uuid4())
QUESTION = "Which device and deployment id were involved? — café ☕"
ASKED_AT = "2026-08-07T12:34:56Z"

TEST_PRIVATE_KEY = Ed25519PrivateKey.generate()
TEST_PUBLIC_KEY = TEST_PRIVATE_KEY.public_key()
TEST_PRIVATE_PEM = TEST_PRIVATE_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode("ascii")

TEST_ENV = {
    "SYLVIE_CONTROL_ORIGIN": CONTROL_ORIGIN,
    "SYLVIE_WORKSPACE_ID": "workspace-test",
    "SYLVIE_APP_ORIGIN": APP_ORIGIN,
    "SYLVIE_INTAKE_KEY_ID": "test-key-1",
    "SYLVIE_INTAKE_PRIVATE_KEY_PEM": TEST_PRIVATE_PEM,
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


class AuthUser(dict):
    """Supports both mapping-style and attribute-style user dependencies."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def make_user(
    user_id: str = USER_A_ID,
    *,
    account_id: str = "account-original",
    role: str = "workspace-owner",
) -> AuthUser:
    return AuthUser(
        id=user_id,
        user_id=user_id,
        sub=user_id,
        email=f"{user_id}@example.com",
        account_id=account_id,
        account=account_id,
        role=role,
        signing_role=role,
    )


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


TransportHandler = Callable[[RecordedCall], tuple[int, dict[str, Any] | None]]
ReceiptResponse = tuple[int, dict[str, Any] | None]


class RecordingTransport:
    """An async httpx-style transport which records the exact outgoing bytes.

    A successful clarification reply advances the fake receipt only after the
    upstream POST has returned 201. Consequently, the receipt GET made before
    that reply still sees the live question, while the mandatory final refresh
    can observe SylvieAI's post-answer status.
    """

    def __init__(self) -> None:
        self.calls: list[RecordedCall] = []
        self.handler: TransportHandler | None = None
        self.ingest_status = 201
        self.ingest_case_reference = "SYLVIE-CASE-001"
        self.receipt_response: ReceiptResponse = (
            200,
            {"status": "received", "clarification": None},
        )
        self.reply_response: ReceiptResponse = (201, {})
        self.post_reply_receipt_response: ReceiptResponse | None = None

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
        call = RecordedCall(
            method,
            str(url),
            dict(headers or {}),
            raw_body or b"",
        )
        return self._respond(call)

    async def send(self, request: httpx.Request, **_: Any) -> httpx.Response:
        call = RecordedCall(
            request.method,
            str(request.url),
            dict(request.headers),
            request.content,
        )
        return self._respond(call, request=request)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self.send(request)

    async def __call__(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request(method, url, **kwargs)

    def _respond(
        self,
        call: RecordedCall,
        *,
        request: httpx.Request | None = None,
    ) -> httpx.Response:
        self.calls.append(call)
        status, payload = self.handler(call) if self.handler else self._dispatch(call)
        response_request = request or httpx.Request(
            call.method,
            call.url,
            headers=call.headers,
            content=call.body,
        )
        if payload is None:
            return httpx.Response(status, content=b"", request=response_request)
        return httpx.Response(
            status,
            headers={"content-type": "application/json"},
            content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            request=response_request,
        )

    def _dispatch(self, call: RecordedCall) -> ReceiptResponse:
        path = httpx.URL(call.url).path
        if path == "/api/ingest/in-app":
            body = call.json()
            if self.ingest_status != 201:
                return self.ingest_status, {"error": "SylvieAI ingest unavailable"}
            return 201, {
                "receiptAccepted": True,
                "receiptId": body["receiptId"],
                "caseReference": self.ingest_case_reference,
                "status": "received",
            }
        if path.endswith("/clarification-reply"):
            status, payload = self.reply_response
            if status == 201 and self.post_reply_receipt_response is not None:
                self.receipt_response = self.post_reply_receipt_response
            return status, payload
        if call.method == "GET" and path.startswith("/api/receipts/"):
            return self.receipt_response
        raise AssertionError(f"Unexpected SylvieAI request: {call.method} {call.url}")


class MemoryDatabase:
    """Small in-memory asyncpg-style adapter for the two reporting tables.

    It implements the SQL operations used by the reporting router while still
    exercising real ownership predicates, inserts, updates, and reply lookups.
    """

    def __init__(self) -> None:
        self.reports: dict[str, dict[str, Any]] = {}
        self.replies: dict[tuple[str, str], dict[str, Any]] = {}

    def __call__(self) -> "MemoryDatabase":
        return self

    def connection(self) -> "MemoryDatabase":
        return self

    def connect(self) -> "MemoryDatabase":
        return self

    def acquire(self) -> "MemoryDatabase":
        return self

    def transaction(self) -> "MemoryDatabase":
        return self

    async def __aenter__(self) -> "MemoryDatabase":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    def __enter__(self) -> "MemoryDatabase":
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        rows = self._run(query, args)
        return dict(rows[0]) if rows else None

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self._run(query, args)]

    async def fetchval(self, query: str, *args: Any) -> Any:
        rows = self._run(query, args)
        return next(iter(rows[0].values())) if rows else None

    async def execute(self, query: str, *args: Any) -> str:
        self._run(query, args)
        return "OK"

    def only_report(self) -> dict[str, Any]:
        assert len(self.reports) == 1
        return next(iter(self.reports.values()))

    def _run(self, query: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        normalized = " ".join(query.lower().split())
        if normalized.startswith("insert into sylvie_report_replies"):
            return self._insert_reply(query, args)
        if normalized.startswith("insert into sylvie_reports"):
            return [self._insert_report(query, args)]
        if normalized.startswith("update sylvie_reports"):
            return self._update_report(query, args)
        if "from sylvie_report_replies" in normalized:
            return self._select_replies(query, args)
        if "from sylvie_reports" in normalized:
            return self._select_reports(query, args)
        if normalized.startswith(("begin", "commit", "rollback")):
            return []
        raise AssertionError(f"Unsupported fake-database query: {query}")

    @staticmethod
    def _values_from_expressions(
        columns: list[str],
        expressions: list[str],
        args: tuple[Any, ...],
    ) -> dict[str, Any]:
        assert len(columns) == len(expressions)
        values: dict[str, Any] = {}
        named = args[0] if len(args) == 1 and isinstance(args[0], dict) else None
        for column, expression in zip(columns, expressions):
            positional = re.fullmatch(r"\$(\d+)", expression)
            named_parameter = re.fullmatch(r"%\(([^)]+)\)s", expression)
            if positional:
                values[column] = args[int(positional.group(1)) - 1]
            elif named_parameter and named is not None:
                values[column] = named[named_parameter.group(1)]
            elif expression.lower() in {"now()", "timezone('utc', now())"}:
                values[column] = datetime.now(timezone.utc)
            elif expression.lower() in {"gen_random_uuid()", "uuid_generate_v4()"}:
                values[column] = str(uuid.uuid4())
            elif expression.startswith("'") and expression.endswith("'"):
                values[column] = expression[1:-1]
            elif named is not None and column in named:
                values[column] = named[column]
            else:
                raise AssertionError(f"Unsupported INSERT expression: {expression}")
        return values

    @classmethod
    def _insert_values(cls, query: str, args: tuple[Any, ...]) -> dict[str, Any]:
        match = re.search(
            r"\(([^)]*)\)\s*values\s*\(([^)]*)\)",
            query,
            re.IGNORECASE | re.DOTALL,
        )
        assert match, query
        columns = [part.strip() for part in match.group(1).split(",")]
        expressions = [part.strip() for part in match.group(2).split(",")]
        return cls._values_from_expressions(columns, expressions, args)

    def _insert_report(self, query: str, args: tuple[Any, ...]) -> dict[str, Any]:
        row = self._insert_values(query, args)
        now = datetime.now(timezone.utc)
        row.setdefault("id", str(uuid.uuid4()))
        row.setdefault("delivery_status", "pending")
        row.setdefault("status", None)
        row.setdefault("case_reference", None)
        row.setdefault("last_clarification_id", None)
        row.setdefault("created_at", now)
        row.setdefault("updated_at", now)
        self.reports[str(row["id"])] = row
        return row

    def _insert_reply(
        self,
        query: str,
        args: tuple[Any, ...],
    ) -> list[dict[str, Any]]:
        # The production INSERT uses SELECT ... WHERE EXISTS rather than VALUES
        # so that inserting an answer also verifies report ownership atomically.
        match = re.search(
            r"insert\s+into\s+sylvie_report_replies\s*"
            r"\((?P<columns>[^)]*)\)\s*"
            r"select\s+(?P<expressions>.*?)\s*where\s+exists\s*\(",
            query,
            re.IGNORECASE | re.DOTALL,
        )
        assert match, query
        columns = [part.strip() for part in match.group("columns").split(",")]
        expressions = [
            part.strip() for part in match.group("expressions").split(",")
        ]
        row = self._values_from_expressions(columns, expressions, args)

        ownership = re.search(
            r"where\s+exists\s*\(\s*select\s+1\s+from\s+sylvie_reports\s*"
            r"where\s+id\s*=\s*\$(?P<report>\d+)\s*"
            r"and\s+user_id\s*=\s*\$(?P<user>\d+)\s*\)",
            query,
            re.IGNORECASE | re.DOTALL,
        )
        assert ownership, query
        report_id = args[int(ownership.group("report")) - 1]
        user_id = args[int(ownership.group("user")) - 1]
        assert str(row["report_id"]) == str(report_id)

        report = self.reports.get(str(report_id))
        if report is None or str(report.get("user_id")) != str(user_id):
            return []

        row.setdefault("id", str(uuid.uuid4()))
        row.setdefault("answered_at", datetime.now(timezone.utc))
        key = (str(row["report_id"]), str(row["clarification_id"]))
        assert key not in self.replies, "Duplicate clarification answer"
        self.replies[key] = row
        return [row]

    @staticmethod
    def _matches(
        row: dict[str, Any],
        query: str,
        args: tuple[Any, ...],
    ) -> bool:
        lowered = " ".join(query.lower().split())
        if " where " not in lowered:
            return True
        where = lowered.split(" where ", 1)[1]
        where = where.split(" returning ", 1)[0]
        where = where.split(" order by ", 1)[0]
        where = where.split(" limit ", 1)[0]
        for column, index in re.findall(r"\b(\w+)\s*=\s*\$(\d+)", where):
            expected = args[int(index) - 1]
            actual = row.get(column)
            if actual is None or str(actual) != str(expected):
                return False
        return True

    def _select_reports(
        self,
        query: str,
        args: tuple[Any, ...],
    ) -> list[dict[str, Any]]:
        rows = [
            row
            for row in self.reports.values()
            if self._matches(row, query, args)
        ]
        return sorted(
            rows,
            key=lambda row: str(row.get("created_at", "")),
            reverse=True,
        )

    def _select_replies(
        self,
        query: str,
        args: tuple[Any, ...],
    ) -> list[dict[str, Any]]:
        normalized = " ".join(query.lower().split())
        if "join sylvie_reports" in normalized:
            # Reply rows do not themselves contain user_id. Resolve the joined
            # report and apply both ownership predicates before reading history.
            report_parameter = re.search(
                r"reply\.report_id\s*=\s*\$(\d+)",
                normalized,
            )
            user_parameter = re.search(
                r"report\.user_id\s*=\s*\$(\d+)",
                normalized,
            )
            assert report_parameter and user_parameter, query
            report_id = args[int(report_parameter.group(1)) - 1]
            user_id = args[int(user_parameter.group(1)) - 1]
            report = self.reports.get(str(report_id))
            if report is None or str(report.get("user_id")) != str(user_id):
                return []
            rows = [
                row
                for row in self.replies.values()
                if str(row.get("report_id")) == str(report_id)
            ]
        else:
            rows = [
                row
                for row in self.replies.values()
                if self._matches(row, query, args)
            ]
        return sorted(rows, key=lambda row: str(row.get("answered_at", "")))

    def _update_report(
        self,
        query: str,
        args: tuple[Any, ...],
    ) -> list[dict[str, Any]]:
        rows = self._select_reports(query, args)
        lowered = " ".join(query.lower().split())
        set_clause = lowered.split(" set ", 1)[1].split(" where ", 1)[0]
        assignments = [part.strip() for part in set_clause.split(",")]
        for row in rows:
            for assignment in assignments:
                match = re.match(r"(\w+)\s*=\s*(.+)$", assignment)
                if not match:
                    continue
                column, expression = match.groups()
                positional = re.fullmatch(r"\$(\d+)", expression)
                if positional:
                    row[column] = args[int(positional.group(1)) - 1]
                elif expression == "now()":
                    row[column] = datetime.now(timezone.utc)
                elif expression.startswith("'") and expression.endswith("'"):
                    row[column] = expression[1:-1]
                elif expression.startswith("coalesce(") and row.get(column) is None:
                    positional = re.search(r"\$(\d+)", expression)
                    if positional:
                        row[column] = args[int(positional.group(1)) - 1]
            row["updated_at"] = datetime.now(timezone.utc)
        return rows


class RouterHarness:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        auth_dependency: Callable[..., Any] | None = None,
    ) -> None:
        for key, value in TEST_ENV.items():
            monkeypatch.setenv(key, value)

        self.transport = RecordingTransport()
        self.database = MemoryDatabase()
        self.current_user = make_user()

        # The transport is a test seam only; all SylvieAI configuration still
        # comes from the server environment, exactly as in production.
        self.client = self._make_client()
        monkeypatch.setattr(
            sylvie_reporting,
            "SylvieIntakeClient",
            lambda *args, **kwargs: self.client,
        )

        if auth_dependency is None:

            def authenticated_user() -> AuthUser:
                return self.current_user

            auth_dependency = authenticated_user

        router = create_reporting_router(auth_dependency, self.database)
        app = FastAPI()
        app.include_router(router)
        self.http = TestClient(app, raise_server_exceptions=False)

    def _make_client(self) -> SylvieIntakeClient:
        parameters = inspect.signature(SylvieIntakeClient).parameters
        accepts_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        kwargs: dict[str, Any] = {}
        if "transport" in parameters or accepts_kwargs:
            kwargs["transport"] = self.transport
        elif "http_transport" in parameters:
            kwargs["http_transport"] = self.transport
        if "environ" in parameters:
            kwargs["environ"] = dict(TEST_ENV)
        elif "env" in parameters:
            kwargs["env"] = dict(TEST_ENV)
        return SylvieIntakeClient(**kwargs)

    def close(self) -> None:
        self.http.close()


class ProductionAuthentication:
    """Mutable result for the stub of main.get_current_user."""

    def __init__(self) -> None:
        self.user: Any = USER_A_ID
        self.calls: list[str] = []


@pytest.fixture()
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[RouterHarness]:
    instance = RouterHarness(monkeypatch)
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture()
def production_auth_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[RouterHarness, ProductionAuthentication]]:
    """Exercise the real reporting_main adapter with main's string user id."""

    for key, value in TEST_ENV.items():
        monkeypatch.setenv(key, value)

    authentication = ProductionAuthentication()
    stub_main = types.ModuleType("main")
    stub_main.app = FastAPI()

    def get_current_user() -> Any:
        authentication.calls.append("called")
        return authentication.user

    # Pool resolution must remain lazy. This fixture never starts main's app or
    # uses the router installed on stub_main.app; it reuses the real adapter in
    # the isolated RouterHarness below.
    stub_main.get_current_user = get_current_user
    stub_main.db_pool = object()

    previous_reporting_main = sys.modules.get("reporting_main")
    monkeypatch.setitem(sys.modules, "main", stub_main)
    monkeypatch.delitem(sys.modules, "reporting_main", raising=False)

    instance: RouterHarness | None = None
    try:
        reporting_main = importlib.import_module("reporting_main")
        instance = RouterHarness(
            monkeypatch,
            auth_dependency=reporting_main.reporting_current_user,
        )
        assert authentication.calls == []
        yield instance, authentication
    finally:
        if instance is not None:
            instance.close()
        if previous_reporting_main is None:
            sys.modules.pop("reporting_main", None)
        else:
            sys.modules["reporting_main"] = previous_reporting_main


def submit_report(
    harness: RouterHarness,
    text: str = "Deployment stops at 42 percent and the phone never receives the model.",
) -> dict[str, Any]:
    response = harness.http.post(
        "/api/sylvie/reports",
        json={
            "requestKind": "issue_report",
            "userText": text,
            "route": "/feedback",
        },
    )
    assert response.status_code in {200, 201}, response.text
    return response.json()


def prime_clarification(harness: RouterHarness, report_id: str) -> dict[str, Any]:
    clarification = {
        "id": "clarification-001",
        "question": QUESTION,
        "asked_at": ASKED_AT,
    }
    harness.transport.receipt_response = (
        200,
        {"status": "needs_clarification", "clarification": clarification},
    )
    response = harness.http.get(f"/api/sylvie/reports/{report_id}")
    assert response.status_code == 200, response.text
    return clarification


def decode_and_verify(call: RecordedCall) -> tuple[dict[str, Any], str]:
    encoded_envelope = call.headers["x-sylvie-intake"]
    envelope = json.loads(b64url_decode(encoded_envelope).decode("utf-8"))
    assert set(envelope) == {"context", "signature"}
    context = envelope["context"]
    signature = envelope["signature"]
    TEST_PUBLIC_KEY.verify(b64url_decode(signature), canonical_json(context))
    assert set(context) == CONTEXT_KEYS
    return context, signature


def assert_common_context(
    call: RecordedCall,
    *,
    route: str,
    user: str = USER_A_ID,
    account: str = "account-original",
    role: str = "workspace-owner",
) -> dict[str, Any]:
    context, _ = decode_and_verify(call)
    assert context["workspace"] == "workspace-test"
    assert context["user"] == user
    assert context["account"] == account
    assert context["role"] == role
    assert context["kid"] == "test-key-1"
    assert context["origin"] == APP_ORIGIN
    assert context["route"] == route
    assert context["purpose"] == "intake"
    assert context["audience"] == "sylvie.customer-signal.v1"
    assert type(context["iat"]) is int
    assert type(context["exp"]) is int
    assert 0 < context["exp"] - context["iat"] <= 300
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,128}", context["nonce"])
    assert context["body_hash"] == hashlib.sha256(call.body).hexdigest()
    assert context["body_hash"] == context["body_hash"].lower()
    assert call.headers["content-type"].split(";", 1)[0] == "application/json"
    return context


def test_ingest_has_exact_body_and_valid_single_use_envelope(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)

    assert view["requestKind"] == "issue_report"
    assert view["route"] == "/feedback"
    assert view["caseReference"] == "SYLVIE-CASE-001"
    assert view["status"] == "received"
    assert view["clarification"] is None
    assert view["replies"] == []
    assert view["messages"] == []
    assert view["createdAt"]

    row = harness.database.only_report()
    assert row["delivery_status"] == "delivered"
    assert row["user_id"] is not None
    assert str(row["user_id"]) == USER_A_ID
    assert row["account_id"] == "account-original"
    assert row["signing_role"] == "workspace-owner"
    assert row["case_reference"] == "SYLVIE-CASE-001"

    call = harness.transport.calls[-1]
    assert call.method == "POST"
    assert call.url == f"{CONTROL_ORIGIN}/api/ingest/in-app"
    body = call.json()
    assert set(body) == {
        "requestId",
        "receiptId",
        "requestKind",
        "userText",
        "consentState",
    }
    assert body["requestKind"] == "issue_report"
    assert body["userText"] == row["user_text"]
    assert body["consentState"] == "granted"
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,128}", body["requestId"])
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,128}", body["receiptId"])
    assert body["receiptId"] == row["receipt_id"]
    assert_common_context(call, route="/feedback")


def test_status_get_hashes_empty_body_and_returns_sylvie_question_verbatim(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)
    receipt_id = harness.database.only_report()["receipt_id"]
    clarification = prime_clarification(harness, view["id"])

    # A changed current-session role/account must not change the identity that
    # was bound to this receipt at ingest time.
    harness.current_user["account_id"] = "account-changed-later"
    harness.current_user["account"] = "account-changed-later"
    harness.current_user["role"] = "changed-role"
    harness.current_user["signing_role"] = "changed-role"

    response = harness.http.get(f"/api/sylvie/reports/{view['id']}")
    assert response.status_code == 200, response.text
    refreshed = response.json()
    assert refreshed["status"] == "needs_clarification"
    assert refreshed["clarification"] == clarification
    assert refreshed["clarification"]["question"] == QUESTION

    call = harness.transport.calls[-1]
    assert call.method == "GET"
    assert call.url == f"{CONTROL_ORIGIN}/api/receipts/{receipt_id}"
    assert call.body == b""
    context = assert_common_context(
        call,
        route=f"/receipts/{receipt_id}",
    )
    assert context["body_hash"] == hashlib.sha256(b"").hexdigest()


def test_refresh_view_returns_receipt_messages_oldest_first(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)
    receipt_id = harness.database.only_report()["receipt_id"]
    earlier = {
        "id": "message-001",
        "kind": "answer",
        "text": "We reproduced the deployment stall and are preparing a fix.",
        "sent_at": "2026-08-07T12:45:00Z",
    }
    later = {
        "id": "message-002",
        "kind": "answer",
        "text": "The fix is now being verified on staging.",
        "sent_at": "2026-08-07T13:15:00Z",
    }
    harness.transport.receipt_response = (
        200,
        {
            "status": "in_progress",
            "clarification": None,
            # Deliberately newest first: the report view must sort oldest first.
            "messages": [later, earlier],
        },
    )

    response = harness.http.get(f"/api/sylvie/reports/{view['id']}")
    assert response.status_code == 200, response.text
    refreshed = response.json()
    assert refreshed["status"] == "in_progress"
    assert refreshed["messages"] == [earlier, later]

    call = harness.transport.calls[-1]
    assert call.method == "GET"
    assert call.url == f"{CONTROL_ORIGIN}/api/receipts/{receipt_id}"
    assert call.body == b""
    assert_common_context(call, route=f"/receipts/{receipt_id}")


@pytest.mark.parametrize(
    "receipt_payload",
    [
        pytest.param(
            {"status": "received", "clarification": None},
            id="omitted",
        ),
        pytest.param(
            {"status": "received", "clarification": None, "messages": []},
            id="empty",
        ),
        pytest.param(
            {"status": "received", "clarification": None, "messages": None},
            id="null",
        ),
    ],
)
def test_refresh_view_defaults_absent_receipt_messages_to_an_empty_list(
    harness: RouterHarness,
    receipt_payload: dict[str, Any],
) -> None:
    view = submit_report(harness)
    harness.transport.receipt_response = (200, receipt_payload)

    response = harness.http.get(f"/api/sylvie/reports/{view['id']}")
    assert response.status_code == 200, response.text
    assert response.json()["messages"] == []


def test_refresh_view_keeps_team_messages_on_a_resolved_report(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)
    message = {
        "id": "message-resolved-001",
        "kind": "answer",
        "text": "The deployment fix has been verified and this report is resolved.",
        "sent_at": "2026-08-07T14:05:00Z",
    }
    harness.transport.receipt_response = (
        200,
        {
            "status": "resolved",
            "clarification": None,
            "messages": [message],
        },
    )

    response = harness.http.get(f"/api/sylvie/reports/{view['id']}")
    assert response.status_code == 200, response.text
    refreshed = response.json()
    assert refreshed["status"] == "resolved"
    assert refreshed["clarification"] is None
    assert refreshed["messages"] == [message]


def test_every_request_uses_a_fresh_nonce_and_signature(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)
    assert harness.http.get(f"/api/sylvie/reports/{view['id']}").status_code == 200
    assert harness.http.get(f"/api/sylvie/reports/{view['id']}").status_code == 200

    first = harness.transport.calls[-2]
    second = harness.transport.calls[-1]
    first_context, first_signature = decode_and_verify(first)
    second_context, second_signature = decode_and_verify(second)
    assert first_context["nonce"] != second_context["nonce"]
    assert first_signature != second_signature
    assert first.headers["x-sylvie-intake"] != second.headers["x-sylvie-intake"]


def test_successful_reply_is_recorded_then_followed_by_a_fresh_status_get(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)
    receipt_id = harness.database.only_report()["receipt_id"]
    clarification = prime_clarification(harness, view["id"])
    harness.transport.post_reply_receipt_response = (
        200,
        {"status": "in_progress", "clarification": None},
    )

    answer = "It was deployment dep-123 on the Pixel 8; the log ends at checksum validation."
    response = harness.http.post(
        f"/api/sylvie/reports/{view['id']}/clarification-reply",
        json={"clarificationId": clarification["id"], "text": answer},
    )
    assert response.status_code in {200, 201}, response.text
    refreshed = response.json()
    assert refreshed["status"] == "in_progress"
    assert refreshed["clarification"] is None
    assert len(refreshed["replies"]) == 1
    reply = refreshed["replies"][0]
    assert reply["clarificationId"] == clarification["id"]
    assert reply["question"] == QUESTION
    assert reply["askedAt"] == ASKED_AT
    assert reply["answerText"] == answer
    assert reply["answeredAt"]
    assert len(harness.database.replies) == 1

    reply_call = harness.transport.calls[-2]
    refresh_call = harness.transport.calls[-1]
    assert reply_call.method == "POST"
    assert reply_call.url == (
        f"{CONTROL_ORIGIN}/api/receipts/{receipt_id}/clarification-reply"
    )
    assert reply_call.json() == {
        "clarification_id": clarification["id"],
        "text": answer,
    }
    assert_common_context(
        reply_call,
        route=f"/receipts/{receipt_id}/clarification-reply",
    )
    assert refresh_call.method == "GET"
    assert refresh_call.url == f"{CONTROL_ORIGIN}/api/receipts/{receipt_id}"
    assert refresh_call.body == b""
    assert_common_context(refresh_call, route=f"/receipts/{receipt_id}")


def test_failed_upstream_reply_is_not_presented_or_stored_as_sent(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)
    clarification = prime_clarification(harness, view["id"])
    harness.transport.post_reply_receipt_response = (
        200,
        {"status": "in_progress", "clarification": None},
    )
    harness.transport.reply_response = (503, {"error": "temporarily unavailable"})

    response = harness.http.post(
        f"/api/sylvie/reports/{view['id']}/clarification-reply",
        json={"clarificationId": clarification["id"], "text": "A valid answer."},
    )
    assert response.status_code >= 400
    assert harness.database.replies == {}
    assert "sent" not in response.text.lower() or "not" in response.text.lower()
    assert harness.transport.calls[-1].url.endswith("/clarification-reply")
    assert harness.transport.receipt_response[1] is not None
    assert harness.transport.receipt_response[1]["status"] == "needs_clarification"


def test_answer_length_is_enforced_without_calling_sylvie(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)
    clarification = prime_clarification(harness, view["id"])
    calls_before_validation = len(harness.transport.calls)

    for invalid_text in ("", "x" * 4001):
        response = harness.http.post(
            f"/api/sylvie/reports/{view['id']}/clarification-reply",
            json={"clarificationId": clarification["id"], "text": invalid_text},
        )
        assert response.status_code in {400, 413, 422}
    assert len(harness.transport.calls) == calls_before_validation
    assert harness.database.replies == {}

    # The boundary itself is valid. Success is still followed by a refresh.
    harness.transport.post_reply_receipt_response = (
        200,
        {"status": "in_progress", "clarification": None},
    )
    accepted = harness.http.post(
        f"/api/sylvie/reports/{view['id']}/clarification-reply",
        json={"clarificationId": clarification["id"], "text": "x" * 4000},
    )
    assert accepted.status_code in {200, 201}, accepted.text
    stored_reply = next(iter(harness.database.replies.values()))
    assert len(stored_reply["answer_text"]) == 4000


def test_failed_ingest_is_never_marked_delivered(
    harness: RouterHarness,
) -> None:
    harness.transport.ingest_status = 503
    response = harness.http.post(
        "/api/sylvie/reports",
        json={
            "requestKind": "issue_report",
            "userText": "The desktop app hangs whenever I open the model page.",
            "route": "/feedback",
        },
    )
    assert response.status_code >= 400
    assert len(harness.transport.calls) == 1
    ingest_call = harness.transport.calls[0]
    assert ingest_call.method == "POST"
    assert ingest_call.url == f"{CONTROL_ORIGIN}/api/ingest/in-app"
    row = harness.database.only_report()
    assert row["delivery_status"] != "delivered"
    assert row["case_reference"] is None


def test_receipt_mismatch_is_not_accepted_as_delivery(
    harness: RouterHarness,
) -> None:
    def mismatched_receipt(call: RecordedCall) -> tuple[int, dict[str, Any]]:
        return 201, {
            "receiptAccepted": True,
            "receiptId": "a" * 32,
            "caseReference": "SHOULD-NOT-BE-STORED",
            "status": "received",
        }

    harness.transport.handler = mismatched_receipt
    response = harness.http.post(
        "/api/sylvie/reports",
        json={
            "requestKind": "issue_report",
            "userText": "A report whose upstream acknowledgement has the wrong receipt.",
            "route": "/feedback",
        },
    )
    assert response.status_code >= 400
    assert len(harness.transport.calls) == 1
    ingest_call = harness.transport.calls[0]
    assert ingest_call.method == "POST"
    assert ingest_call.url == f"{CONTROL_ORIGIN}/api/ingest/in-app"
    row = harness.database.only_report()
    assert row["delivery_status"] != "delivered"
    assert row["case_reference"] is None


def test_cross_user_report_access_is_404_and_does_not_call_upstream(
    harness: RouterHarness,
) -> None:
    view = submit_report(harness)
    calls_before_attack = len(harness.transport.calls)
    harness.current_user = make_user(
        USER_B_ID,
        account_id="attacker-account",
        role="attacker-role",
    )

    detail = harness.http.get(f"/api/sylvie/reports/{view['id']}")
    assert detail.status_code == 404

    listed = harness.http.get("/api/sylvie/reports")
    assert listed.status_code == 200
    payload = listed.json()
    reports = payload if isinstance(payload, list) else payload.get("reports", [])
    assert all(report["id"] != view["id"] for report in reports)

    reply = harness.http.post(
        f"/api/sylvie/reports/{view['id']}/clarification-reply",
        json={"clarificationId": "clarification-001", "text": "Not my report."},
    )
    assert reply.status_code == 404
    assert len(harness.transport.calls) == calls_before_attack


def test_report_text_bounds_are_checked_before_ingest(
    harness: RouterHarness,
) -> None:
    for invalid_text in ("short", "x" * 10001):
        response = harness.http.post(
            "/api/sylvie/reports",
            json={
                "requestKind": "issue_report",
                "userText": invalid_text,
                "route": "/feedback",
            },
        )
        assert response.status_code in {400, 413, 422}
    assert harness.transport.calls == []
    assert harness.database.reports == {}


def test_production_string_user_id_supports_the_complete_reporting_flow(
    production_auth_harness: tuple[RouterHarness, ProductionAuthentication],
) -> None:
    """The plain string returned by get_current_user owns and signs reports."""

    harness, authentication = production_auth_harness
    assert type(authentication.user) is str
    assert authentication.user == USER_A_ID

    initial = harness.http.get("/api/sylvie/reports")
    assert initial.status_code == 200, initial.text
    initial_payload = initial.json()
    initial_reports = (
        initial_payload
        if isinstance(initial_payload, list)
        else initial_payload.get("reports", [])
    )
    assert initial_reports == []
    assert harness.transport.calls == []

    view = submit_report(harness)
    row = harness.database.only_report()
    receipt_id = row["receipt_id"]
    assert str(row["user_id"]) == USER_A_ID
    assert row["delivery_status"] == "delivered"

    ingest_call = harness.transport.calls[-1]
    assert_common_context(
        ingest_call,
        route="/feedback",
        user=USER_A_ID,
        account=row["account_id"],
        role=row["signing_role"],
    )

    listed = harness.http.get("/api/sylvie/reports")
    assert listed.status_code == 200, listed.text
    listed_payload = listed.json()
    listed_reports = (
        listed_payload
        if isinstance(listed_payload, list)
        else listed_payload.get("reports", [])
    )
    assert [report["id"] for report in listed_reports] == [view["id"]]

    clarification = prime_clarification(harness, view["id"])
    status_call = harness.transport.calls[-1]
    assert status_call.method == "GET"
    assert status_call.url == f"{CONTROL_ORIGIN}/api/receipts/{receipt_id}"
    assert_common_context(
        status_call,
        route=f"/receipts/{receipt_id}",
        user=USER_A_ID,
        account=row["account_id"],
        role=row["signing_role"],
    )

    harness.transport.post_reply_receipt_response = (
        200,
        {"status": "in_progress", "clarification": None},
    )
    answer = "The plain string user id can answer this clarification correctly."
    reply_response = harness.http.post(
        f"/api/sylvie/reports/{view['id']}/clarification-reply",
        json={"clarificationId": clarification["id"], "text": answer},
    )
    assert reply_response.status_code in {200, 201}, reply_response.text
    reply_view = reply_response.json()
    assert reply_view["status"] == "in_progress"
    assert len(reply_view["replies"]) == 1
    assert reply_view["replies"][0]["answerText"] == answer

    stored_reply = next(iter(harness.database.replies.values()))
    assert str(stored_reply["report_id"]) == view["id"]
    reply_call = harness.transport.calls[-2]
    final_status_call = harness.transport.calls[-1]
    assert_common_context(
        reply_call,
        route=f"/receipts/{receipt_id}/clarification-reply",
        user=USER_A_ID,
        account=row["account_id"],
        role=row["signing_role"],
    )
    assert_common_context(
        final_status_call,
        route=f"/receipts/{receipt_id}",
        user=USER_A_ID,
        account=row["account_id"],
        role=row["signing_role"],
    )
    assert len(authentication.calls) >= 5


@pytest.mark.parametrize(
    "invalid_user",
    [
        pytest.param(None, id="none"),
        pytest.param("", id="empty"),
        pytest.param(" \t\r\n", id="whitespace"),
    ],
)
def test_production_auth_adapter_preserves_missing_user_id_401(
    production_auth_harness: tuple[RouterHarness, ProductionAuthentication],
    invalid_user: Any,
) -> None:
    harness, authentication = production_auth_harness
    authentication.user = invalid_user

    created = harness.http.post(
        "/api/sylvie/reports",
        json={
            "requestKind": "issue_report",
            "userText": "This request must not create a report without a user id.",
            "route": "/feedback",
        },
    )
    assert created.status_code == 401, created.text
    assert created.json()["detail"] == "The authenticated user has no stable id."

    listed = harness.http.get("/api/sylvie/reports")
    assert listed.status_code == 401, listed.text
    assert listed.json()["detail"] == "The authenticated user has no stable id."
    assert harness.transport.calls == []
    assert harness.database.reports == {}
    assert harness.database.replies == {}


def test_reporting_main_uses_real_dependencies_and_installs_routes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrapper reuses main's app, auth dependency, and startup-managed pool."""

    stub_main = types.ModuleType("main")
    stub_app = FastAPI()
    authentication_calls: list[str] = []
    database_calls: list[str] = []

    def get_current_user() -> str:
        authentication_calls.append("called")
        return USER_A_ID

    class StartupManagedPool:
        def acquire(self) -> None:
            database_calls.append("acquire")
            raise AssertionError("The database pool must not be acquired during import")

    database_pool = StartupManagedPool()

    # main.py exposes get_current_user and its startup-managed db_pool. It does
    # not expose either of the previously guessed get_db/get_db_connection
    # dependencies. The reporting wrapper must adapt this pool lazily instead.
    # Its authentication dependency returns a plain string, not an AuthUser.
    stub_main.app = stub_app
    stub_main.get_current_user = get_current_user
    stub_main.db_pool = database_pool

    previous_reporting_main = sys.modules.get("reporting_main")
    monkeypatch.setitem(sys.modules, "main", stub_main)
    monkeypatch.delitem(sys.modules, "reporting_main", raising=False)

    real_factory = sylvie_reporting.create_reporting_router
    factory_calls: list[tuple[Any, Any]] = []

    def router_factory_spy(
        auth_dependency: Any,
        database_dependency: Any = None,
        **kwargs: Any,
    ) -> Any:
        factory_calls.append((auth_dependency, database_dependency))
        return real_factory(auth_dependency, database_dependency, **kwargs)

    monkeypatch.setattr(
        sylvie_reporting,
        "create_reporting_router",
        router_factory_spy,
    )

    expected_methods = {
        "/api/sylvie/reports": {"GET", "POST"},
        "/api/sylvie/reports/{reportId}": {"GET"},
        "/api/sylvie/reports/{reportId}/clarification-reply": {"POST"},
    }
    openapi_operation_keys = {
        "get",
        "put",
        "post",
        "delete",
        "options",
        "head",
        "patch",
        "trace",
    }

    def installed_reporting_methods() -> dict[str, set[str]]:
        """Read reporting operations through FastAPI's public OpenAPI schema."""
        paths = stub_app.openapi()["paths"]
        return {
            path: {
                method.upper()
                for method in operations
                if method.lower() in openapi_operation_keys
            }
            for path, operations in paths.items()
            if path.startswith("/api/sylvie/")
        }

    def assert_adapter_binds_main_auth(reporting_main: Any) -> None:
        adapter = reporting_main.reporting_current_user
        user_parameter = inspect.signature(adapter).parameters["user"]
        assert user_parameter.default.dependency is get_current_user

    try:
        reporting_main = importlib.import_module("reporting_main")

        assert reporting_main.app is stub_app
        assert len(factory_calls) == 1
        assert factory_calls[0][0] is reporting_main.reporting_current_user
        assert_adapter_binds_main_auth(reporting_main)
        reporting_database = factory_calls[0][1]
        assert callable(reporting_database)
        assert reporting_database is not database_pool
        assert authentication_calls == []
        assert database_calls == []
        assert stub_app.state.sylvie_reporting_router_installed is True
        assert installed_reporting_methods() == expected_methods

        initial_route_count = len(stub_app.routes)

        # Both an explicit repeat installation and a module re-import must be
        # harmless, and neither may resolve or invoke the database dependency.
        reporting_main._install_reporting_router()
        importlib.reload(reporting_main)

        assert reporting_main.app is stub_app
        assert len(factory_calls) == 1
        assert_adapter_binds_main_auth(reporting_main)
        assert authentication_calls == []
        assert database_calls == []
        assert len(stub_app.routes) == initial_route_count
        assert installed_reporting_methods() == expected_methods
    finally:
        if previous_reporting_main is None:
            sys.modules.pop("reporting_main", None)
        else:
            sys.modules["reporting_main"] = previous_reporting_main
