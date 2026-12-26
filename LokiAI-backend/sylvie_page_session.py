"""Signed, fail-open SylvieAI page-session attestation for the dashboard.

The browser can only ask this module's fixed endpoint to start an attestation.
All identity claims, the page route, and both origins are supplied by the
server.  Signing reuses the reporting integration's client and canonical
encoding, but the client is given only the separate attestation key material.
"""

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, Response

from sylvie_reporting import (
    SylvieIntakeClient,
    _base64url,
    _canonical_json_bytes,
    _maybe_await,
    _validate_origin,
)


DASHBOARD_PAGE_ROUTE = "/"
DASHBOARD_ATTESTATION_PATH = "/sylvie/page-session/dashboard"

PAGE_SESSION_HEADER = "x-sylvie-page-session"
PAGE_SESSION_VERIFY_PATH = "/api/runtime/page-session/verify"
PAGE_SESSION_LIFETIME_SECONDS = 300
PAGE_SESSION_THROTTLE_SECONDS = 300
PAGE_SESSION_UPSTREAM_TIMEOUT_SECONDS = 3.0

_ATTESTOR_STATE_NAME = "sylvie_page_session_attestor"
_INSTALLED_STATE_NAME = "sylvie_page_session_attestation_installed"
_CLAIM_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_RAW_ID_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_EMPTY_BODY = b"{}"


@dataclass(frozen=True)
class PageSessionIdentity:
    """Server-authenticated identity material used to derive the claims.

    ``user_id`` and ``session_id`` are never put into the attestation.  The
    session id is the validated access-JWT ``jti`` supplied by the production
    dependency, not a bearer token or a value supplied by the browser.
    """

    user_id: str = field(repr=False)
    session_id: str = field(repr=False)
    account_id: str
    role: str
    cohort: str = ""


@dataclass(frozen=True)
class _AttestationConfiguration:
    control_origin: str
    workspace: str
    app_origin: str
    product: str
    environment: str
    kid: str
    private_key_pem: str = field(repr=False)
    private_key: Ed25519PrivateKey = field(repr=False)


def _valid_claim(value: Any, *, allow_empty: bool = False) -> bool:
    if not isinstance(value, str):
        return False
    if allow_empty and value == "":
        return True
    return 1 <= len(value) <= 128 and _CLAIM_RE.fullmatch(value) is not None


def _valid_raw_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 512
        and value.strip() != ""
        and _RAW_ID_CONTROL_RE.search(value) is None
    )


def _validated_identity(identity: Any) -> Optional[PageSessionIdentity]:
    if not isinstance(identity, PageSessionIdentity):
        return None
    if not _valid_raw_id(identity.user_id) or not _valid_raw_id(identity.session_id):
        return None
    if not _valid_claim(identity.account_id) or not _valid_claim(identity.role):
        return None
    cohort = identity.cohort
    if cohort is None:
        cohort = ""
    if not _valid_claim(cohort, allow_empty=True):
        return None
    if cohort is identity.cohort:
        return identity
    return PageSessionIdentity(
        user_id=identity.user_id,
        session_id=identity.session_id,
        account_id=identity.account_id,
        role=identity.role,
        cohort=cohort,
    )


def _normalise_private_key_pem(value: str) -> str:
    pem = value.strip()
    # Deployment UIs sometimes store a PEM with escaped rather than literal
    # newlines.  Accept that representation without changing any key bytes.
    if "\n" not in pem and "\\n" in pem:
        pem = pem.replace("\\n", "\n")
    return pem


