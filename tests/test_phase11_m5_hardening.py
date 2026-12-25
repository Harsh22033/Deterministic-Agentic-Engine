"""Phase 11 M5 security, configuration, availability, and email-evidence tests."""

from __future__ import annotations

import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from acceptance.stabilization_runner import (
    READER,
    build_isolated_fixture,
    restore_routes,
)
from acceptance.stabilization_runner_v2 import make_handlers_v2
from industrial import api as api_mod
from industrial import approval, routing
from industrial.planning import local, routes


# ---------------------------------------------------------------------------
# A. Separate APPROVAL_SIGNING_SECRET & token hardening
# ---------------------------------------------------------------------------
def test_signing_secret_rejects_missing_weak_and_reused():
    op_key = "op-key-1234567890abcdefghijklmnopqrstuvwxyz"
    rd_key = "rd-key-1234567890abcdefghijklmnopqrstuvwxyz"
    good_sign = "sg-key-9876543210ZYXWVUTSRQPONMLKJIHGFEDCBA"

    with pytest.raises(approval.SigningSecretError, match="missing"):
        approval.require_signing_secret(lambda _: None)
    with pytest.raises(approval.SigningSecretError, match="missing"):
        approval.require_signing_secret(lambda _: "   ")
    with pytest.raises(approval.SigningSecretError, match="weak"):
        approval.require_signing_secret(lambda _: "short-secret")
    with pytest.raises(approval.SigningSecretError, match="weak"):
        approval.require_signing_secret(lambda _: "a" * 40)
    with pytest.raises(approval.SigningSecretError, match="weak"):
        approval.require_signing_secret(lambda _: "please-changeme-0123456789abcdef0123456789")
    with pytest.raises(approval.SigningSecretError, match="reused"):
        approval.require_signing_secret(lambda _: op_key, forbidden_keys=(op_key, rd_key))
    with pytest.raises(approval.SigningSecretError, match="reused"):
        approval.require_signing_secret(lambda _: rd_key, forbidden_keys=(op_key, rd_key))

    assert approval.require_signing_secret(lambda _: good_sign, forbidden_keys=(op_key, rd_key)) == good_sign


def test_approval_token_tamper_expiry_cross_operator_and_rotation():
    secret_v1 = "secret-v1-0123456789abcdefghijklmnopqrstuvwxyz"
    secret_v2 = "secret-v2-ZYXWVUTSRQPONMLKJIHGFEDCBA0987654321"
    payload = {"order_id": "SO-0001", "version": 1}
    tok = approval.issue(
        payload,
        "cancel SO-0001",
        secret_v1,
        now=1000,
        identity="buyer@summit.example",
        workflow="cancel_order",
        operator="operator-a",
    )
    assert approval.verify(
        tok, payload, "cancel SO-0001", secret_v1, now=1500,
        identity="buyer@summit.example", workflow="cancel_order", operator="operator-a",
    )
    # Tampered signature
    tampered = tok[:-1] + ("0" if tok[-1] != "0" else "1")
    assert not approval.verify(
        tampered, payload, "cancel SO-0001", secret_v1, now=1500,
        identity="buyer@summit.example", workflow="cancel_order", operator="operator-a",
    )
    # Expired token
    assert not approval.verify(
        tok, payload, "cancel SO-0001", secret_v1, now=1601,
        identity="buyer@summit.example", workflow="cancel_order", operator="operator-a",
    )
    # Cross-operator approval rejected
    assert not approval.verify(
        tok, payload, "cancel SO-0001", secret_v1, now=1500,
        identity="buyer@summit.example", workflow="cancel_order", operator="operator-b",
    )
    # Signing secret rotation invalidates outstanding tokens
    assert not approval.verify(
        tok, payload, "cancel SO-0001", secret_v2, now=1500,
        identity="buyer@summit.example", workflow="cancel_order", operator="operator-a",
    )


