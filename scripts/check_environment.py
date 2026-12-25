"""Phase 1 checks. Missing prerequisites produce a nonzero exit."""

import importlib
import re
import subprocess
import sys
import tomllib
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def health():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    app = FastAPI()

    @app.get("/health")
    async def status():
        return {"ok": True}

    async def request():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/health")
            response.raise_for_status()
            assert response.json() == {"ok": True}

    import asyncio
    import socket

    try:
        pair = socket.socketpair()
    except PermissionError:
        # Single-threaded ASGI probe in a sandbox without socket pairs.
        class LocalLoop(asyncio.SelectorEventLoop):
            def _make_self_pipe(self):
                pass

            def _close_self_pipe(self):
                pass

        with asyncio.Runner(loop_factory=LocalLoop) as runner:
            runner.run(request())
    else:
        for sock in pair:
            sock.close()
        asyncio.run(request())


def run(script, *args):
    subprocess.run([sys.executable, ROOT / "scripts" / script, *args], check=True)


def encoder():
    subprocess.run(
        [ROOT / ".venv-encoder/bin/python", ROOT / "scripts/check_encoder.py"],
        check=True,
        timeout=180,
    )


if __name__ == "__main__":
    aliases = {
        "python-dotenv": "dotenv",
        "python-docx": "docx",
        "apache-hamilton": "hamilton",
        "pyseismic-lsr": "seismic",
        "llm2vec": "llm2vec",
    }
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
        "dependencies"
    ]
    full = "--core" not in sys.argv
    failed = False
    seen = set()
    for dep in deps:
        name = re.split(r"[^a-zA-Z0-9_.-]", dep, 1)[0]
        if name in seen:
            continue
        seen.add(name)
        try:
            v = version(name)
            if name != "ruff":
                importlib.import_module(aliases.get(name, name.replace("-", "_")))
            print("PASS", name, v)
        except Exception as exc:  # noqa: BLE001
            failed = True
            print("FAIL", name, type(exc).__name__)
    checks = {"in-process FastAPI": health}
    if full:
        checks.update(
            encoder=encoder,
            PostgreSQL=lambda: run("services.py", "database"),
            retrieval=lambda: run("retrieval_smoke.py"),
            runtime=lambda: run("services.py", "runtime"),
        )
    for label, check in checks.items():
        try:
            check()
            print("PASS", label)
        except Exception as exc:  # noqa: BLE001
            failed = True
            print("FAIL", label, type(exc).__name__)
    import resource

    print(
        f"Smoke process peak RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.1f} MiB"
    )
    sys.exit(int(failed))
