#!/usr/bin/env bash
set -e

# Ensure Homebrew & Python.org paths are visible on Apple Silicon & Intel Macs
export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/3.12/bin:/Library/Frameworks/Python.framework/Versions/3.11/bin:$PATH"

echo "=== Job Hunter AI Setup (macOS / Linux) ==="

# Respect caller-provided PYTHON_BIN or prefer Python 3.12 / 3.11 / 3.10 (macOS system python3 is often 3.9)
if [ -z "${PYTHON_BIN:-}" ]; then
  for cand in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v "$cand")"
      break
    fi
  done
fi

if [ -z "${PYTHON_BIN:-}" ]; then
  echo "Python 3.10+ is required. Install it via Homebrew (brew install python@3.12) or https://www.python.org/downloads/."
  exit 1
fi

echo "Using Python: $PYTHON_BIN ($("$PYTHON_BIN" --version))"

if [ ! -d ".venv" ] || [ ! -f ".venv/bin/python" ]; then
  echo "Creating virtual environment (.venv)..."
  rm -rf .venv
  "$PYTHON_BIN" -m venv .venv
fi

echo "Installing Python dependencies..."
.venv/bin/python -m pip install --upgrade pip --quiet
.venv/bin/pip install -r requirements.txt

# Ensure Python 3.9 compatibility backport if running on macOS system Python 3.9
.venv/bin/python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null || \
  .venv/bin/pip install "eval_type_backport>=0.2.0"

echo "Installing Playwright Chromium..."
.venv/bin/playwright install chromium

echo ""
echo "Setup complete! Run ./run.sh to launch Job Hunter AI."
