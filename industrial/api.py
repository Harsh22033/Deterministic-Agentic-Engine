"""Authenticated HTTP adapters. No database queries or business rules here."""

import logging
from secrets import compare_digest
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader

from .db import ready, secret
from .planning.routes import router as planner_router
from .registry import TOOLS, Result, invoke
from .schemas import Error, Role

app = FastAPI(
    title="Industrial tools",
    version="0.2",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
header = APIKeyHeader(name="X-API-Key", auto_error=False)
log = logging.getLogger("industrial.api")


def principal(key: Annotated[str | None, Depends(header)]) -> Role:
    """Derive an authenticated principal solely from verified server-side credentials.

    Single-operator deployments configure ``OPERATOR_API_KEY`` (and optional
    ``OPERATOR_ACTOR_ID``). An optional second operator identity may be enabled
    via ``OPERATOR_SECONDARY_API_KEY`` and ``OPERATOR_SECONDARY_ACTOR_ID``.
    Actor identity is never taken from request body or user-controlled headers.
    """
    if not key:
        raise HTTPException(
            401, detail={"code": "unauthorized", "message": "Invalid service credential"}
        )
    reader_key = secret("READER_API_KEY")
    operator_key = secret("OPERATOR_API_KEY")
    secondary_key = secret("OPERATOR_SECONDARY_API_KEY")
    signing_key = secret("APPROVAL_SIGNING_SECRET")

    reader_actor = (secret("READER_ACTOR_ID") or "reader").strip() or "reader"
    operator_actor = (secret("OPERATOR_ACTOR_ID") or "operator").strip() or "operator"
    secondary_actor = (
        (secret("OPERATOR_SECONDARY_ACTOR_ID") or "operator-secondary").strip()
        or "operator-secondary"
    )

    configured: list[tuple[str, str, set[str]]] = [
        (reader_key, reader_actor, {"read"}),
        (operator_key, operator_actor, {"read", "orders:write", "stock:write"}),
    ]
    if secondary_key:
        if secondary_actor == operator_actor or secondary_actor == reader_actor:
            raise HTTPException(
                401, detail={"code": "unauthorized", "message": "Invalid service credential"}
            )
        configured.append(
            (secondary_key, secondary_actor, {"read", "orders:write", "stock:write"})
        )

    # Reject reused keys across credential slots or shared with APPROVAL_SIGNING_SECRET.
    active_keys = [expected for expected, _, _ in configured if expected]
    if signing_key:
        active_keys.append(signing_key)
    for idx, k1 in enumerate(active_keys):
        for k2 in active_keys[idx + 1 :]:
            if compare_digest(k1.encode(), k2.encode()):
                raise HTTPException(
                    401,
                    detail={"code": "unauthorized", "message": "Invalid service credential"},
                )

    for expected, actor, permissions in configured:
        if (
            expected
            and len(expected) >= 32
            and compare_digest(expected.encode(), key.encode())
        ):
            return Role(actor=actor, permissions=permissions)
    raise HTTPException(
        401, detail={"code": "unauthorized", "message": "Invalid service credential"}
    )


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    # Omit raw input, headers and Pydantic context, including email body and attachments.
    execution_id = str(uuid4())
    log.warning("invalid_request execution=%s", execution_id)
    error = Error(
        code="invalid_input",
        message="Check request fields",
        human_review=request.method == "POST",
        fields=tuple(
            ".".join(str(part) for part in err["loc"][:3]) for err in exc.errors()
        ),
    )
    return JSONResponse(
        status_code=422,
        content=Result(execution_id=execution_id, error=error).model_dump(mode="json"),
    )


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/ready")
def readiness():
    try:
        ready()
    except Exception:  # noqa: BLE001
        raise HTTPException(503, "Database unavailable or migration required") from None
    return {"status": "ready"}


@app.get("/tools")
def tools(role: Annotated[Role, Depends(principal)]):
    return [
        tool.describe()
        for tool in TOOLS.values()
        if tool.permission in role.permissions
    ]


def register(tool):
    payload_type = tool.input if tool.write else Annotated[tool.input, Query()]

    def route(
        payload: payload_type,
        response: Response,
        role: Annotated[Role, Depends(principal)],
    ):
        result = invoke(tool.name, payload, role)
        if result.error:
            response.status_code = {
                "forbidden": 403,
                "unresolved_identifier": 404,
                "invalid_input": 422,
                "invalid_date": 422,
                "internal_error": 500,
                "database_error": 503,
                "transient_database": 503,
            }.get(result.error.code, 409)
        return result

    app.add_api_route(
        tool.path,
        route,
        methods=["POST" if tool.write else "GET"],
        name=tool.name,
        description=tool.handler.__doc__,
        response_model=Result[tool.output],
    )


for definition in TOOLS.values():
    register(definition)

app.include_router(planner_router(principal))
