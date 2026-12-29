"""Page routes must exist in the Docker image, with and without DEBUG."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

# main.py registers the routes at import time, hence a fresh interpreter.
SCRIPT = """
import os, sys
real = {name: getattr(os.path, name) for name in ("isdir", "exists")}
present = sys.argv[1] == "image"
for name, func in real.items():
    setattr(os.path, name, lambda p, f=func: present if str(p) == "/app/static" else f(p))
from app.main import app
paths = {getattr(route, "path", None) for route in app.routes}
wanted = {"/print-jobs/{id}", "/spools/{id}", "/filaments/{id}", "/printers/{id}"}
print("ROUTES", len(wanted & paths))
"""


@pytest.mark.parametrize(
    "place,debug,expected",
    [("image", "true", 4), ("image", "false", 4), ("checkout", "true", 0), ("checkout", "false", 0)],
)
def test_page_routes(place, debug, expected, tmp_path):
    env = {
        **os.environ,
        "DEBUG": debug,
        "LOG_TO_FILE": "false",
        "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
        "PLUGINS_DIR": str(tmp_path),
    }
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT, place], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert f"ROUTES {expected}" in result.stdout