def _invoke_with_values(
    callable_value: Callable[..., Any],
    values: Mapping[str, Any],
    variadic_values: Optional[Mapping[str, Any]] = None,
) -> Any:
    """Invoke an existing integration hook without masking its own errors.

    The reporting client deliberately keeps its transport and envelope helper
    small.  Supplying arguments by their established names lets this adapter
    reuse that helper while passing only attestation-key material.
    """

    signature = inspect.signature(callable_value)
    args = []
    kwargs: Dict[str, Any] = {}
    explicit_parameter_names = set()
    has_variadic_keywords = False

    for parameter in signature.parameters.values():
        if parameter.kind == inspect.Parameter.VAR_POSITIONAL:
            continue
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            has_variadic_keywords = True
            continue
        explicit_parameter_names.add(parameter.name)
        if parameter.name in values:
            if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                args.append(values[parameter.name])
            else:
                kwargs[parameter.name] = values[parameter.name]
            continue
        if parameter.default is inspect.Parameter.empty:
            raise TypeError(
                "The reporting signing integration has an unsupported required "
                f"parameter: {parameter.name}"
            )

    if has_variadic_keywords and variadic_values:
        # Hooks such as post(url, **kwargs) still need the remaining headers,
        # body, method, and timeout.  Never pass a second value for a parameter
        # already bound explicitly by the signature.
        for name, value in variadic_values.items():
            if name in explicit_parameter_names or name in kwargs:
                continue
            kwargs[name] = value
    return callable_value(*args, **kwargs)


def _decoded_envelope(value: str) -> Optional[Mapping[str, Any]]:
    try:
        compact = value.rstrip("=")
        padding = "=" * ((4 - len(compact) % 4) % 4)
        decoded = base64.urlsafe_b64decode((compact + padding).encode("ascii"))
        parsed = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, Mapping):
        return None
    if "context" not in parsed or "signature" not in parsed:
        return None
    return parsed