def test_workflow_endpoints_fail_closed_when_signing_secret_reused(monkeypatch):
    reused = "reused-key-0123456789abcdefghijklmnopqrstuvwxyz"
    with tempfile.TemporaryDirectory() as td:
        bind = build_isolated_fixture(Path(td) / "sec.sqlite")
        handlers, saved = make_handlers_v2(bind)
        try:
            monkeypatch.setattr(routes, "secret", lambda name: reused if name in {"APPROVAL_SIGNING_SECRET", "OPERATOR_API_KEY"} else None)
            with pytest.raises(HTTPException) as exc:
                handlers["/agent/workflows/cancel/preview"](
                    routes.PORequest(source="Please cancel order SO-0006 right away.", sender="buyer@summit.example"),
                    role=READER,
                )
            assert exc.value.status_code == 503
            assert reused not in str(exc.value.detail)
        finally:
            restore_routes(saved)
            bind.dispose()


# ---------------------------------------------------------------------------
# B. Authenticated principal derivation (single & optional secondary operator)
# ---------------------------------------------------------------------------
def test_principal_derivation_and_key_reuse_rejection(monkeypatch):
    env = {
        "READER_API_KEY": "reader-key-0123456789abcdefghijklmnopqrstuvwxyz",
        "OPERATOR_API_KEY": "op1-key-0123456789abcdefghijklmnopqrstuvwxyzABC",
        "OPERATOR_SECONDARY_API_KEY": "op2-key-0123456789abcdefghijklmnopqrstuvwxyzXYZ",
        "APPROVAL_SIGNING_SECRET": "sign-key-0123456789abcdefghijklmnopqrstuvwxyz99",
        "OPERATOR_ACTOR_ID": "alice-ops",
        "OPERATOR_SECONDARY_ACTOR_ID": "bob-ops",
    }
    monkeypatch.setattr(api_mod, "secret", lambda name: env.get(name))

    assert api_mod.principal(env["READER_API_KEY"]).actor == "reader"
    p1 = api_mod.principal(env["OPERATOR_API_KEY"])
    p2 = api_mod.principal(env["OPERATOR_SECONDARY_API_KEY"])
    assert p1.actor == "alice-ops" and "orders:write" in p1.permissions
    assert p2.actor == "bob-ops" and "orders:write" in p2.permissions
    assert p1.actor != p2.actor

    # Reusing OPERATOR_API_KEY as APPROVAL_SIGNING_SECRET must fail authentication
    env_bad = env | {"APPROVAL_SIGNING_SECRET": env["OPERATOR_API_KEY"]}
    monkeypatch.setattr(api_mod, "secret", lambda name: env_bad.get(name))
    with pytest.raises(HTTPException) as exc:
        api_mod.principal(env_bad["OPERATOR_API_KEY"])
    assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# D. LOCAL_PLANNER_URL configuration & validation
# ---------------------------------------------------------------------------
def test_local_planner_url_validation(monkeypatch):
    monkeypatch.delenv("LOCAL_PLANNER_URL", raising=False)
    assert local.planner_url() == "http://127.0.0.1:8081"

    monkeypatch.setenv("LOCAL_PLANNER_URL", "https://planner.internal:8443/")
    assert local.planner_url() == "https://planner.internal:8443"

    for bad in [
        "ftp://127.0.0.1:8081",
        "http://user:pass@127.0.0.1:8081",
        "http://127.0.0.1:8081?override=1",
        "http://127.0.0.1:8081#frag",
        "http://127.0.0.1:99999",
        "not-a-url",
    ]:
        monkeypatch.setenv("LOCAL_PLANNER_URL", bad)
        with pytest.raises(local.Invalid, match="invalid_planner_url"):
            local.planner_url()
        assert local.health_check() is False

    # health_check probes configured LOCAL_PLANNER_URL
    monkeypatch.setenv("LOCAL_PLANNER_URL", "http://127.0.0.1:18081")
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.return_value.status_code = 200
    monkeypatch.setattr(local.httpx, "Client", lambda **kwargs: mock_client)
    assert local.health_check() is True


