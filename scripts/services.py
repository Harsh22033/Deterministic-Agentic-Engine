"""Phase 1 checks. Never log credentials, connection strings, response bodies or headers."""

import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
FREE_MODEL = "nvidia/nemotron-3.5-super-vl:free"
OPENROUTER = "https://openrouter.ai/api/v1"
DATABASE = "postgresql://agent_user@127.0.0.1:5432/industrial_agent"


class CheckFailed(Exception):
    """Safe to display diagnostic."""


def database():
    import psycopg

    if os.getenv("DATABASE_URL", DATABASE) != DATABASE:
        raise CheckFailed(
            "Expected the password-free local DATABASE_URL in .env.example. Use PGPASSWORD."
        )
    with psycopg.connect(
        DATABASE, hostaddr="127.0.0.1", connect_timeout=5, autocommit=True
    ) as conn:
        row = conn.execute("""
            SELECT session_user, current_user, current_database(), host(inet_server_addr()),
                   inet_server_port(), rolsuper, rolcreatedb, rolcreaterole, rolreplication,
                   rolbypassrls, rolcanlogin, has_database_privilege(current_database(), 'CONNECT'),
                   has_schema_privilege('public','USAGE'), current_setting('listen_addresses')
            FROM pg_roles WHERE rolname=current_user
        """).fetchone()
        if not row or row[:5] != (
            "agent_user",
            "agent_user",
            "industrial_agent",
            "127.0.0.1",
            5432,
        ):
            raise CheckFailed("Unexpected PostgreSQL identity, database or address")
        if any(row[5:10]) or not all(row[10:13]):
            raise CheckFailed(
                "Check privileged role flags, LOGIN, CONNECT and public schema USAGE"
            )
        if not {item.strip() for item in row[13].split(",")} <= {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise CheckFailed(
                "PostgreSQL listen addresses are not restricted to loopback"
            )
        print(
            "Verified PostgreSQL server",
            conn.info.server_version,
            "agent_user on industrial_agent, login, CONNECT, public USAGE, loopback only",
        )


def verify_free_model(model, pricing):
    if (
        model != FREE_MODEL
        or not isinstance(pricing, dict)
        or not {"prompt", "completion"} <= pricing.keys()
    ):
        raise CheckFailed("Missing exact free model or token pricing")
    if any(Decimal(str(cost)) != 0 for cost in pricing.values()):
        raise CheckFailed("Nonzero OpenRouter pricing. No generation allowed")


def validate_reply(reply, structured):
    if not reply.choices or reply.choices[0].finish_reason != "stop":
        raise CheckFailed("Incomplete response")
    text = reply.choices[0].message.content
    if not isinstance(text, str) or not text.strip():
        raise CheckFailed("Missing response content")
    if structured:
        if json.loads(text) != {"status": "ok"}:
            raise CheckFailed("Invalid JSON response schema")
    elif text.strip() != "OK":
        raise CheckFailed("Unexpected simple response")
    usage = reply.usage
    if not usage or any(
        type(v) is not int or v < 0
        for v in (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens)
    ):
        raise CheckFailed("Missing token usage")
    if usage.total_tokens != usage.prompt_tokens + usage.completion_tokens:
        raise CheckFailed("Inconsistent token counts")
    return {
        "input_tokens": usage.prompt_tokens,
        "output_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
    }


def runtime():

    if (
        os.getenv("OPENROUTER_MODEL", FREE_MODEL) != FREE_MODEL
        or os.getenv("OPENROUTER_BASE_URL", OPENROUTER).rstrip("/") != OPENROUTER
    ):
        raise CheckFailed("Only the official free Nemotron endpoint is allowed")
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise CheckFailed(
            "Missing OPENROUTER_API_KEY. Configure it in the private WSL .env"
        )
    import httpx
    from openai import OpenAI

    metrics = {}
    schema = {
        "type": "object",
        "properties": {"status": {"type": "string", "enum": ["ok"]}},
        "required": ["status"],
        "additionalProperties": False,
    }
    with OpenAI(
        base_url=OPENROUTER,
        api_key=key,
        max_retries=0,
        timeout=60,
        http_client=httpx.Client(follow_redirects=False, trust_env=False),
    ) as client:
        response = httpx.get(OPENROUTER + "/models", timeout=15, trust_env=False)
        response.raise_for_status()
        entry = next(
            (m for m in response.json()["data"] if m["id"] == FREE_MODEL), None
        )
        if not entry:
            raise CheckFailed("Free Nemotron unavailable in catalog")
        verify_free_model(entry["id"], entry["pricing"])
        print("Catalog verified", FREE_MODEL, "zero prompt and completion pricing")
        for label, prompt in [
            ("simple", "Respond only with the two letters OK"),
            ("structured", 'Return only the JSON object {"status":"ok"}'),
        ]:
            options = {}
            if label == "structured":
                options["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "status_check",
                        "strict": True,
                        "schema": schema,
                    },
                }
            start = perf_counter()
            reply = client.chat.completions.create(
                model=FREE_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=512,
                extra_body={
                    "provider": {"allow_fallbacks": False, "require_parameters": True},
                    "reasoning": {"enabled": False},
                },
                **options,
            )
            elapsed = round((perf_counter() - start) * 1000, 2)
            metrics[label] = dict(
                latency_ms=elapsed, **validate_reply(reply, label == "structured")
            )
            print(label, metrics[label])
    (ROOT / ".phase1").mkdir(exist_ok=True)
    (ROOT / ".phase1/runtime.json").write_text(json.dumps(metrics, indent=2))


def main(name):
    from dotenv import load_dotenv

    config = Path.home() / ".config/industrial-agent-engine/.env"
    load_dotenv(config, interpolate=False)
    load_dotenv(ROOT / ".env", interpolate=False)
    try:
        {"database": database, "runtime": runtime}[name]()
    except CheckFailed as exc:
        print("FAIL", name, exc)
        return 1
    except Exception as exc:  # noqa: BLE001
        status = getattr(exc, "status_code", None) or getattr(
            getattr(exc, "response", None), "status_code", None
        )
        note = "Check connectivity, credentials and response format"
        if status == 429:
            note = "Rate limited. Wait before rerunning"
        elif "timeout" in type(exc).__name__.lower():
            note = "Timed out. No automatic retry"
        elif isinstance(exc, json.JSONDecodeError):
            note = "Malformed JSON"
        print("FAIL", name, type(exc).__name__, status or "", note)
        return 1
    print("PASS", name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
