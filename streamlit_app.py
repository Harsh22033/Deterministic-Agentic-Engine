"""Industrial operations console. All business access goes through the API."""

import os
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import pandas as pd
import streamlit as st

from industrial.email_automation import analyze_email, draft_reply
from industrial.email_samples import SAMPLES
from industrial.planning.graph import call_status, duration, execution_graph
from industrial.planning.local import SERVER, Invalid, props
from industrial.ui_reports import dashboard
from industrial.ui_state import begin_request, clear_chat, finish_request

st.set_page_config(page_title="Industrial Agent", layout="wide")
ASSETS = Path(__file__).resolve().parent / ".streamlit"
if (ASSETS / "console.css").is_file():
    st.html(ASSETS / "console.css")
BASE = os.getenv("IAE_API_URL", "http://127.0.0.1:8000").rstrip("/")
KEY = os.getenv("IAE_API_KEY", "")
state = st.session_state


def request(method, path, **kwargs):
    if not KEY:
        raise RuntimeError(
            "No service key configured. Contact the application operator."
        )
    try:
        with httpx.Client(
            timeout=httpx.Timeout(300, connect=4), trust_env=False
        ) as client:
            response = client.request(
                method, BASE + path, headers={"X-API-Key": KEY}, **kwargs
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            {
                401: "Service credentials were rejected.",
                403: "This operation requires additional permissions.",
                409: "Details changed or approval expired. Review a fresh preview.",
                422: "Check the supplied fields and try again.",
            }.get(
                exc.response.status_code, "The service could not complete this request."
            )
        ) from None
    except httpx.TimeoutException:
        raise RuntimeError(
            "Request timed out. Check Execution History before retrying."
        ) from None
    except (OSError, httpx.HTTPError, ValueError):
        raise RuntimeError(
            "API unavailable. Check the service connection and try again."
        ) from None