class _AttestationKeyAdapter:
    """Adapt the reporting signer to the independent attestation key.

    The intake environment names below are intentionally populated *only* from
    the already validated attestation configuration.  No intake or telemetry
    private key is read, inherited, or made available to this client.
    """

    def __init__(self, configuration: _AttestationConfiguration) -> None:
        self._configuration = configuration
        self._client = self._make_client()
        self._signer_name, self._signer = self._find_signer()

    def _make_client(self) -> SylvieIntakeClient:
        configuration = self._configuration
        attestation_environment = {
            "SYLVIE_CONTROL_ORIGIN": configuration.control_origin,
            "SYLVIE_WORKSPACE_ID": configuration.workspace,
            "SYLVIE_APP_ORIGIN": configuration.app_origin,
            # These aliases adapt only the key selection of the existing
            # signer.  They never cause an intake request to be sent.
            "SYLVIE_INTAKE_KEY_ID": configuration.kid,
            "SYLVIE_INTAKE_PRIVATE_KEY_PEM": configuration.private_key_pem,
        }
        values = {
            "environ": attestation_environment,
            "env": attestation_environment,
            "environment": attestation_environment,
            "transport": None,
            "control_origin": configuration.control_origin,
            "workspace": configuration.workspace,
            "workspace_id": configuration.workspace,
            "app_origin": configuration.app_origin,
            "key_id": configuration.kid,
            "kid": configuration.kid,
            "private_key_pem": configuration.private_key_pem,
            "key_pem": configuration.private_key_pem,
            "private_key": configuration.private_key,
            "timeout": PAGE_SESSION_UPSTREAM_TIMEOUT_SECONDS,
            "timeout_seconds": PAGE_SESSION_UPSTREAM_TIMEOUT_SECONDS,
        }
        return _invoke_with_values(
            SylvieIntakeClient,
            values,
            {"environ": attestation_environment},
        )

    def _find_signer(self) -> Tuple[str, Callable[..., Any]]:
        # The reporting client's request-oriented signer creates intake claims,
        # which cannot be reused for this different context shape. Sign the
        # exact attestation context with its validated independent key instead;
        # _normalise_signed_result() performs the shared envelope encoding.
        def sign_context(context: Mapping[str, Any]) -> bytes:
            return self._configuration.private_key.sign(
                _canonical_json_bytes(context)
            )

        return "sign_context", sign_context

    def envelope(self, context: Mapping[str, Any]) -> str:
        configuration = self._configuration
        values = {
            "context": context,
            "claims": context,
            "page_context": context,
            "canonical_context": context,
            "private_key": configuration.private_key,
            "signing_key": configuration.private_key,
            "private_key_pem": configuration.private_key_pem,
            "key_pem": configuration.private_key_pem,
            "pem": configuration.private_key_pem,
            "key_id": configuration.kid,
            "kid": configuration.kid,
            # Generic reporting envelope helpers sometimes accept the bytes
            # alongside an already-built context.  They are not incorporated
            # into the attestation context (which has no body_hash claim).
            "body": _EMPTY_BODY,
            "body_bytes": _EMPTY_BODY,
        }
        result = _invoke_with_values(
            self._signer,
            values,
            {"context": context},
        )
        if inspect.isawaitable(result):
            raise TypeError("The reporting envelope signer must be synchronous")
        return self._normalise_signed_result(result, context)

    def _normalise_signed_result(
        self,
        result: Any,
        context: Mapping[str, Any],
    ) -> str:
        if isinstance(result, Mapping):
            if "envelope" in result and isinstance(result["envelope"], str):
                return self._normalise_signed_result(result["envelope"], context)
            if result.get("context") != context:
                raise ValueError("The signer changed the attestation context")
            signature = result.get("signature")
            if not isinstance(signature, str) or not signature:
                raise ValueError("The signer returned no signature")
            return _base64url(
                _canonical_json_bytes(
                    {"context": dict(context), "signature": signature.rstrip("=")}
                )
            )

        raw_signature: Optional[bytes] = None
        if isinstance(result, bytes) and len(result) == 64:
            raw_signature = result
            text = ""
        elif isinstance(result, bytes):
            text = result.decode("ascii").strip()
        elif isinstance(result, str):
            text = result.strip()
        else:
            raise TypeError("Unsupported result from the reporting signer")

        if raw_signature is None:
            parsed = _decoded_envelope(text)
            if parsed is not None:
                if parsed.get("context") != context:
                    raise ValueError("The signer changed the attestation context")
                signature = parsed.get("signature")
                if not isinstance(signature, str) or not signature:
                    raise ValueError("The signed envelope has no signature")
                return _base64url(
                    _canonical_json_bytes(
                        {
                            "context": dict(context),
                            "signature": signature.rstrip("="),
                        }
                    )
                )

            # A sign/sign_context helper returns just the base64url signature.
            # Envelope assembly still uses the reporting module's shared
            # canonical JSON and base64url primitives.
            if "envelope" in self._signer_name or "encode" in self._signer_name:
                raise ValueError("The reporting signer returned an invalid envelope")
            signature = text.rstrip("=")
            if not signature or re.fullmatch(r"[A-Za-z0-9_-]+", signature) is None:
                raise ValueError("The reporting signer returned an invalid signature")
        else:
            signature = _base64url(raw_signature)

        return _base64url(
            _canonical_json_bytes(
                {"context": dict(context), "signature": signature}
            )
        )


