"""Prompt only in WSL. Preserve all existing Phase 1 secrets."""

import os
import sys
from getpass import getpass
from secrets import token_urlsafe

from dotenv import dotenv_values, set_key

from industrial.db import PRIVATE

if not sys.stdin.isatty() or not sys.stderr.isatty():
    raise SystemExit("Run from your WSL terminal")
os.umask(0o077)
PRIVATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
if PRIVATE.parent.is_symlink() or PRIVATE.is_symlink():
    raise SystemExit("Refusing symlinks")
PRIVATE.touch(exist_ok=True, mode=0o600)
PRIVATE.chmod(0o600)
current = dotenv_values(PRIVATE, interpolate=False)
for name, user in [
    ("PGPASSWORD", "agent_user"),
    ("MIGRATOR_PASSWORD", "industrial_migrator"),
]:
    value = getpass(f"Password for {user} (leave blank to keep): ")
    if value:
        set_key(str(PRIVATE), name, value.replace("\\", "\\\\"), quote_mode="always")
    elif not current.get(name):
        raise SystemExit(f"Missing {name}")
for name in ("READER_API_KEY", "OPERATOR_API_KEY"):
    if not current.get(name):
        set_key(str(PRIVATE), name, token_urlsafe(32))
print("Private Phase 2 settings saved outside the repository.")