@st.cache_data(ttl=30, show_spinner=False)
def connectivity(base):
    results = {}
    with httpx.Client(timeout=2, trust_env=False) as client:
        for name, path, expected in [
            ("API", "/health", "ok"),
            ("PostgreSQL", "/ready", "ready"),
        ]:
            try:
                data = client.get(base + path).raise_for_status().json()
                results[name] = (
                    "Ready" if data.get("status") == expected else "Unverified"
                )
            except (OSError, httpx.HTTPError, ValueError, AttributeError):
                results[name] = "Unavailable" if name == "API" else "Unverified"
    try:
        with httpx.Client(base_url=SERVER, trust_env=False) as client:
            props(client)
        results["Local Qwen"] = "Ready"
    except (
        OSError,
        httpx.HTTPError,
        Invalid,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        results["Local Qwen"] = "Unverified"
    return results, datetime.now(UTC)


def local_time(instant):
    try:
        zone = ZoneInfo(st.context.timezone) if st.context.timezone else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    return instant.astimezone(zone).strftime("%H:%M:%S %Z (UTC%z)")


def label(field):
    return {
        "part_code": "SKU",
        "customer_po": "Customer PO",
        "requested_date": "Requested delivery",
        "po_refs": "PO references",
        "enough": "Sufficient",
        "id": "ID",
    }.get(field, str(field).replace("_", " ").capitalize())


def clean(data):
    if isinstance(data, dict):
        return {
            k: clean(v)
            for k, v in data.items()
            if k not in {"approval_token", "_source", "_sender", "actor"}
        }
    if isinstance(data, (list, tuple)):
        return [clean(v) for v in data]
    return data


def cell(value):
    if isinstance(value, dict):
        return " · ".join(f"{label(k)} = {cell(v)}" for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return ", ".join(map(cell, value))
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return "—" if value is None else str(value)


def table(rows, key=None):
    if not rows:
        st.info("No matching records.")
        return
    if key and len(rows) > 25:
        page = st.number_input("Table page", 1, (len(rows) + 24) // 25, key=key)
        st.caption(
            f"Rows {25 * (page - 1) + 1}–{min(25 * page, len(rows))} of {len(rows)}"
        )
        rows = rows[25 * (page - 1) : 25 * page]
    frame = pd.DataFrame(
        [
            {label(k): cell(v) for k, v in row.items()}
            if isinstance(row, dict)
            else {"Value": cell(row)}
            for row in rows
        ]
    )
    st.dataframe(frame, width="stretch", hide_index=True)


def details(data):
    table([{"field": label(k), "value": v} for k, v in data.items()])


def business(data, key, query=None):
    if isinstance(data, list):
        table(data, key)
    elif isinstance(data, dict) and "records" in data:
        limit = data.get("limit") or 200
        total = data.get("total", len(data["records"]))
        st.caption(f"{total:,} matching records")
        if query is not None and total > limit:
            offset = data.get("offset", 0)
            page = st.number_input(
                "Result page",
                1,
                (total + limit - 1) // limit,
                value=offset // limit + 1,
                key="server" + key,
            )
            if (page - 1) * limit != offset:
                cache = state.setdefault("pages", {})
                try:
                    if cache.get(key, {}).get("offset") != (page - 1) * limit:
                        result = request(
                            "POST",
                            "/agent/records/page",
                            json={
                                "request_id": key,
                                "query": query
                                | {"limit": limit, "offset": (page - 1) * limit},
                            },
                        )
                        cache[key] = result["data"]
                    data = cache[key]
                except (RuntimeError, KeyError, TypeError):
                    st.warning(
                        "Could not load this page. Return to the previous page or refine the query."
                    )
                    return
        if query is None and total > len(data["records"]):
            offset = data.get("offset", 0)
            st.caption(
                f"The service returned {len(data['records'])} rows starting at offset {offset}. Refine the query to see other matches."
            )
        table(data["records"], key + str(data.get("offset", 0)))
    elif isinstance(data, dict):
        quantities = [
            k
            for k in (
                "available",
                "outstanding",
                "shipped",
                "ordered",
                "on_hand",
                "reserved",
                "shortage",
                "enough",
                "sufficient",
                "quantity",
                "fulfilled",
                "required",
            )
            if k in data
        ][:3]
        if quantities:
            for col, k in zip(st.columns(len(quantities)), quantities):
                col.metric(label(k), cell(data[k]))
        fields = {
            k: v
            for k, v in data.items()
            if k not in quantities and not isinstance(v, (list, dict))
        }
        if fields:
            details(fields)
        for k, v in data.items():
            if isinstance(v, (list, dict)):
                st.markdown(f"**{label(k)}**")
                business(v, key + k)
    else:
        st.text(cell(data))


def path_label(path):
    return {
        "direct": "Direct",
        "llmcompiler": "LLMCompiler",
        "planner": "LLMCompiler",
        "hamilton": "Hamilton",
        "workflow": "Hamilton",
    }.get(path, path or "Unknown")


def order_customers(response):
    """Join the verified pair by dependency, never by tool completion order."""
    evidence = {str(k): v for k, v in response.get("evidence", {}).items()}
    tasks = (response.get("plan") or {}).get("tasks", [])
    if not tasks or any(
        t["tool"] not in {"get_order_status", "get_customer"} for t in tasks
    ):
        return []
    rows = []
    for task in tasks:
        if task["tool"] != "get_customer" or len(task.get("dependencies", [])) != 1:
            continue
        source = str(task["dependencies"][0])
        order = evidence.get(source, {}).get("data")
        customer = evidence.get(str(task["id"]), {}).get("data")
        if (
            not order
            or not customer
            or not order.get("customer_code")
            or order["customer_code"] != customer.get("code")
        ):
            return []
        rows.append(
            {
                "sales_order": order["id"],
                "status": order["status"],
                "customer_code": customer["code"],
                "name": customer["name"],
                "email": customer["email"],
                "active": customer["active"],
            }
        )
    return rows if len(rows) * 2 == len(tasks) else []


def display_response(r):
    status = r.get("status", "unknown")
    br = r.get("business_response") or {}
    outcome = br.get("outcome")
    items = list((r.get("evidence") or {}).values())
    direct = (r.get("tool_result") or {}).get("data")
    if isinstance(direct, dict) and "data" in direct:
        direct = direct["data"]
    relationships = order_customers(r) if items and status == "succeeded" else []
    if status == "committed_unverified":
        st.warning(
            r.get("answer")
            or "Transaction committed, but post-commit verification did not complete. Do not retry blindly—inspect the order first."
        )
    elif status in {"failed", "timed_out", "cancelled", "forbidden", "blocked"}:
        st.error(
            r.get("answer")
            if status == "failed" and r.get("workflow")
            else f"{label(status)}. Check the identifiers and review Execution History before retrying."
        )
    elif status in {"clarify", "unsupported", "human_review", "approval_required", "rejected", "stale_approval"}:
        st.warning(r.get("answer") or label(r.get("reason", status)))
    elif outcome == "partial":
        st.warning("Partial results returned — some requested details could not be fully verified.")
        st.text(r.get("answer") or "")
    elif r.get("projected") or (len(items)==1 and items[0]["tool"]=="resolve_po_party"):
        st.text(r["answer"])
    elif any(i["tool"]=="resolve_master_name" for i in items):
        for n,item in enumerate(items):
            data=item["data"]
            if item["tool"]=="resolve_master_name":
                if data.get("state")=="unique":
                    st.text(f'{data["name"]} ({data["key"]})')
            elif item["tool"]=="check_order_inventory_sufficiency" and isinstance(data,list):
                if data:
                    table([{"order_id":row["order_id"],"sufficient":row["sufficient"]} for row in data],f"{r['request_id']}-{n}")
                    st.caption("Independent order assessments. Shared stock is not jointly allocated.")
            else:
                business(data,f"{r['request_id']}-{n}")
    elif direct is not None:
        business(direct, r["request_id"], r.get("query"))
    elif relationships:
        st.markdown("**Customer details by sales order**")
        table(relationships, r["request_id"])
    elif items:
        datasets = [i["data"] for i in items]
        if len(items) > 1 and all(
            isinstance(d, dict)
            and not any(isinstance(v, (dict, list)) for v in d.values())
            for d in datasets
        ):
            comparison = pd.DataFrame(
                [{label(k): cell(v) for k, v in d.items()} for d in datasets]
            ).T
            comparison.columns = [
                f"{n} · {label(i['tool'])}" for n, i in enumerate(items, 1)
            ]
            st.dataframe(comparison, width="stretch")
        else:
            for n, item in enumerate(items):
                st.markdown(f"**{label(item['tool'])}**")
                business(item["data"], f"{r['request_id']}-{n}")
    else:
        st.text(r.get("answer") or label(status))
    result = (r.get("result") or {}).get("data")
    if status == "succeeded" and isinstance(result, dict) and result.get("id"):
        st.success(
            f"Order confirmation · {result['id']} · {result.get('status', status)}"
        )
    latency = r.get("total_latency_ms")
    if latency is None:
        latency = (r.get("metrics") or {}).get("total_ms")
    timing = (
        f"{duration(latency)} total"
        if latency is not None
        else f"{duration(r['client_ms'])} round trip"
    )
    verification = (
        "Verified records"
        if status == "succeeded"
        and (items or direct is not None or result or r.get("email_identity_check"))
        else label(status)
    )
    st.caption(
        f"{path_label(r.get('path') or r.get('route'))}   ·   {timing}   ·   {verification}"
    )
    with st.expander("Technical details"):
        st.json(clean(r), expanded=False)


def duplicate(key, signature):
    previous, when = state.get(key, (None, 0))
    now = perf_counter()
    if signature == previous and now - when < 2:
        st.info("This request was already submitted.")
        return True
    state[key] = (signature, now)
    return False


def workspace():
    left, right = st.columns([3, 1])
    left.caption(
        "Requests run independently. Include the identifiers in each question."
    )
    if right.button("New Conversation", icon=":material/add:", width="stretch"):
        clear_chat(state)
        state["turns"] = []
        state["pages"] = {}
        state.pop("chat_guard", None)
    turns = state.setdefault("turns", [])
    question = st.chat_input(
        "Ask about inventory, orders or production", disabled=not KEY
    )
    if not turns and not question:
        st.subheader("What would you like to check?")
        for col, suggestion in zip(
            st.columns(3),
            [
                "Check inventory for IT-012-OP",
                "Show pending orders",
                "List production work in progress",
            ],
        ):
            if col.button(suggestion, width="stretch", disabled=not KEY):
                question = suggestion
        for col, suggestion in zip(
            st.columns(3),
            [
                "Find the top five customers by outstanding order value",
                "Show the average unit price of each part category",
                "Which suppliers have more than three different parts out of stock?",
            ],
        ):
            if col.button(suggestion, width="stretch", disabled=not KEY):
                question = suggestion
    for turn in turns:
        with st.chat_message("user"):
            st.text(turn["query"])
        with st.chat_message("assistant"):
            if turn["error"]:
                st.error(turn["error"])
            else:
                display_response(turn["response"])
    if question and question.strip():
        if duplicate("chat_guard", question.strip()):
            return
        uid = str(uuid4())
        begin_request(state, uid, question)
        with st.chat_message("user"):
            st.text(question)
        with (
            st.chat_message("assistant"),
            st.spinner("Checking business records…", show_time=True),
        ):
            start = perf_counter()
            try:
                reply = request(
                    "POST", "/agent/ask", json={"question": question, "run_id": uid}
                )
                reply.update(request_id=uid, client_ms=(perf_counter() - start) * 1000)
                done = finish_request(state, uid, response=reply)
            except RuntimeError as exc:
                done = finish_request(state, uid, error=exc)
            if done:
                turns.append(state.local_execution_history[0])
                st.rerun()


def extract_attachment(upload):
    """Read supported text attachments locally; never execute attachment content."""
    if upload is None:
        return ""
    suffix = upload.name.rsplit(".", 1)[-1].lower() if "." in upload.name else ""
    raw = upload.getvalue()
    if suffix in {"txt", "md", "eml", "csv"}:
        return raw.decode("utf-8-sig")
    if suffix == "pdf":
        import fitz

        with fitz.open(stream=raw, filetype="pdf") as document:
            return "\n".join(page.get_text() for page in document)
    if suffix == "docx":
        from io import BytesIO

        from docx import Document

        return "\n".join(
            paragraph.text for paragraph in Document(BytesIO(raw)).paragraphs
        )
    raise ValueError("Attachment type is unsupported; use PDF, DOCX or a text file.")


def process_email(sender, subject, body, attachment_text, request_id):
    start = perf_counter()
    content = body.strip()
    if attachment_text.strip():
        content = f"{content}\n\nAttachment content:\n{attachment_text.strip()}"
    analysis = analyze_email(subject, content)
    email_state = st.session_state.setdefault("email_run_state", {})
    begin_request(email_state, request_id, f"Email: {subject.strip()}")
    st.session_state["email_request"] = {
        "request_id": request_id,
        "sender": sender,
        "subject": subject,
        "body": body,
        "attachment_text": attachment_text,
        "analysis": analysis.__dict__,
    }
    structured_po = bool(analysis.entities.get("po_refs"))
    tx_kind = analysis.transaction_kind
    source = f"Subject: {subject.strip()}\n\n{content}"
    if analysis.route == "workflow" and tx_kind == "amend_order":
        response = request(
            "POST",
            "/agent/workflows/amend/preview",
            json={"source": source, "sender": sender, "run_id": request_id},
        )
        response["path"] = "hamilton"
        response["_source"] = source
        response["_sender"] = sender
    elif analysis.route == "workflow" and tx_kind == "cancel_order":
        response = request(
            "POST",
            "/agent/workflows/cancel/preview",
            json={"source": source, "sender": sender, "run_id": request_id},
        )
        response["path"] = "hamilton"
        response["_source"] = source
        response["_sender"] = sender
    elif analysis.route == "workflow" and structured_po:
        response = request(
            "POST",
            "/agent/workflows/po/preview",
            json={"source": source, "sender": sender, "run_id": request_id},
        )
        response["path"] = "hamilton"
        response["_source"] = source
        response["_sender"] = sender
    else:
        response = request(
            "POST",
            "/agent/email/inquiry",
            json={
                "sender": sender,
                "subject": subject.strip(),
                "body": content,
                "run_id": request_id,
            },
        )
    response["client_ms"] = (perf_counter() - start) * 1000
    response["request_id"] = request_id
    response["email_reply_draft"] = draft_reply(sender, subject, response)
    finish_request(email_state, request_id, response=response)


def approval(r, email, session):
    uid = r["request_id"]
    workflow = r.get("workflow") or "create_order"
    approve_path = {
        "create_order": "/agent/workflows/po/approve",
        "amend_order": "/agent/workflows/amend/approve",
        "cancel_order": "/agent/workflows/cancel/approve",
    }.get(workflow, "/agent/workflows/po/approve")
    button_label = {
        "create_order": "Approve and create order",
        "amend_order": "Approve and amend order",
        "cancel_order": "Approve and cancel order",
    }.get(workflow, "Approve and create order")
    if session.get("attempted") == uid:
        st.warning(
            "Approval submitted. Check Execution History before taking further action."
        )
        return
    try:
        tools = request("GET", "/tools", timeout=5)
    except RuntimeError as exc:
        st.warning(str(exc))
        return
    if not any(t["name"] == workflow and t["access"] == "write" for t in tools):
        st.info(
            "Read-only access. An authorized operator must review and approve this order."
        )
        return
    if not r.get("approval_token") or not r.get("master_valid") or not r.get("payload"):
        st.warning("The preview is incomplete. Request a fresh validation.")
        return
    with st.form("approval-" + uid, border=True):
        st.subheader("Operator approval")
        p = r["payload"]
        if workflow == "create_order":
            summary = f"{p['customer_code']}  ·  {p['customer_po']}  ·  {len(p['lines'])} lines  ·  Requested delivery {p['requested_date']}"
        elif workflow == "amend_order":
            summary = f"Amend {p['order_id']} (v{p['expected_version']})  ·  {p['customer_code']}  ·  {len(p['lines'])} lines  ·  Requested delivery {p['requested_date']}"
        else:
            summary = f"Cancel {p['order_id']} (v{p['expected_version']})  ·  {p['customer_code']}"
        st.text(summary)
        confirmed = st.checkbox(
            "I verified the original message and quantities and authorize this order.",
            key="confirm-" + uid,
        )
        clicked = st.form_submit_button(button_label, type="primary")
        rejected = st.form_submit_button("Reject request")
    if rejected:
        session["attempted"] = uid
        declined = dict(
            r,
            status="rejected",
            answer="Operator rejected this request; no database changes were made.",
            email_reply_draft=draft_reply(
                email["sender"],
                email["subject"],
                {
                    "status": "human_review",
                    "workflow": workflow,
                    "reason": "operator_rejected",
                },
            ),
        )
        finish_request(session, uid, response=declined)
        st.rerun()
    if clicked and not confirmed:
        st.warning("Confirm the transaction before approving.")
    if clicked and confirmed:
        session["attempted"] = uid
        ref = p.get("customer_po") or p.get("order_id") or workflow
        begin_request(session, uid, "Approve " + str(ref))
        with st.spinner(
            "Revalidating and submitting the signed order…", show_time=True
        ):
            start = perf_counter()
            try:
                body = {
                    "source": r["_source"],
                    "sender": r["_sender"],
                    "approval_token": r["approval_token"],
                    "run_id": uid,
                }
                if workflow != "create_order":
                    body["payload"] = p
                result = request("POST", approve_path, json=body)
                result.update(
                    request_id=uid,
                    path="hamilton",
                    workflow=workflow,
                    client_ms=(perf_counter() - start) * 1000,
                )
                result["email_reply_draft"] = draft_reply(
                    email["sender"], email["subject"], result
                )
                finish_request(session, uid, response=result)
            except RuntimeError as exc:
                finish_request(
                    session,
                    uid,
                    error=f"{exc} Check Execution History before submitting again.",
                )
        st.rerun()


def email_workspace():
    st.caption(
        "Simulated inbox · Sender matching does not authenticate mailbox ownership. Replies are drafts only."
    )
    incoming, review = st.container(key="inbox").columns([5, 6], gap="medium")
    incoming.subheader("Incoming email")
    sample = incoming.selectbox("Sample email", ["Custom email", *SAMPLES])
    session = state.setdefault("email_run_state", {})
    if state.get("sample") != sample:
        state.sample = sample
        state.email_inputs = SAMPLES.get(sample, {})
        session.clear()
    fields = state.email_inputs
    with incoming.form("inbox-" + sample):
        sender = st.text_input("Sender", fields.get("sender", ""))
        subject = st.text_input("Subject", fields.get("subject", ""))
        body = st.text_area("Email body", fields.get("body", ""), height=145)
        upload = st.file_uploader(
            "Optional attachment", type=["pdf", "docx", "txt", "md", "eml", "csv"]
        )
        submitted = st.form_submit_button(
            "Process Email", type="primary", disabled=not KEY
        )
    review.subheader("Message review")
    output = review.empty()
    if submitted and not duplicate(
        "mail_guard", (sender, subject, body, upload.file_id if upload else None)
    ):
        output.empty()
        state.email_inputs = {"sender": sender, "subject": subject, "body": body}
        session.clear()
        uid = str(uuid4())
        begin_request(session, uid, "Email: " + subject)
        try:
            attachment = extract_attachment(upload)
        except Exception:  # noqa: BLE001 - isolate third-party document parser errors
            finish_request(
                session, uid, error="Unable to read this attachment. Try a text export."
            )
        else:
            if (
                not sender.strip()
                or not subject.strip()
                or not (body.strip() or attachment.strip())
            ):
                finish_request(
                    session,
                    uid,
                    error="Enter a sender, subject and message or readable attachment.",
                )
            else:
                with st.spinner(
                    "Checking the message against business records…", show_time=True
                ):
                    try:
                        process_email(
                            sender.strip(), subject.strip(), body, attachment, uid
                        )
                    except RuntimeError as exc:
                        finish_request(session, uid, error=exc)
                    except ValueError:
                        finish_request(
                            session,
                            uid,
                            error="Check the email format and identifiers.",
                        )
    if session.get("current_error"):
        output.error(session["current_error"])
    email = state.get("email_request", {})
    r = session.get("current_response")
    if not r or r["request_id"] != email.get("request_id"):
        if not session.get("current_error"):
            output.info(
                "Process a message to review its intent, business records and unsent reply."
            )
        return
    with output.container():
        if r["status"] == "approval_required" and r.get("approval_token"):
            st.warning("Pending operator approval · No order placed")
        elif r["status"] == "committed_unverified":
            st.warning("Committed · Post-commit verification pending — do not retry blindly")
        elif r["status"] == "rejected":
            st.info("Request rejected by operator · No database changes made")
        elif r["status"] == "human_review":
            st.error("Order blocked · Review the validation details")
        elif r["status"] == "succeeded" and (
            (r.get("result") or {}).get("data") or {}
        ).get("id"):
            st.success("Order committed")

        with st.expander("Original message"):
            st.text(
                f"{email['sender']}\n{email['subject']}\n\n{email['body']}\n{email['attachment_text']}"
            )
        analysis = email["analysis"]
        table(
            [
                {
                    "category": label(analysis["category"]),
                    "intent": label(analysis["primary_intent"]),
                    "transaction_type": label(analysis["transaction_kind"])
                    if analysis.get("transaction_kind")
                    else "—",
                    "additional_intents": analysis["secondary_intents"] or "—",
                }
            ]
        )
        entities = {k: v for k, v in analysis["entities"].items() if v}
        if entities:
            st.markdown("**Extracted details**")
            details(entities)
        if r.get("master_valid"):
            st.success("Customer, reference and exact SKUs verified.")
        if r.get("current"):
            st.markdown("**Existing order details**")
            details({k: v for k, v in r["current"].items() if k != "lines"})
            if r["current"].get("lines"):
                with st.expander("Existing order lines"):
                    table(r["current"]["lines"])
        if r.get("proposed_changes"):
            st.markdown("**Proposed changes**")
            pc = r["proposed_changes"]
            if pc.get("requested_date_changed"):
                st.text(
                    f"Requested delivery date: {pc['previous_requested_date']} → {pc['new_requested_date']}"
                )
            if pc.get("line_changes"):
                table(pc["line_changes"])
        if r.get("validation"):
            st.markdown("**Validation results**")
            details(r["validation"])
        if r.get("reservation_deltas"):
            st.markdown("**Inventory reservation impact**")
            table(r["reservation_deltas"])
        if r.get("reservations_to_release"):
            st.markdown("**Inventory reservations to release**")
            table(r["reservations_to_release"])
        if r.get("shipments"):
            with st.expander("Shipments"):
                table(r["shipments"])
        if r.get("payload"):
            st.markdown("**Validated transaction payload**")
            details({k: v for k, v in r["payload"].items() if k != "lines"})
        lines = (
            r.get("inventory")
            or r.get("parsed_lines")
            or (analysis["order_lines"] if not r.get("result") else [])
        )
        if lines and not r.get("reservation_deltas"):
            st.markdown("**Order lines**")
            table(
                [
                    dict(
                        line,
                        exact_sku="Verified" if r.get("master_valid") else "Unverified",
                    )
                    for line in lines
                ]
            )
        if r.get("workflow_dag"):
            with st.expander("Hamilton execution graph"):
                table(r["workflow_dag"].get("nodes", []))
        if r.get("missing_fields"):
            st.warning("Missing details · " + cell(r["missing_fields"]))
        if r.get("source_evidence"):
            with st.expander("Source evidence"):
                table(r["source_evidence"])
        st.subheader("Business response")
        display_response(r)
        if r["status"] == "approval_required":
            approval(r, email, session)
        st.subheader("Reply draft · unsent")
        st.text_area(
            "Draft for review",
            r["email_reply_draft"],
            height=195,
            key=r["request_id"] + r["status"],
        )


def invocation_label(row):
    attempts = (row.get("metrics") or {}).get("attempts")
    if attempts is None:
        return "—"
    return (
        "Invoked"
        if any(a.get("slm_invoked") for a in attempts)
        else "No invocation recorded"
    )


def history():
    try:
        records = request("GET", "/agent/runs?limit=100", timeout=8)
    except RuntimeError as exc:
        st.error(str(exc))
        return
    st.caption("Latest 100 requests for this API identity · Dates as recorded")
    a, b, c, d = st.columns([2, 1, 1, 1])
    query = a.text_input("Search", placeholder="Question or ID").casefold()
    routes = b.multiselect(
        "Route", sorted({path_label(r.get("path")) for r in records})
    )
    statuses = c.multiselect("Status", sorted({r["status"] for r in records}))
    day = d.date_input("Date", value=None)
    rows = {
        r["id"]: r
        for r in records
        if query in (r["id"] + " " + (r.get("input") or "")).casefold()
        and (not routes or path_label(r.get("path")) in routes)
        and (not statuses or r["status"] in statuses)
        and (not day or str(r["created_at"]).startswith(str(day)))
    }
    if not rows:
        st.info("No recorded requests match this view.")
        return

    def summary(uid):
        r = rows[uid]
        return f"{str(r['created_at'])[:19]} · {path_label(r.get('path'))} · {r['status']} · {(r.get('input') or '')[:75]} · {uid[:8]}"

    table(
        [
            {
                "time": str(r["created_at"])[:19],
                "request": (r.get("input") or "")[:90],
                "route": path_label(r.get("path")),
                "status": r["status"],
                "latency": duration((r.get("metrics") or {}).get("total_ms")),
                "model": invocation_label(r),
            }
            for r in rows.values()
        ]
    )
    st.divider()
    st.subheader("Execution details")
    uid = st.selectbox("Inspect request", list(rows), format_func=summary)
    try:
        record = request("GET", f"/agent/runs/{uid}", timeout=8)
    except RuntimeError as exc:
        st.error(str(exc))
        return
    trace = record.get("trace") or {}
    metrics = record.get("metrics") or {}
    attempts = trace.get("slm_invocation", metrics.get("attempts"))
    invoked = [a for a in attempts or [] if a.get("slm_invoked")]
    skipped = any(
        s.get("id") == "planner" and s.get("status") == "skipped"
        for s in trace.get("stages", [])
    )
    usage = {
        "Route": path_label(record.get("path")),
        "LLM calls": len(invoked)
        if invoked or attempts == [] or skipped
        else "Unknown",
    }
    for k in ("prompt_tokens", "generated_tokens"):
        usage[label(k)] = (
            sum(a[k] for a in invoked)
            if invoked and all(a.get(k) is not None for a in invoked)
            else "—"
        )
    for col, (k, v) in zip(st.columns(4), usage.items()):
        col.metric(k, v)
    st.caption(
        f"{label(record.get('status', 'unknown'))}  ·  {duration(metrics.get('total_ms'))}  ·  {uid}"
    )
    st.text(record.get("input") or "Request")
    if record.get("intent") or record.get("route"):
        with st.expander("Intent and route"):
            for field in ("intent", "route"):
                if isinstance(record.get(field), dict):
                    details(record[field])
    st.caption(
        "Arrows show recorded flow. Independent tasks may run in parallel. Dependency edges require preceding results."
    )
    if trace or record.get("tasks"):
        st.graphviz_chart(
            execution_graph(record, dark=st.context.theme.type != "light").source,
            width="stretch",
        )
    if record.get("final_answer"):
        with st.expander("Recorded answer"):
            st.text(record["final_answer"])
    nodes = [
        *trace.get("stages", []),
        *invoked,
        *record.get("tasks", []),
        *(trace.get("tool_calls", []) if not record.get("tasks") else []),
        *trace.get("pagination_calls", []),
        *(trace.get("workflow_dag") or {}).get("nodes", []),
    ]
    for node in nodes:
        name = (
            node.get("tool")
            or node.get("label")
            or node.get("id")
            or "Model invocation"
        )
        status = node.get("status", "")
        if not status and node.get("tool"):
            status = call_status(node)
        elapsed = node.get("elapsed_ms")
        timing = f" · {duration(elapsed)}" if elapsed is not None else ""
        prefix = f"Task {node['task_id']} · " if "task_id" in node else ""
        with st.expander(f"{prefix}{name} · {status}{timing}"):
            if "dependencies" in node:
                st.caption(
                    "Depends on " + cell(node["dependencies"])
                    if node["dependencies"]
                    else "Independent task"
                )
            if node.get("validation_error"):
                st.warning(label(node["validation_error"]))
                if node.get("correction_hint"):
                    st.text(node["correction_hint"])
            if node.get("structured_plan"):
                st.markdown("**Proposed plan**")
                st.json(clean(node["structured_plan"]), expanded=False)
            if node.get("error_code"):
                st.error(label(node["error_code"]))
            if node.get("arguments"):
                st.markdown("**Validated arguments**")
                details(clean(node["arguments"]))
            result = node.get("result", node.get("data"))
            if result is not None:
                st.markdown("**Recorded result**")
                st.json(clean(result), expanded=False)
            if node.get("details"):
                st.text(cell(clean(node["details"])))
            if not node.get("arguments") and result is None and not node.get("details"):
                details(
                    clean(
                        {
                            k: v
                            for k, v in node.items()
                            if k not in {"structured_plan", "correction_hint"}
                        }
                    )
                )
    with st.expander("Advanced details · structured trace"):
        st.json(clean(record), expanded=False)


sections = {
    "Agent Workspace": workspace,
    "Email Automation": email_workspace,
    "Execution History": history,
    "Performance & Evaluation": lambda: dashboard(
        Path(__file__).resolve().parent / ".phase7"
    ),
}
navigation = {
    "Agent Workspace": ("forum", "Workspace"),
    "Email Automation": ("mail", "Email Automation"),
    "Execution History": ("account_tree", "Execution History"),
    "Performance & Evaluation": ("analytics", "Analytics"),
}


def nav_label(name):
    icon, title = navigation[name]
    return f":material/{icon}:  {title}"


with st.sidebar:
    st.subheader(":material/precision_manufacturing: Industrial Agent")
    section = st.radio(
        "Navigation",
        list(sections),
        format_func=nav_label,
        label_visibility="collapsed",
        width="stretch",
    )
    st.divider()
    if (ASSETS / "theme_controls.html").is_file():
        st.html(ASSETS / "theme_controls.html", unsafe_allow_javascript=True)
    a, b = st.columns([4, 1], vertical_alignment="center")
    a.markdown("**Services**")
    if b.button(
        "", icon=":material/refresh:", help="Refresh service checks", key="refresh"
    ):
        connectivity.clear()
    results, checked = connectivity(BASE)
    for name, status in results.items():
        color = {"Ready": "green", "Unavailable": "red"}.get(status, "orange")
        st.markdown(f":{color}[●]  {name}　:{color}[{status}]")
    st.caption(f"Checked {local_time(checked)}")
st.title(navigation[section][1])
if not KEY and section != "Performance & Evaluation":
    st.warning("API access requires IAE_API_KEY. Local reports remain available.")
sections[section]()
