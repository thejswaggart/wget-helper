#!/usr/bin/env bash
# Start the wget-helper Python helper (listens on 127.0.0.1:27341).
#
# Design goals:
#   * Never fail silently.  Every step is traced to the journal AND to a
#     file we can always read, so "status=203/EXEC" never happens again
#     without an explanation.
#   * Fail fast with a clear message if a required dependency is missing.
#   * Use `exec` so the service PID is the Python process (clean stop/kill).

# Trace every command to stderr (systemd captures this in the journal).
set -x
set -euo pipefail

# Resolve our own directory robustly, independent of CWD.
SELF_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SELF_DIR"

# Persistent log so we always have a trail, even if the journal is empty.
LOG_DIR="$HOME/.wget-helper"
mkdir -p "$LOG_DIR"
exec > >(tee -a "$LOG_DIR/run.log") 2>&1

echo "=== run.sh starting (cwd $SELF_DIR) ==="

# --- Dependency checks: fail with a clear message before we start --------
fail() { echo "ERROR: $*" >&2; exit 203; }

command -v python3 >/dev/null 2>&1 || fail "python3 not found in PATH"
command -v wget     >/dev/null 2>&1 || fail "wget not found in PATH"

# Confirm the stdlib the helper relies on actually imports.
python3 -c 'import http.server, json, pathlib, shutil' \
    || fail "python3 present but a required stdlib import failed"

echo "deps OK: python3=$(command -v python3) wget=$(command -v wget)"

# --- Hand off to Python (the service PID becomes the Python process) -----
# Use the absolute path, not a bare filename, so this does not depend on
# the current working directory.
exec python3 "$SELF_DIR/wget_helper.py"
