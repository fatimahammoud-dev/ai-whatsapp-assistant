"""Run from the retained Part 1 Docker audit network with synthetic credentials."""

import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet

db = urlparse(os.environ["DATABASE_URL"])
if db.hostname != "part1-audit-1130-db" or db.path != "/postgres":
    raise SystemExit("Expected the isolated Part 1 audit database")
os.environ.update(
    TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
    AGENT_BACKEND="mock",
    REDIS_URL="redis://part1-audit-1130-redis:6379/0",
    DJANGO_SETTINGS_MODULE="config.settings.dev",
    OPENROUTER_API_KEY="",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.append("/test-deps")

if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main(["-q", "--tb=short", "-p", "no:cacheprovider", *sys.argv[1:]]))