# ---------------------------------------------------------------------------
# E. Generalized quantity-aware availability (S-048)
# ---------------------------------------------------------------------------
def test_quantity_aware_availability_boundaries():
    with tempfile.TemporaryDirectory() as td:
        bind = build_isolated_fixture(Path(td) / "avail.sqlite")
        handlers, saved = make_handlers_v2(bind)
        try:
            # Sufficient (available=40, ask=5)
            r_ok = handlers["/agent/ask"](
                routes.Request(question="Check availability of 5 units of BEARING-6204-2RS"), role=READER
            )
            assert r_ok["status"] == "succeeded"
            d_ok = r_ok["evidence"][1]["data"]
            assert r_ok["evidence"][1]["tool"] == "check_part_availability"
            assert Decimal(str(d_ok["available"])) == Decimal(40)
            assert d_ok["enough"] is True

            # Exact boundary (available=40, ask=40)
            r_eq = handlers["/agent/ask"](
                routes.Request(question="Do we have 40 pcs of BEARING-6204-2RS available?"), role=READER
            )
            assert r_eq["status"] == "succeeded"
            assert r_eq["evidence"][1]["data"]["enough"] is True

            # Insufficient (available=40, ask=41)
            r_no = handlers["/agent/ask"](
                routes.Request(question="Is there enough stock for 41 units of BEARING-6204-2RS?"), role=READER
            )
            assert r_no["status"] == "succeeded"
            assert r_no["evidence"][1]["data"]["enough"] is False

            # Zero-stock part (OOS-PART-2 has available=0)
            r_zero = handlers["/agent/ask"](
                routes.Request(question="Check availability of 1 unit of OOS-PART-2"), role=READER
            )
            assert r_zero["status"] == "succeeded"
            assert Decimal(str(r_zero["evidence"][1]["data"]["available"])) == Decimal(0)
            assert r_zero["evidence"][1]["data"]["enough"] is False

            # Invalid quantities (0 and negative) -> clarify (never silent check_inventory!)
            for bad_q in [
                "Check availability of 0 units of BEARING-6204-2RS",
                "Check availability of -3 units of BEARING-6204-2RS",
            ]:
                cl = routing.classify(bad_q)
                assert cl.path == "clarify" and cl.reason == "invalid_quantity"

            # SKU digits alone must NOT be mistaken for a quantity
            cl_plain = routing.classify("Check stock of BEARING-6204-2RS")
            assert cl_plain.tool == "check_inventory"
        finally:
            restore_routes(saved)
            bind.dispose()


# ---------------------------------------------------------------------------
# F. Structured email evidence envelope (no leakage on rejection)
# ---------------------------------------------------------------------------
def test_email_inquiry_returns_authorized_structured_evidence_only():
    with tempfile.TemporaryDirectory() as td:
        bind = build_isolated_fixture(Path(td) / "em_ev.sqlite")
        handlers, saved = make_handlers_v2(bind)
        try:
            r_ok = handlers["/agent/email/inquiry"](
                routes.EmailInquiry(
                    sender="buyer@summit.example",
                    subject="SO-0004 lines",
                    body="Please share ordered, dispatched and outstanding quantities for SO-0004.",
                ),
                role=READER,
            )
            assert r_ok["status"] == "succeeded"
            ev = r_ok.get("evidence") or {}
            assert ev, "authorized email inquiry must include structured evidence"
            tools = {v["tool"] for v in ev.values()}
            assert "get_order_status" in tools and "get_order_lines" in tools
            # Ensure no internal secrets or execution_id leaked inside evidence payloads
            assert "execution_id" not in str(ev)

            r_bad = handlers["/agent/email/inquiry"](
                routes.EmailInquiry(
                    sender="buyer@summit.example",
                    subject="Foreign order",
                    body="What is the status of SO-0005?",
                ),
                role=READER,
            )
            assert r_bad["status"] == "clarify"
            assert not r_bad.get("evidence"), "rejected email must never include evidence"
        finally:
            restore_routes(saved)
            bind.dispose()
