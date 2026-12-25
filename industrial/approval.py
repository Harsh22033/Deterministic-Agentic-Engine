"""Stateless, short-lived approvals bound to one exact reviewed payload.

Security note: approval tokens are signed with ``APPROVAL_SIGNING_SECRET``,
which must be independent of HTTP authentication keys (``OPERATOR_API_KEY``,
``READER_API_KEY``). Rotating ``APPROVAL_SIGNING_SECRET`` immediately
invalidates all outstanding approval tokens.
"""

import hashlib
import hmac
import json
import time
from collections.abc import Callable, Iterable

MIN_SIGNING_SECRET_LEN = 32
_MIN_UNIQUE_CHARS = 8
_WEAK_SUBSTRINGS = ("changeme", "change-me", "placeholder", "your-secret", "example-key")


class SigningSecretError(ValueError):
    """Raised when APPROVAL_SIGNING_SECRET is missing, weak, or reused."""


def require_signing_secret(
    secret_lookup: Callable[[str], str | None],
    *,
    forbidden_keys: Iterable[str | None] = (),
) -> str:
    """Validate and return the dedicated approval signing secret.

    Never echoes secret material in exception messages or logs.
    """
    value = secret_lookup("APPROVAL_SIGNING_SECRET")
    if not isinstance(value, str) or not value or value != value.strip():
        raise SigningSecretError("missing_approval_signing_secret")
    if len(value) < MIN_SIGNING_SECRET_LEN:
        raise SigningSecretError("weak_approval_signing_secret")
    lowered = value.casefold()
    if len(set(value)) < _MIN_UNIQUE_CHARS or any(w in lowered for w in _WEAK_SUBSTRINGS):
        raise SigningSecretError("weak_approval_signing_secret")
    for other in forbidden_keys:
        if isinstance(other, str) and other and hmac.compare_digest(value.encode(), other.encode()):
            raise SigningSecretError("reused_approval_signing_secret")
    return value


def payload_hash(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def issue(
    payload,
    source,
    secret,
    now=None,
    *,
    identity="",
    workflow="create_order",
    operator="",
):
    now = int(time.time() if now is None else now)
    body = {
        "payload": payload_hash(payload),
        "source": hashlib.sha256(source.encode()).hexdigest(),
        "identity": hashlib.sha256(identity.casefold().encode()).hexdigest(),
        "workflow": workflow,
        "operator": hashlib.sha256(operator.casefold().encode()).hexdigest(),
        "expires": now + 600,
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    signature = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return raw + "." + signature


def verify(
    token,
    payload,
    source,
    secret,
    now=None,
    *,
    identity="",
    workflow=None,
    operator=None,
):
    if not isinstance(secret, str) or not secret or not isinstance(token, str):
        return False
    try:
        raw, signature = token.rsplit(".", 1)
        body = json.loads(raw)
    except (ValueError, TypeError, json.JSONDecodeError):
        return False
    expected = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    current = int(time.time() if now is None else now)
    empty_hash = hashlib.sha256(b"").hexdigest()
    workflow_ok = (
        True
        if workflow is None
        else body.get("workflow", "create_order") == workflow
    )
    operator_ok = (
        True
        if operator is None
        else body.get("operator", empty_hash)
        == hashlib.sha256(operator.casefold().encode()).hexdigest()
    )
    return (
        hmac.compare_digest(signature, expected)
        and body.get("payload") == payload_hash(payload)
        and body.get("source") == hashlib.sha256(source.encode()).hexdigest()
        and body.get("identity", empty_hash)
        == hashlib.sha256(identity.casefold().encode()).hexdigest()
        and workflow_ok
        and operator_ok
        and type(body.get("expires")) is int
        and current <= body["expires"]
    )
