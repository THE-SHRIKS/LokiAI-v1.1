"""Server-side SylvieAI in-app reporting.

The browser talks only to the router in this module. The Ed25519 private key
and every signed SylvieAI request stay on the LokiAI backend. LokiAI stores
receipt ownership and answer history, but SylvieAI remains the source of truth
for receipt status and clarification questions.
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
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, validator


REPORT_KINDS = {"issue_report", "change_request", "question"}
RECEIPT_STATUSES = {"received", "needs_clarification", "in_progress", "resolved"}
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
RECEIPT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class SylvieIntakeError(RuntimeError):
    """Base class for errors that can be shown as a reporting failure."""


class SylvieConfigurationError(SylvieIntakeError):
    """SylvieAI signing or endpoint configuration is absent or invalid."""


class SylvieUpstreamError(SylvieIntakeError):
    """SylvieAI could not be reached or returned an invalid response."""

    def __init__(self, message: str, *, upstream_status: Optional[int] = None) -> None:
        super().__init__(message)
        self.upstream_status = upstream_status


@dataclass(frozen=True)
class SigningIdentity:
    """The stable identity embedded in every signature for one receipt."""

    user: str
    account: str
    role: str


@dataclass(frozen=True)
class IntakeTransportResponse:
    """Small response type tests and custom transports may return."""

    status_code: int
    content: bytes = b""


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _validate_identity_string(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise SylvieConfigurationError(
            f"SylvieAI signing identity requires a non-empty {name} of at most 256 characters."
        )
    if CONTROL_RE.search(value):
        raise SylvieConfigurationError(
            f"SylvieAI signing identity field {name} contains control characters."
        )
    return value


def _validate_route(route: Any) -> str:
    if (
        not isinstance(route, str)
        or not route.startswith("/")
        or len(route) > 2048
        or CONTROL_RE.search(route)
    ):
        raise SylvieConfigurationError("A SylvieAI context route must be a valid absolute path.")
    return route


def _validate_origin(name: str, value: Optional[str]) -> str:
    if not value:
        raise SylvieConfigurationError(f"SylvieAI reporting is not configured: missing {name}.")
    candidate = value.strip().rstrip("/")
    parsed = urlsplit(candidate)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise SylvieConfigurationError(f"{name} must be an HTTP(S) origin without a path.")
    return candidate


class SylvieIntakeClient:
    """Sign and send requests according to the SylvieAI intake contract.

    Production configuration is read from the server environment. The direct
    value and transport arguments exist for isolated tests; no credentials are
    written anywhere or included in exceptions.
    """

    def __init__(
        self,
        *,
        environ: Optional[Mapping[str, str]] = None,
        transport: Any = None,
        timeout_seconds: float = 10.0,
        clock: Callable[[], float] = time.time,
        nonce_factory: Optional[Callable[[], str]] = None,
        control_origin: Optional[str] = None,
        workspace_id: Optional[str] = None,
        app_origin: Optional[str] = None,
        key_id: Optional[str] = None,
        private_key_pem: Optional[str] = None,
        private_key: Optional[Ed25519PrivateKey] = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._environ = os.environ if environ is None else environ
        self._transport = transport
        self._timeout_seconds = float(timeout_seconds)
        self._clock = clock
        self._nonce_factory = nonce_factory or (lambda: secrets.token_urlsafe(24))
        self._direct_values = {
            "SYLVIE_CONTROL_ORIGIN": control_origin,
            "SYLVIE_WORKSPACE_ID": workspace_id,
            "SYLVIE_APP_ORIGIN": app_origin,
            "SYLVIE_INTAKE_KEY_ID": key_id,
            "SYLVIE_INTAKE_PRIVATE_KEY_PEM": private_key_pem,
        }
        self._private_key = private_key

    def _value(self, name: str) -> Optional[str]:
        direct = self._direct_values.get(name)
        if direct is not None:
            return direct
        return self._environ.get(name)

    def _required_identity_value(self, name: str) -> str:
        value = self._value(name)
        if value is None or value == "":
            raise SylvieConfigurationError(
                f"SylvieAI reporting is not configured: missing {name}."
            )
        return _validate_identity_string(name, value)

    def _get_private_key(self) -> Ed25519PrivateKey:
        if self._private_key is not None:
            if not isinstance(self._private_key, Ed25519PrivateKey):
                raise SylvieConfigurationError(
                    "The configured SylvieAI signing key is not an Ed25519 private key."
                )
            return self._private_key

        pem = self._value("SYLVIE_INTAKE_PRIVATE_KEY_PEM")
        if not pem:
            raise SylvieConfigurationError(
                "SylvieAI reporting is not configured: missing "
                "SYLVIE_INTAKE_PRIVATE_KEY_PEM."
            )
        try:
            pem_bytes = pem.replace("\\n", "\n").encode("utf-8")
            key = serialization.load_pem_private_key(pem_bytes, password=None)
        except Exception:
            raise SylvieConfigurationError(
                "SYLVIE_INTAKE_PRIVATE_KEY_PEM is not a valid Ed25519 PKCS#8 private key."
            ) from None
        if not isinstance(key, Ed25519PrivateKey):
            raise SylvieConfigurationError(
                "SYLVIE_INTAKE_PRIVATE_KEY_PEM must contain an Ed25519 private key."
            )
        self._private_key = key
        return key

    def _configuration(self) -> Tuple[str, str, str, str]:
        control_origin = _validate_origin(
            "SYLVIE_CONTROL_ORIGIN", self._value("SYLVIE_CONTROL_ORIGIN")
        )
        app_origin = _validate_origin("SYLVIE_APP_ORIGIN", self._value("SYLVIE_APP_ORIGIN"))
        workspace = self._required_identity_value("SYLVIE_WORKSPACE_ID")
        kid = self._required_identity_value("SYLVIE_INTAKE_KEY_ID")
        return control_origin, app_origin, workspace, kid

    @staticmethod
    def _coerce_identity(identity: SigningIdentity) -> SigningIdentity:
        if isinstance(identity, SigningIdentity):
            return identity
        if isinstance(identity, Mapping):
            return SigningIdentity(
                user=str(identity["user"]),
                account=str(identity["account"]),
                role=str(identity["role"]),
            )
        raise TypeError("identity must be a SigningIdentity")

    def _signed_headers(
        self,
        *,
        identity: SigningIdentity,
        route: str,
        body: bytes,
    ) -> Dict[str, str]:
        _, app_origin, workspace, kid = self._configuration()
        identity = self._coerce_identity(identity)
        user = _validate_identity_string("user", identity.user)
        account = _validate_identity_string("account", identity.account)
        role = _validate_identity_string("role", identity.role)
        route = _validate_route(route)

        nonce = self._nonce_factory()
        if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
            raise SylvieConfigurationError(
                "The SylvieAI nonce factory must return 16-128 allowed characters."
            )

        iat = int(self._clock())
        context = {
            "workspace": workspace,
            "user": user,
            "account": account,
            "role": role,
            "kid": kid,
            "origin": app_origin,
            "route": route,
            "purpose": "intake",
            "audience": "sylvie.customer-signal.v1",
            "iat": iat,
            "exp": iat + 300,
            "nonce": nonce,
            "body_hash": hashlib.sha256(body).hexdigest(),
        }
        canonical_context = _canonical_json_bytes(context)
        signature = self._get_private_key().sign(canonical_context)
        envelope = {
            "context": context,
            "signature": _base64url(signature),
        }
        return {
            "x-sylvie-intake": _base64url(_canonical_json_bytes(envelope)),
            "content-type": "application/json",
        }

    async def _perform_transport(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> Any:
        if self._transport is None:
            try:
                import httpx
            except ImportError:
                raise SylvieUpstreamError(
                    "The backend HTTP transport for SylvieAI is unavailable."
                ) from None

            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as client:
                return await client.request(
                    method,
                    url,
                    headers=dict(headers),
                    content=body,
                )

        request = getattr(self._transport, "request", None)
        if request is not None:
            return await _maybe_await(
                request(method, url, headers=dict(headers), content=body)
            )
        if callable(self._transport):
            return await _maybe_await(
                self._transport(method, url, headers=dict(headers), content=body)
            )
        raise SylvieConfigurationError("The configured SylvieAI transport is invalid.")

    async def _request(
        self,
        *,
        method: str,
        path: str,
        context_route: str,
        identity: SigningIdentity,
        body_value: Any,
        expected_status: int,
    ) -> Any:
        control_origin, _, _, _ = self._configuration()
        body = b"" if body_value is _EMPTY_BODY else _canonical_json_bytes(body_value)
        headers = self._signed_headers(
            identity=identity,
            route=context_route,
            body=body,
        )
        try:
            raw_response = await asyncio.wait_for(
                self._perform_transport(
                    method,
                    control_origin + path,
                    headers,
                    body,
                ),
                timeout=self._timeout_seconds + 1.0,
            )
        except SylvieIntakeError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            raise SylvieUpstreamError("SylvieAI did not respond before the request timeout.") from None
        except Exception:
            raise SylvieUpstreamError("SylvieAI could not be reached.") from None

        status_code: int
        payload: Any
        if isinstance(raw_response, tuple) and len(raw_response) == 2:
            status_code = int(raw_response[0])
            payload = raw_response[1]
        else:
            try:
                status_code = int(raw_response.status_code)
            except Exception:
                raise SylvieUpstreamError("The SylvieAI transport returned an invalid response.") from None
            if hasattr(raw_response, "content"):
                payload = raw_response.content
            elif isinstance(raw_response, Mapping) and "content" in raw_response:
                payload = raw_response["content"]
            elif hasattr(raw_response, "json"):
                try:
                    payload = await _maybe_await(raw_response.json())
                except Exception:
                    payload = b""
            else:
                payload = b""

        if status_code != expected_status:
            raise SylvieUpstreamError(
                f"SylvieAI returned HTTP {status_code}.",
                upstream_status=status_code,
            )

        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        if isinstance(payload, (bytes, bytearray)):
            if not payload:
                return None
            try:
                return json.loads(bytes(payload).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise SylvieUpstreamError(
                    "SylvieAI returned a success response with invalid JSON."
                ) from None
        return payload

    async def ingest_report(
        self,
        *,
        identity: SigningIdentity,
        app_route: str,
        request_id: str,
        receipt_id: str,
        request_kind: str,
        user_text: str,
    ) -> Mapping[str, Any]:
        if not REQUEST_ID_RE.fullmatch(request_id):
            raise ValueError("Invalid SylvieAI requestId")
        if not RECEIPT_ID_RE.fullmatch(receipt_id):
            raise ValueError("Invalid SylvieAI receiptId")
        if request_kind not in REPORT_KINDS:
            raise ValueError("Invalid SylvieAI requestKind")
        if not isinstance(user_text, str) or not 8 <= len(user_text) <= 10000:
            raise ValueError("SylvieAI report text must contain 8-10000 characters")

        # Exactly these five fields are hashed and transmitted.
        body = {
            "requestId": request_id,
            "receiptId": receipt_id,
            "requestKind": request_kind,
            "userText": user_text,
            "consentState": "granted",
        }
        payload = await self._request(
            method="POST",
            path="/api/ingest/in-app",
            context_route=app_route,
            identity=identity,
            body_value=body,
            expected_status=201,
        )
        if not isinstance(payload, Mapping):
            raise SylvieUpstreamError("SylvieAI intake returned a non-object response.")
        return payload

    async def get_receipt(
        self,
        *,
        identity: SigningIdentity,
        receipt_id: str,
    ) -> Mapping[str, Any]:
        if not RECEIPT_ID_RE.fullmatch(receipt_id):
            raise ValueError("Invalid SylvieAI receiptId")
        payload = await self._request(
            method="GET",
            path=f"/api/receipts/{receipt_id}",
            context_route=f"/receipts/{receipt_id}",
            identity=identity,
            body_value=_EMPTY_BODY,
            expected_status=200,
        )
        if not isinstance(payload, Mapping):
            raise SylvieUpstreamError("SylvieAI receipt status returned a non-object response.")
        return payload

    async def send_clarification_reply(
        self,
        *,
        identity: SigningIdentity,
        receipt_id: str,
        clarification_id: str,
        text: str,
    ) -> Any:
        if not RECEIPT_ID_RE.fullmatch(receipt_id):
            raise ValueError("Invalid SylvieAI receiptId")
        if (
            not isinstance(clarification_id, str)
            or not clarification_id
            or len(clarification_id) > 256
            or CONTROL_RE.search(clarification_id)
        ):
            raise ValueError("Invalid SylvieAI clarification id")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("A clarification answer must be non-empty and at most 4000 characters")

        # Exactly these two fields are hashed and transmitted.
        body = {"clarification_id": clarification_id, "text": text}
        return await self._request(
            method="POST",
            path=f"/api/receipts/{receipt_id}/clarification-reply",
            context_route=f"/receipts/{receipt_id}/clarification-reply",
            identity=identity,
            body_value=body,
            expected_status=201,
        )


_EMPTY_BODY = object()


class ReportCreateRequest(BaseModel):
    requestKind: str
    userText: str = Field(..., min_length=8, max_length=10000)
    route: str = Field(..., min_length=1, max_length=2048)

    @validator("requestKind")
    def validate_request_kind(cls, value: str) -> str:
        if value not in REPORT_KINDS:
            raise ValueError("requestKind must be issue_report, change_request, or question")
        return value

    @validator("userText")
    def validate_report_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Report text cannot be blank")
        return value

    @validator("route")
    def validate_app_route(cls, value: str) -> str:
        if not value.startswith("/") or CONTROL_RE.search(value):
            raise ValueError("route must be an absolute application path")
        return value

    class Config:
        extra = "forbid"


# A descriptive alias for callers that use verb-first model names.
CreateReportRequest = ReportCreateRequest


class ClarificationReplyRequest(BaseModel):
    clarificationId: str = Field(..., min_length=1, max_length=256)
    text: str = Field(..., min_length=1, max_length=4000)

    @validator("clarificationId")
    def validate_clarification_id(cls, value: str) -> str:
        if CONTROL_RE.search(value):
            raise ValueError("Invalid clarification id")
        return value

    @validator("text")
    def validate_answer_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Answer text cannot be blank")
        return value

    class Config:
        extra = "forbid"


class ClarificationView(BaseModel):
    id: str
    question: str
    asked_at: str


class ReportReplyView(BaseModel):
    clarificationId: str
    question: str
    askedAt: str
    answerText: str
    answeredAt: str


class ReportMessageView(BaseModel):
    id: str
    kind: str = "answer"
    text: str
    sent_at: str


class ReportView(BaseModel):
    id: str
    requestKind: str
    userText: str
    route: str
    caseReference: Optional[str]
    status: str
    clarification: Optional[ClarificationView]
    replies: List[ReportReplyView]
    createdAt: str
    messages: List[ReportMessageView] = Field(default_factory=list)


class ReportingRepository(Protocol):
    """Persistence interface used by the router and straightforward to fake."""

    def create_report(self, record: Mapping[str, Any]) -> Awaitable[Mapping[str, Any]]:
        ...

    def mark_delivery(
        self,
        report_id: str,
        user_id: str,
        delivery_status: str,
        case_reference: Optional[str],
        status: Optional[str],
    ) -> Awaitable[Optional[Mapping[str, Any]]]:
        ...

    def list_reports(self, user_id: str) -> Awaitable[Sequence[Mapping[str, Any]]]:
        ...

    def get_report(
        self, report_id: str, user_id: str
    ) -> Awaitable[Optional[Mapping[str, Any]]]:
        ...

    def update_receipt(
        self,
        report_id: str,
        user_id: str,
        status: str,
        last_clarification_id: Optional[str],
    ) -> Awaitable[Optional[Mapping[str, Any]]]:
        ...

    def list_replies(
        self, report_id: str, user_id: str
    ) -> Awaitable[Sequence[Mapping[str, Any]]]:
        ...

    def record_reply(
        self, record: Mapping[str, Any], user_id: str
    ) -> Awaitable[Optional[Mapping[str, Any]]]:
        ...


def _row_mapping(row: Any) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    if isinstance(row, Mapping):
        return dict(row)
    try:
        return dict(row)
    except (TypeError, ValueError):
        raise TypeError("The reporting database returned a row that cannot be mapped") from None


def _uuid_parameter(value: Any) -> Any:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return value


def _timestamp_parameter(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return value


class PostgresReportingRepository:
    """Repository for an asyncpg pool/connection or a DB-API connection.

    A per-request psycopg connection can be supplied through FastAPI's existing
    database dependency. A global asyncpg pool can be supplied directly.
    """

    def __init__(self, database: Any) -> None:
        self.database = database

    def _uses_asyncpg_style(self) -> bool:
        fetchrow = getattr(self.database, "fetchrow", None)
        return fetchrow is not None and (
            inspect.iscoroutinefunction(fetchrow)
            or not hasattr(self.database, "cursor")
        )

    async def _run(
        self,
        kind: str,
        query: str,
        parameters: Sequence[Any],
        *,
        write: bool,
    ) -> Any:
        if self._uses_asyncpg_style():
            if kind == "one":
                row = await self.database.fetchrow(query, *parameters)
                return _row_mapping(row)
            rows = await self.database.fetch(query, *parameters)
            return [_row_mapping(row) for row in rows]
        return await asyncio.to_thread(
            self._run_dbapi,
            kind,
            query,
            list(parameters),
            write,
        )

    def _run_dbapi(
        self,
        kind: str,
        query: str,
        parameters: List[Any],
        write: bool,
    ) -> Any:
        connection = self.database
        owns_connection = False
        if not hasattr(connection, "cursor") and callable(connection):
            connection = connection()
            owns_connection = True
        if not hasattr(connection, "cursor"):
            raise TypeError(
                "The reporting database adapter must be an asyncpg pool/connection "
                "or provide a DB-API cursor"
            )

        ordered_parameters: List[Any] = []

        def replace_placeholder(match: re.Match) -> str:
            index = int(match.group(0)[1:]) - 1
            value = parameters[index]
            ordered_parameters.append(str(value) if isinstance(value, uuid.UUID) else value)
            return "%s"

        dbapi_query = re.sub(r"\$\d+", replace_placeholder, query)
        cursor = connection.cursor()
        try:
            cursor.execute(dbapi_query, tuple(ordered_parameters))
            if kind == "one":
                row = cursor.fetchone()
                rows = [] if row is None else [row]
            else:
                rows = cursor.fetchall()
            if write and hasattr(connection, "commit"):
                connection.commit()

            description = cursor.description or []
            names = [column[0] for column in description]
            mapped: List[Dict[str, Any]] = []
            for row in rows:
                if isinstance(row, Mapping):
                    mapped.append(dict(row))
                else:
                    mapped.append(dict(zip(names, row)))
            if kind == "one":
                return mapped[0] if mapped else None
            return mapped
        except Exception:
            if write and hasattr(connection, "rollback"):
                connection.rollback()
            raise
        finally:
            cursor.close()
            if owns_connection and hasattr(connection, "close"):
                connection.close()

    async def create_report(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        native = self._uses_asyncpg_style()
        report_id = _uuid_parameter(record["id"]) if native else str(record["id"])
        user_id = _uuid_parameter(record["user_id"]) if native else str(record["user_id"])
        query = """
            INSERT INTO sylvie_reports (
                id, user_id, account_id, signing_role, request_id, receipt_id,
                request_kind, user_text, app_route, delivery_status
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            RETURNING *
        """
        row = await self._run(
            "one",
            query,
            [
                report_id,
                user_id,
                record["account_id"],
                record["signing_role"],
                record["request_id"],
                record["receipt_id"],
                record["request_kind"],
                record["user_text"],
                record["app_route"],
                record.get("delivery_status", "pending"),
            ],
            write=True,
        )
        if row is None:
            raise RuntimeError("The new reporting receipt could not be read back")
        return row

    async def mark_delivery(
        self,
        report_id: str,
        user_id: str,
        delivery_status: str,
        case_reference: Optional[str],
        status: Optional[str],
    ) -> Optional[Mapping[str, Any]]:
        native = self._uses_asyncpg_style()
        query = """
            UPDATE sylvie_reports
               SET delivery_status = $3,
                   case_reference = $4,
                   status = $5,
                   updated_at = NOW()
             WHERE id = $1 AND user_id = $2
            RETURNING *
        """
        return await self._run(
            "one",
            query,
            [
                _uuid_parameter(report_id) if native else report_id,
                _uuid_parameter(user_id) if native else user_id,
                delivery_status,
                case_reference,
                status,
            ],
            write=True,
        )

    async def list_reports(self, user_id: str) -> Sequence[Mapping[str, Any]]:
        native = self._uses_asyncpg_style()
        return await self._run(
            "many",
            """
                SELECT * FROM sylvie_reports
                 WHERE user_id = $1
                 ORDER BY created_at DESC
            """,
            [_uuid_parameter(user_id) if native else user_id],
            write=False,
        )

    async def get_report(
        self, report_id: str, user_id: str
    ) -> Optional[Mapping[str, Any]]:
        native = self._uses_asyncpg_style()
        return await self._run(
            "one",
            """
                SELECT * FROM sylvie_reports
                 WHERE id = $1 AND user_id = $2
            """,
            [
                _uuid_parameter(report_id) if native else report_id,
                _uuid_parameter(user_id) if native else user_id,
            ],
            write=False,
        )

    async def update_receipt(
        self,
        report_id: str,
        user_id: str,
        status: str,
        last_clarification_id: Optional[str],
    ) -> Optional[Mapping[str, Any]]:
        native = self._uses_asyncpg_style()
        return await self._run(
            "one",
            """
                UPDATE sylvie_reports
                   SET status = $3,
                       last_clarification_id = $4,
                       updated_at = NOW()
                 WHERE id = $1 AND user_id = $2
                RETURNING *
            """,
            [
                _uuid_parameter(report_id) if native else report_id,
                _uuid_parameter(user_id) if native else user_id,
                status,
                last_clarification_id,
            ],
            write=True,
        )

    async def list_replies(
        self, report_id: str, user_id: str
    ) -> Sequence[Mapping[str, Any]]:
        native = self._uses_asyncpg_style()
        return await self._run(
            "many",
            """
                SELECT reply.*
                  FROM sylvie_report_replies AS reply
                  JOIN sylvie_reports AS report ON report.id = reply.report_id
                 WHERE reply.report_id = $1 AND report.user_id = $2
                 ORDER BY reply.answered_at ASC
            """,
            [
                _uuid_parameter(report_id) if native else report_id,
                _uuid_parameter(user_id) if native else user_id,
            ],
            write=False,
        )

    async def record_reply(
        self, record: Mapping[str, Any], user_id: str
    ) -> Optional[Mapping[str, Any]]:
        native = self._uses_asyncpg_style()
        asked_at = record["asked_at"]
        query = """
            INSERT INTO sylvie_report_replies (
                id, report_id, clarification_id, question, asked_at, answer_text
            )
            SELECT $1, $2, $3, $4, $5, $6
             WHERE EXISTS (
                   SELECT 1 FROM sylvie_reports
                    WHERE id = $2 AND user_id = $7
             )
            RETURNING *
        """
        return await self._run(
            "one",
            query,
            [
                _uuid_parameter(record["id"]) if native else str(record["id"]),
                _uuid_parameter(record["report_id"]) if native else record["report_id"],
                record["clarification_id"],
                record["question"],
                _timestamp_parameter(asked_at) if native else asked_at,
                record["answer_text"],
                _uuid_parameter(user_id) if native else user_id,
            ],
            write=True,
        )


_REPOSITORY_METHODS = (
    "create_report",
    "mark_delivery",
    "list_reports",
    "get_report",
    "update_receipt",
    "list_replies",
    "record_reply",
)


def _is_repository(value: Any) -> bool:
    return value is not None and all(
        callable(getattr(value, method, None)) for method in _REPOSITORY_METHODS
    )


async def _store_call(store: Any, method: str, *args: Any, **kwargs: Any) -> Any:
    return await _maybe_await(getattr(store, method)(*args, **kwargs))


def _user_field(user: Any, *names: str) -> Any:
    for name in names:
        if isinstance(user, Mapping) and name in user:
            value = user[name]
        else:
            value = getattr(user, name, None)
        if value is not None:
            return value
    return None


def _authenticated_signing_parts(user: Any) -> Tuple[str, str, str]:
    user_value = _user_field(user, "id", "user_id", "sub")
    if user_value is None:
        raise HTTPException(status_code=401, detail="The authenticated user has no stable id.")
    user_id = str(user_value)
    account_value = _user_field(user, "account_id", "accountId")
    if isinstance(account_value, Mapping):
        account_value = account_value.get("id")
    # LokiAI's account is the user account when no separate tenant id exists.
    account_id = str(account_value if account_value is not None else user_id)
    role_value = _user_field(user, "signing_role", "role")
    role = str(role_value if role_value else "user")
    return user_id, account_id, role


def _stored_identity(row: Mapping[str, Any]) -> SigningIdentity:
    return SigningIdentity(
        user=str(row["user_id"]),
        account=str(row["account_id"]),
        role=str(row["signing_role"]),
    )


def _iso_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return (
            datetime.fromtimestamp(value, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
    return ""


def _report_view(
    row: Mapping[str, Any],
    replies: Sequence[Mapping[str, Any]],
    clarification: Optional[ClarificationView] = None,
    messages: Sequence[ReportMessageView] = (),
) -> ReportView:
    reply_views = [
        ReportReplyView(
            clarificationId=str(reply["clarification_id"]),
            question=str(reply["question"]),
            askedAt=_iso_timestamp(reply.get("asked_at")),
            answerText=str(reply["answer_text"]),
            answeredAt=_iso_timestamp(reply.get("answered_at")),
        )
        for reply in replies
    ]
    case_reference = row.get("case_reference")
    return ReportView(
        id=str(row["id"]),
        requestKind=str(row["request_kind"]),
        userText=str(row["user_text"]),
        route=str(row["app_route"]),
        caseReference=str(case_reference) if case_reference is not None else None,
        status=str(row.get("status") or row.get("delivery_status") or "pending"),
        clarification=clarification,
        replies=reply_views,
        createdAt=_iso_timestamp(row.get("created_at")),
        messages=list(messages),
    )


def _parse_ingest_response(
    payload: Mapping[str, Any], receipt_id: str
) -> Tuple[str, str]:
    if payload.get("receiptAccepted") is not True:
        raise SylvieUpstreamError("SylvieAI did not accept the report receipt.")
    if payload.get("receiptId") != receipt_id:
        raise SylvieUpstreamError("SylvieAI acknowledged a different report receipt.")
    case_reference = payload.get("caseReference")
    status = payload.get("status")
    if not isinstance(case_reference, str) or not case_reference:
        raise SylvieUpstreamError("SylvieAI intake omitted the case reference.")
    if not isinstance(status, str) or status not in RECEIPT_STATUSES:
        raise SylvieUpstreamError("SylvieAI intake returned an invalid receipt status.")
    return case_reference, status


def _parse_receipt_response(
    payload: Mapping[str, Any]
) -> Tuple[str, Optional[ClarificationView], List[ReportMessageView]]:
    status = payload.get("status")
    if not isinstance(status, str) or status not in RECEIPT_STATUSES:
        raise SylvieUpstreamError("SylvieAI returned an invalid receipt status.")

    raw_messages = payload.get("messages")
    messages: List[ReportMessageView] = []
    if raw_messages is not None:
        if isinstance(raw_messages, (str, bytes, bytearray)) or not isinstance(
            raw_messages, Sequence
        ):
            raise SylvieUpstreamError("SylvieAI returned invalid receipt messages.")
        for raw_message in raw_messages:
            if not isinstance(raw_message, Mapping):
                raise SylvieUpstreamError("SylvieAI returned an invalid receipt message.")
            message_id = raw_message.get("id")
            kind = raw_message.get("kind")
            text = raw_message.get("text")
            sent_at = raw_message.get("sent_at")
            if (
                not isinstance(message_id, str)
                or not message_id
                or kind != "answer"
                or not isinstance(text, str)
                or not isinstance(sent_at, str)
                or not sent_at
            ):
                raise SylvieUpstreamError("SylvieAI returned an incomplete receipt message.")
            messages.append(
                ReportMessageView(
                    id=message_id,
                    kind=kind,
                    text=text,
                    sent_at=sent_at,
                )
            )
    # Sorting is stable, so messages with equal timestamps keep receipt order.
    messages = sorted(messages, key=lambda message: message.sent_at)

    raw_clarification = payload.get("clarification")
    if raw_clarification is None:
        return status, None, messages
    if not isinstance(raw_clarification, Mapping):
        raise SylvieUpstreamError("SylvieAI returned an invalid clarification.")
    clarification_id = raw_clarification.get("id")
    question = raw_clarification.get("question")
    asked_at = raw_clarification.get("asked_at")
    if (
        not isinstance(clarification_id, str)
        or not clarification_id
        or not isinstance(question, str)
        or not isinstance(asked_at, str)
        or not asked_at
    ):
        raise SylvieUpstreamError("SylvieAI returned an incomplete clarification.")
    clarification_view = ClarificationView(
        id=clarification_id,
        question=question,
        asked_at=asked_at,
    )
    return status, clarification_view, messages


def _http_error_for_sylvie(error: SylvieIntakeError) -> HTTPException:
    if isinstance(error, SylvieConfigurationError):
        # Configuration errors name settings, never their values or key material.
        return HTTPException(status_code=503, detail=str(error))
    return HTTPException(
        status_code=502,
        detail=f"SylvieAI reporting synchronization failed: {error}",
    )


def create_reporting_router(
    get_current_user: Callable[..., Any],
    database: Any = None,
    *,
    intake_client: Optional[SylvieIntakeClient] = None,
    repository: Optional[ReportingRepository] = None,
) -> APIRouter:
    """Create the reporting router on the existing app's auth and DB adapters."""

    if not callable(get_current_user):
        raise TypeError("get_current_user must be the existing authentication dependency")

    client = intake_client or SylvieIntakeClient()
    fixed_repository = repository
    if fixed_repository is None and _is_repository(database):
        fixed_repository = database

    if fixed_repository is not None or not callable(database) or hasattr(database, "cursor"):

        async def database_dependency() -> Any:
            return database

    else:
        # Supports the existing generator/async-generator FastAPI DB dependency.
        database_dependency = database

    def store_for(database_value: Any) -> Any:
        if fixed_repository is not None:
            return fixed_repository
        if _is_repository(database_value):
            return database_value
        if database_value is None:
            raise HTTPException(status_code=503, detail="Reporting storage is not configured.")
        return PostgresReportingRepository(database_value)

    async def replies_for(store: Any, row: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
        replies = await _store_call(
            store,
            "list_replies",
            str(row["id"]),
            str(row["user_id"]),
        )
        return replies or []

    async def refresh_view(store: Any, row: Mapping[str, Any]) -> ReportView:
        receipt = await client.get_receipt(
            identity=_stored_identity(row),
            receipt_id=str(row["receipt_id"]),
        )
        status, clarification, messages = _parse_receipt_response(receipt)
        updated = await _store_call(
            store,
            "update_receipt",
            str(row["id"]),
            str(row["user_id"]),
            status,
            clarification.id if clarification is not None else None,
        )
        merged = dict(row)
        if updated is not None:
            merged.update(dict(updated))
        merged["status"] = status
        merged["last_clarification_id"] = (
            clarification.id if clarification is not None else None
        )
        replies = await replies_for(store, merged)
        return _report_view(merged, replies, clarification, messages)

    router = APIRouter(tags=["SylvieAI reporting"])

    @router.post(
        "/api/sylvie/reports",
        response_model=ReportView,
        status_code=201,
    )
    async def create_report(
        payload: ReportCreateRequest,
        current_user: Any = Depends(get_current_user),
        database_value: Any = Depends(database_dependency),
    ) -> ReportView:
        store = store_for(database_value)
        user_id, account_id, signing_role = _authenticated_signing_parts(current_user)
        now = datetime.now(timezone.utc)
        record: Dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "account_id": account_id,
            "signing_role": signing_role,
            "request_id": "req_" + secrets.token_urlsafe(24),
            "receipt_id": "rcpt_" + secrets.token_urlsafe(32),
            "request_kind": payload.requestKind,
            "user_text": payload.userText,
            "app_route": payload.route,
            "case_reference": None,
            "delivery_status": "pending",
            "status": None,
            "last_clarification_id": None,
            "created_at": now,
            "updated_at": now,
        }
        inserted = await _store_call(store, "create_report", record)
        row = dict(record)
        if inserted is not None:
            row.update(dict(inserted))

        identity = SigningIdentity(
            user=user_id,
            account=account_id,
            role=signing_role,
        )
        try:
            response = await client.ingest_report(
                identity=identity,
                app_route=payload.route,
                request_id=row["request_id"],
                receipt_id=row["receipt_id"],
                request_kind=payload.requestKind,
                user_text=payload.userText,
            )
            case_reference, status = _parse_ingest_response(
                response,
                row["receipt_id"],
            )
        except SylvieIntakeError as error:
            try:
                await _store_call(
                    store,
                    "mark_delivery",
                    str(row["id"]),
                    user_id,
                    "failed",
                    None,
                    None,
                )
            except Exception:
                # Preserve the actionable intake error. A pending/failed local
                # row is never presented as a successfully delivered report.
                pass
            raise _http_error_for_sylvie(error) from None

        delivered = await _store_call(
            store,
            "mark_delivery",
            str(row["id"]),
            user_id,
            "delivered",
            case_reference,
            status,
        )
        if delivered is not None:
            row.update(dict(delivered))
        row.update(
            {
                "delivery_status": "delivered",
                "case_reference": case_reference,
                "status": status,
            }
        )
        replies = await replies_for(store, row)
        return _report_view(row, replies, None)

    @router.get("/api/sylvie/reports", response_model=List[ReportView])
    async def list_reports(
        current_user: Any = Depends(get_current_user),
        database_value: Any = Depends(database_dependency),
    ) -> List[ReportView]:
        store = store_for(database_value)
        user_id, _, _ = _authenticated_signing_parts(current_user)
        rows = await _store_call(store, "list_reports", user_id)
        views: List[ReportView] = []
        for raw_row in rows or []:
            row = {"user_id": user_id}
            row.update(dict(raw_row))
            replies = await replies_for(store, row)
            # The selected thread is refreshed through its detail endpoint;
            # list responses contain cached status and real answer history only.
            views.append(_report_view(row, replies, None))
        return views

    @router.get("/api/sylvie/reports/{reportId}", response_model=ReportView)
    async def get_report(
        reportId: str,
        current_user: Any = Depends(get_current_user),
        database_value: Any = Depends(database_dependency),
    ) -> ReportView:
        store = store_for(database_value)
        user_id, _, _ = _authenticated_signing_parts(current_user)
        row = await _store_call(store, "get_report", reportId, user_id)
        if row is None:
            # The same response is used for absent and other users' reports.
            raise HTTPException(status_code=404, detail="Report not found.")
        row = dict(row)
        if row.get("delivery_status") != "delivered":
            replies = await replies_for(store, row)
            return _report_view(row, replies, None)
        try:
            return await refresh_view(store, row)
        except SylvieIntakeError as error:
            raise _http_error_for_sylvie(error) from None

    @router.post(
        "/api/sylvie/reports/{reportId}/clarification-reply",
        response_model=ReportView,
    )
    async def answer_clarification(
        reportId: str,
        payload: ClarificationReplyRequest,
        current_user: Any = Depends(get_current_user),
        database_value: Any = Depends(database_dependency),
    ) -> ReportView:
        store = store_for(database_value)
        user_id, _, _ = _authenticated_signing_parts(current_user)
        row = await _store_call(store, "get_report", reportId, user_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Report not found.")
        row = dict(row)
        if row.get("delivery_status") != "delivered":
            raise HTTPException(
                status_code=409,
                detail="This report has not been delivered to SylvieAI.",
            )

        try:
            # Fetch the live question rather than trusting a cached id. This
            # also supplies the verbatim question stored with the answer.
            receipt = await client.get_receipt(
                identity=_stored_identity(row),
                receipt_id=str(row["receipt_id"]),
            )
            status, clarification, _ = _parse_receipt_response(receipt)
            updated = await _store_call(
                store,
                "update_receipt",
                str(row["id"]),
                user_id,
                status,
                clarification.id if clarification is not None else None,
            )
            if updated is not None:
                row.update(dict(updated))
            row["status"] = status

            if clarification is None or clarification.id != payload.clarificationId:
                raise HTTPException(
                    status_code=409,
                    detail="This clarification is no longer the current SylvieAI question.",
                )

            existing_replies = await replies_for(store, row)
            if any(
                str(reply.get("clarification_id")) == payload.clarificationId
                for reply in existing_replies
            ):
                raise HTTPException(
                    status_code=409,
                    detail="This clarification has already been answered.",
                )

            await client.send_clarification_reply(
                identity=_stored_identity(row),
                receipt_id=str(row["receipt_id"]),
                clarification_id=payload.clarificationId,
                text=payload.text,
            )

            # No answer row is created unless SylvieAI returned HTTP 201.
            answer_record = {
                "id": str(uuid.uuid4()),
                "report_id": str(row["id"]),
                "clarification_id": clarification.id,
                "question": clarification.question,
                "asked_at": clarification.asked_at,
                "answer_text": payload.text,
            }
            recorded = await _store_call(
                store,
                "record_reply",
                answer_record,
                user_id,
            )
            if recorded is None:
                raise HTTPException(status_code=404, detail="Report not found.")

            # Return a newly signed status request, not a locally imagined
            # post-answer status or a locally generated follow-up question.
            return await refresh_view(store, row)
        except SylvieIntakeError as error:
            raise _http_error_for_sylvie(error) from None

    return router


__all__ = [
    "ClarificationReplyRequest",
    "ClarificationView",
    "CreateReportRequest",
    "IntakeTransportResponse",
    "PostgresReportingRepository",
    "ReportCreateRequest",
    "ReportMessageView",
    "ReportReplyView",
    "ReportView",
    "ReportingRepository",
    "SigningIdentity",
    "SylvieConfigurationError",
    "SylvieIntakeClient",
    "SylvieIntakeError",
    "SylvieUpstreamError",
    "create_reporting_router",
]