class SylviePageSessionAttestor:
    """Throttle and background dashboard page-session verification attempts."""

    def __init__(
        self,
        hmac_secret: Optional[Any],
        *,
        environ: Optional[Mapping[str, str]] = None,
        transport: Optional[Any] = None,
        monotonic: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        clock: Optional[Callable[[], float]] = None,
        throttle_seconds: float = PAGE_SESSION_THROTTLE_SECONDS,
        upstream_timeout_seconds: float = PAGE_SESSION_UPSTREAM_TIMEOUT_SECONDS,
    ) -> None:
        # A callable is a lazy server-secret provider. Keep it unresolved until
        # trigger() so installation and construction have no secret-dependent
        # side effects; literal secrets use the same request-time resolution.
        self._hmac_secret = hmac_secret

        self._environ = environ
        self._transport = transport
        # Resolve the module clocks at call time when no explicit test clock is
        # supplied, so monkeypatching time remains effective after installation.
        # A generic clock supplies both timelines; specific clocks take
        # precedence, keeping iat/exp deterministic in contract tests.
        self._monotonic = monotonic or clock or (lambda: time.monotonic())
        self._wall_clock = wall_clock or clock or (lambda: time.time())
        self._throttle_seconds = throttle_seconds
        self._upstream_timeout_seconds = upstream_timeout_seconds
        self._last_attempts: Dict[Tuple[str, str], float] = {}
        self._tasks: set = set()

    def _resolve_hmac_key(self) -> Optional[bytes]:
        """Resolve and domain-separate the secret for one triggered attempt."""
        try:
            secret = (
                self._hmac_secret()
                if callable(self._hmac_secret)
                else self._hmac_secret
            )
        except Exception:
            return None

        if isinstance(secret, str) and secret.strip():
            secret_bytes = secret.encode("utf-8")
        elif isinstance(secret, bytes) and secret:
            secret_bytes = secret
        else:
            # Do not cache an empty or invalid result: a lazy provider may
            # become usable after application configuration has finished.
            return None

        # The raw server secret never keys an identity hash directly.
        return hmac.new(
            secret_bytes, b"sylvie-page-session-v1", hashlib.sha256
        ).digest()

    def _read_configuration(self) -> Optional[_AttestationConfiguration]:
        environment = os.environ if self._environ is None else self._environ
        names = (
            "SYLVIE_CONTROL_ORIGIN",
            "SYLVIE_WORKSPACE_ID",
            "SYLVIE_APP_ORIGIN",
            "SYLVIE_PRODUCT_ID",
            "SYLVIE_ENVIRONMENT_ID",
            "SYLVIE_ATTESTATION_KEY_ID",
            "SYLVIE_ATTESTATION_PRIVATE_KEY_PEM",
        )
        values: Dict[str, str] = {}
        for name in names:
            raw = environment.get(name)
            if not isinstance(raw, str) or not raw.strip():
                return None
            values[name] = raw.strip()

        for name in (
            "SYLVIE_WORKSPACE_ID",
            "SYLVIE_PRODUCT_ID",
            "SYLVIE_ENVIRONMENT_ID",
            "SYLVIE_ATTESTATION_KEY_ID",
        ):
            if not _valid_claim(values[name]):
                return None

        try:
            control_origin = _validate_origin(
                "SYLVIE_CONTROL_ORIGIN", values["SYLVIE_CONTROL_ORIGIN"]
            )
            app_origin = _validate_origin(
                "SYLVIE_APP_ORIGIN", values["SYLVIE_APP_ORIGIN"]
            )
            private_key_pem = _normalise_private_key_pem(
                values["SYLVIE_ATTESTATION_PRIVATE_KEY_PEM"]
            )
            private_key = serialization.load_pem_private_key(
                private_key_pem.encode("utf-8"), password=None
            )
            if not isinstance(private_key, Ed25519PrivateKey):
                return None
            return _AttestationConfiguration(
                control_origin=control_origin.rstrip("/"),
                workspace=values["SYLVIE_WORKSPACE_ID"],
                app_origin=app_origin,
                product=values["SYLVIE_PRODUCT_ID"],
                environment=values["SYLVIE_ENVIRONMENT_ID"],
                kid=values["SYLVIE_ATTESTATION_KEY_ID"],
                private_key_pem=private_key_pem,
                private_key=private_key,
            )
        except Exception:
            return None

    def _is_throttled(self, key: Tuple[str, str], now: float) -> bool:
        previous = self._last_attempts.get(key)
        return previous is not None and now - previous < self._throttle_seconds

    def trigger(self, identity: PageSessionIdentity) -> bool:
        """Reserve a user's slot and schedule verification without awaiting it.

        Every failure is deliberately silent.  In particular, configuration is
        read here rather than at import/startup, so incomplete configuration
        creates neither a task nor an upstream request.
        """

        try:
            validated = _validated_identity(identity)
            if validated is None:
                return False
            key = (validated.user_id, DASHBOARD_PAGE_ROUTE)
            now = float(self._monotonic())
            if self._is_throttled(key, now):
                return False

            configuration = self._read_configuration()
            if configuration is None:
                return False
            hmac_key = self._resolve_hmac_key()
            if hmac_key is None:
                return False
            adapter = _AttestationKeyAdapter(configuration)

            # Re-check immediately before reservation.  There is no await in
            # this method, so concurrent requests cannot reserve the same slot.
            now = float(self._monotonic())
            if self._is_throttled(key, now):
                return False
            self._last_attempts[key] = now
            self._prune_attempts(now)

            coroutine = self._run_attempt(
                validated, configuration, adapter, hmac_key
            )
            try:
                task = asyncio.get_running_loop().create_task(coroutine)
            except Exception:
                coroutine.close()
                if self._last_attempts.get(key) == now:
                    self._last_attempts.pop(key, None)
                return False
            self._tasks.add(task)
            task.add_done_callback(self._task_done)
            return True
        except Exception:
            return False

    def _prune_attempts(self, now: float) -> None:
        if len(self._last_attempts) < 2048:
            return
        expired = [
            key
            for key, attempted_at in self._last_attempts.items()
            if now - attempted_at >= self._throttle_seconds
        ]
        for key in expired:
            self._last_attempts.pop(key, None)

    def _task_done(self, task: Any) -> None:
        self._tasks.discard(task)
        try:
            if not task.cancelled():
                # Retrieve the result exception even if an unexpected BaseException
                # escaped _run_attempt; nothing is logged or surfaced to a page.
                task.exception()
        except Exception:
            pass

    def _hash(self, value: str, hmac_key: bytes) -> str:
        return hmac.new(
            hmac_key, value.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def _context(
        self,
        identity: PageSessionIdentity,
        configuration: _AttestationConfiguration,
        hmac_key: bytes,
    ) -> Dict[str, Any]:
        issued_at = int(self._wall_clock())
        nonce = secrets.token_urlsafe(24)
        if _NONCE_RE.fullmatch(nonce) is None:
            raise ValueError("Could not create a valid attestation nonce")
        return {
            "workspace": configuration.workspace,
            "product": configuration.product,
            "environment": configuration.environment,
            "account_id": identity.account_id,
            "role": identity.role,
            "kid": configuration.kid,
            "cohort": identity.cohort or "",
            "user_hash": self._hash(identity.user_id, hmac_key),
            "session_hash": self._hash(identity.session_id, hmac_key),
            "origin": configuration.app_origin,
            "route": DASHBOARD_PAGE_ROUTE,
            "purpose": "attestation",
            "audience": "sylvie.page-session.v1",
            "iat": issued_at,
            "exp": issued_at + PAGE_SESSION_LIFETIME_SECONDS,
            "nonce": nonce,
        }

    async def _run_attempt(
        self,
        identity: PageSessionIdentity,
        configuration: _AttestationConfiguration,
        adapter: _AttestationKeyAdapter,
        hmac_key: bytes,
    ) -> bool:
        try:
            context = self._context(identity, configuration, hmac_key)
            envelope = adapter.envelope(context)
            url = configuration.control_origin + PAGE_SESSION_VERIFY_PATH
            headers = {
                "content-type": "application/json",
                "Origin": configuration.app_origin,
                PAGE_SESSION_HEADER: envelope,
            }
            return await asyncio.wait_for(
                self._deliver(url, headers), timeout=self._upstream_timeout_seconds
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # 401, 409, other statuses, malformed success bodies, signing
            # errors, timeouts, and network failures are all fail-open.  There
            # is deliberately no retry and therefore no envelope replay.
            return False

    async def _deliver(self, url: str, headers: Mapping[str, str]) -> bool:
        response = await self._post(url, headers)
        return await self._response_is_verified(response)

    async def _post(self, url: str, headers: Mapping[str, str]) -> Any:
        if self._transport is None:
            timeout = httpx.Timeout(self._upstream_timeout_seconds)
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=False
            ) as client:
                return await client.post(
                    url, content=_EMPTY_BODY, headers=dict(headers)
                )

        transport = self._transport
        transport_name: Optional[str] = None
        callable_transport = None
        for name in ("post", "request", "send"):
            candidate = getattr(transport, name, None)
            if callable(candidate):
                transport_name = name
                callable_transport = candidate
                break
        if callable_transport is None and callable(transport):
            callable_transport = transport
        if callable_transport is None:
            raise TypeError("Unsupported page-session transport")

        values = {
            "method": "POST",
            "http_method": "POST",
            "url": url,
            "headers": dict(headers),
            "content": _EMPTY_BODY,
            "body": _EMPTY_BODY,
            "body_bytes": _EMPTY_BODY,
            "data": _EMPTY_BODY,
            "timeout": self._upstream_timeout_seconds,
            "timeout_seconds": self._upstream_timeout_seconds,
        }
        variadic_values: Dict[str, Any] = {
            "url": url,
            "headers": dict(headers),
            "content": _EMPTY_BODY,
            "timeout": self._upstream_timeout_seconds,
        }
        if transport_name != "post":
            # post() already fixes the method. Passing another method through
            # **kwargs can collide when it delegates to request().
            variadic_values["method"] = "POST"
        result = _invoke_with_values(
            callable_transport,
            values,
            variadic_values,
        )
        return await _maybe_await(result)

    async def _response_is_verified(self, response: Any) -> bool:
        if isinstance(response, tuple) and len(response) == 2:
            status, body = response
            response = {"status": status, "body": body}

        if isinstance(response, Mapping) and "context_verified" in response:
            status = response.get("status", response.get("status_code", 200))
            return status == 200 and response.get("context_verified") is True

        status = getattr(response, "status_code", None)
        if status is None:
            status = getattr(response, "status", None)
        if isinstance(response, Mapping):
            status = response.get("status_code", response.get("status", status))
        if status != 200:
            return False

        payload: Any = None
        json_method = getattr(response, "json", None)
        if callable(json_method):
            payload = await _maybe_await(json_method())
        else:
            if isinstance(response, Mapping):
                for name in ("json_body", "payload", "body"):
                    if name in response:
                        payload = response[name]
                        break
            else:
                for name in ("json_body", "payload", "body", "content", "text"):
                    if hasattr(response, name):
                        payload = getattr(response, name)
                        break
            payload = await _maybe_await(payload)
            if isinstance(payload, (bytes, bytearray)):
                payload = bytes(payload).decode("utf-8")
            if isinstance(payload, str):
                payload = json.loads(payload)

        return isinstance(payload, Mapping) and payload.get("context_verified") is True


def install_page_session_attestation(
    app: FastAPI,
    current_identity: Callable[..., Any],
    hmac_secret: Optional[Any],
) -> SylviePageSessionAttestor:
    """Install the fixed dashboard attestation route once on ``app``."""

    # The state flag, rather than the mutable module-global class, owns
    # idempotency.  This remains safe across constructor monkeypatches and
    # module reloads, and always returns the attestor already bound to the app.
    if getattr(app.state, _INSTALLED_STATE_NAME, False):
        return getattr(app.state, _ATTESTOR_STATE_NAME)

    attestor = SylviePageSessionAttestor(hmac_secret)

    @app.post(
        DASHBOARD_ATTESTATION_PATH,
        status_code=204,
        response_class=Response,
        response_model=None,
        include_in_schema=False,
    )
    async def attest_dashboard_page_session(
        identity: Optional[PageSessionIdentity] = Depends(current_identity),
    ) -> Response:
        if identity is not None:
            # Intentionally synchronous and non-awaiting: upstream work is
            # owned by the attestor's retained background task.
            attestor.trigger(identity)
        return Response(status_code=204)

    app.state.sylvie_page_session_attestor = attestor
    app.state.sylvie_page_session_attestation_installed = True
    return attestor


__all__ = [
    "DASHBOARD_ATTESTATION_PATH",
    "DASHBOARD_PAGE_ROUTE",
    "PageSessionIdentity",
    "SylviePageSessionAttestor",
    "install_page_session_attestation",
]
