"""Write only the supplied secrets to a private WSL dotenv file outside the project."""

import os
import sys
from getpass import getpass
from pathlib import Path

from dotenv import set_key

if not (sys.stdin.isatty() and sys.stderr.isatty()):
    raise SystemExit("Use an interactive WSL terminal")
os.umask(0o077)
directory = Path.home() / ".config/industrial-agent-engine"
directory.mkdir(mode=0o700, parents=True, exist_ok=True)
path = directory / ".env"
if directory.is_symlink() or path.is_symlink():
    raise SystemExit("Refusing to write to a symlink")
path.touch(mode=0o600, exist_ok=True)
path.chmod(0o600)
for key in ("PGPASSWORD", "OPENROUTER_API_KEY"):
    value = getpass(f"{key} (hidden, Enter to leave unchanged): ")
    if value:
        set_key(str(path), key, value.replace("\\", "\\\\"), quote_mode="always")
print("Configuration saved in ~/.config/industrial-agent-engine/.env")
