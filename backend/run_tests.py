#!/usr/bin/env python
"""One-shot test runner for this repo on a machine where the tree sits under OneDrive.

Why: when OneDrive "files on demand" leaves source or site-packages files as
cloud-only placeholders, importing them can fail (OSError Errno 22) or hang, and a
venv inside the synced folder breaks the same way. So this runner:

  1. creates/uses a venv OUTSIDE OneDrive,
  2. pip-installs a loose minimal dep set there (requirements.txt can have pin
     conflicts, e.g. google-api-core[grpc] vs grpcio-status),
  3. copies this app + tests out of OneDrive with real file IO (shutil, not `cp`),
  4. runs pytest from the scratch copy.

Usage:
    python run_tests.py -q                        # full suite (MOCK_LLM=1 default)
    python run_tests.py tests/test_core.py -k retry

Extra args are forwarded to pytest. Env passthrough (MOCK_LLM=0, etc.) is respected.
Scratch location override: TRIPWIRE_TEST_SCRATCH (default = a tripwire_tests dir under
the system temp; reuse it across runs so the venv+deps survive).
"""
import os
import shutil
import subprocess
import sys
import tempfile

# Extra args are forwarded to pytest verbatim.
PYTEST_ARGS = sys.argv[1:]

PROJECT = os.path.dirname(os.path.abspath(__file__))          # .../backend
REPO = os.path.dirname(PROJECT)                        # .../ps4
# The interpreter that runs this script builds the scratch venv (override with
# TRIPWIRE_BASE_PYTHON). Never hard-code a path: it breaks on other machines.
BASE_PYTHON = os.environ.get("TRIPWIRE_BASE_PYTHON") or sys.executable

# Loose dep set covering the import chain. requirements.txt resolution is unreliable
# here (self-conflicting pins), so install these lazily and spread the cost.
# MIN_DEPS are MODULE names (what `import X` uses); MOD_TO_PKG maps to the pip name
# where the two differ (hyphens on PyPI).
MIN_DEPS = ["pydantic", "fastapi", "dotenv", "httpx",
            "pytest", "pytest_asyncio", "motor", "redis", "google.genai"]
MOD_TO_PKG = {"dotenv": "python-dotenv",
              "pytest_asyncio": "pytest-asyncio",
              "google.genai": "google-genai"}

SCRATCH = os.environ.get("TRIPWIRE_TEST_SCRATCH") or os.path.join(
    tempfile.gettempdir(), "tripwire_tests"
)
VENV_PY = (os.path.join(SCRATCH, "venv", "Scripts", "python.exe") if os.name == "nt"
           else os.path.join(SCRATCH, "venv", "bin", "python"))


def sh(cmd, **kw):
    print(f"> {' '.join(cmd)}")
    return subprocess.run(cmd, **kw)


def ensure_venv():
    if not os.path.exists(VENV_PY):
        sh([BASE_PYTHON, "-m", "venv", os.path.join(SCRATCH, "venv")], check=True)
    r = sh([VENV_PY, "-m", "pip", "--version"], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        # A partially-copied OneDrive venv has silently-broken pip (no output). Recreate.
        shutil.rmtree(os.path.join(SCRATCH, "venv"), ignore_errors=True)
        sh([BASE_PYTHON, "-m", "venv", os.path.join(SCRATCH, "venv")], check=True)


def ensure_deps():
    need = [MOD_TO_PKG.get(m, m) for m in MIN_DEPS if import_fails(m)]
    if need:
        sh([VENV_PY, "-m", "pip", "install", "-q", "--disable-pip-version-check", *need],
           check=True)


def import_fails(mod):
    r = sh([VENV_PY, "-c", f"import {mod}"], capture_output=True)
    return r.returncode != 0


def copy_out():
    """Copy app + tests from the OneDrive tree into scratch using real file IO."""
    for name in ("app", "tests", "conftest.py", "pytest.ini"):
        src = os.path.join(PROJECT, name)
        dst = os.path.join(SCRATCH, name)
        if os.path.isdir(src):
            # Start clean so files deleted from the repo don't linger in the copy.
            shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst,
                            ignore=shutil.ignore_patterns("__pycache__"))
        elif os.path.isfile(src):
            os.makedirs(os.path.dirname(dst) or SCRATCH, exist_ok=True)
            shutil.copy(src, dst)


def main() -> int:
    ensure_venv()
    ensure_deps()
    copy_out()
    env = dict(os.environ)
    env.setdefault("MOCK_LLM", "1")
    cmd = [VENV_PY, "-m", "pytest", *PYTEST_ARGS]
    return sh(cmd, cwd=SCRATCH, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
