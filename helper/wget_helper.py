#!/usr/bin/env python3
"""
wget-helper: Routes browser downloads to wget in a new terminal window.

Listens on 127.0.0.1:27341 for JSON payloads from the Chrome extension.
Each payload describes a download (URL, headers, cookies, method, body).
The helper opens a new terminal window and runs fetch.py there, which
asks about existing files and then runs wget with the full request context.
"""

import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

PORT = 27341
BIND = "127.0.0.1"
LOG_DIR = Path.home() / ".wget-helper"
LOG_FILE = LOG_DIR / "log.jsonl"
CONFIG_FILE = LOG_DIR / "config.json"

# Runs inside the terminal window
FETCH = Path(__file__).resolve().parent / "fetch.py"

# Where downloads land. Overridable via config.json "download_dir".
DEFAULT_DOWNLOAD_DIR = Path.home() / "Downloads"

# Terminal detection priority (first match wins)
TERMINAL_PRIORITY = [
    "gnome-terminal",
    "konsole",
    "xfce4-terminal",
    "xterm",
]

# How to invoke each terminal to run a command
TERMINAL_SYNTAX = {
    "gnome-terminal":   ["--", "bash", "-c"],
    "konsole":          ["-e"],
    "xfce4-terminal":   ["-e"],
    "xterm":            ["-e"],
}


def _log_setup():
    LOG_DIR.mkdir(exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = "%(asctime)s %(message)s"
    for handler in (logging.FileHandler(str(LOG_FILE)),
                     logging.StreamHandler(sys.stderr)):
        handler.setFormatter(logging.Formatter(fmt))
        root.addHandler(handler)


def _load_config() -> dict:
    """Load user config if present."""
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text())
        except json.JSONDecodeError:
            logging.warning("Could not parse %s", CONFIG_FILE)
    return {}


def _detect_terminal() -> tuple[str, list[str]]:
    """
    Discover the default terminal emulator.

    Returns (binary_name, extra_args_before_command).
    e.g. ("xterm", ["-e"]) means: xterm -e <command>
    """
    config = _load_config()
    if "terminal" in config:
        name = config["terminal"]
        logging.info("Using configured terminal: %s", name)
        return name, TERMINAL_SYNTAX.get(name, ["-e"])

    # 1. Check /etc/alternatives/x-terminal-emulator.
    #    The target is often a wrapper script (e.g. xfce4-terminal.wrapper);
    #    strip the suffix to get the real terminal name, and only trust it
    #    if that name is one we know how to invoke.
    alt = Path("/etc/alternatives/x-terminal-emulator")
    if alt.exists():
        try:
            target = os.readlink(str(alt))
            name = os.path.basename(target)
            if name.endswith(".wrapper"):
                name = name[: -len(".wrapper")]
            if name in TERMINAL_SYNTAX and shutil.which(name):
                logging.info("Detected terminal via alternatives: %s", name)
                return name, TERMINAL_SYNTAX[name]
        except OSError:
            pass

    # 2. Fall back to priority list
    for name in TERMINAL_PRIORITY:
        if shutil.which(name):
            logging.info("Detected terminal: %s", name)
            return name, TERMINAL_SYNTAX.get(name, ["-e"])

    # 3. Last resort: xterm
    logging.warning("No terminal found, defaulting to xterm")
    return "xterm", ["-e"]


def _request_headers(headers: dict, cookies: dict) -> dict:
    """The headers to replay, shared by the resume probe and wget."""
    # Range headers are ours to set; a replayed one would corrupt the file.
    skip = ("cookie", "content-length", "host", "range", "if-range")
    result = {k: v for k, v in headers.items() if k.lower() not in skip}
    if cookies:
        result["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    return result


def _write_job(job: dict) -> str:
    """Save a job for fetch.py, which deletes it. Holds cookies: mode 0600."""
    fd, path = tempfile.mkstemp(prefix="job-", suffix=".json", dir=LOG_DIR)
    with os.fdopen(fd, "w") as f:
        json.dump(job, f)
    return path


class DownloadHandler(BaseHTTPRequestHandler):
    """Handle a single download request from the extension."""

    def log_message(self, fmt, *args):
        # Silence default stderr logging; we log to file ourselves.
        logging.info(fmt, *args)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            self._reply(400, {"error": "invalid JSON"})
            return

        url = payload.get("url")
        if not url:
            self._reply(400, {"error": "missing url"})
            return

        method = payload.get("method", "GET")
        headers = payload.get("headers", {})
        cookies = payload.get("cookies", {})
        post_data = payload.get("post_data")
        download_id = payload.get("download_id", str(uuid.uuid4()))
        config = _load_config()

        # Where the file lands. Config can override the default.
        download_dir = Path(config.get("download_dir", str(DEFAULT_DOWNLOAD_DIR)))
        try:
            download_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logging.error("Could not create download dir %s: %s", download_dir, e)
            self._reply(500, {"error": f"could not create {download_dir}"})
            return

        job_file = _write_job({
            "url": url,
            "method": (method or "GET").upper(),
            "headers": _request_headers(headers, cookies),
            "post_data": post_data,
            "download_dir": str(download_dir),
        })
        terminal, term_args = _detect_terminal()

        # Build the full command line for the terminal
        cmd_line = " ".join(shlex.quote(a) for a in (sys.executable, str(FETCH), job_file))

        # Keep the window open after wget finishes: drop into a fresh
        # interactive shell.  Without this the terminal closes the instant
        # wget exits, so you never see the result.
        full_cmd = cmd_line + "; exec bash"

        # Spawn in a new terminal window
        try:
            subprocess.Popen(
                [terminal] + term_args + [full_cmd],
                start_new_session=True,
            )
        except Exception as e:
            os.unlink(job_file)
            logging.error("Failed to spawn terminal: %s", e)
            self._reply(500, {"error": "failed to spawn terminal"})
            return

        logging.info("Routed download %s to a terminal: %s", download_id, url)
        self._reply(200, {"status": "ok", "download_id": download_id})

    def _reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)


def main():
    _log_setup()
    server = HTTPServer((BIND, PORT), DownloadHandler)
    logging.info("wget-helper listening on http://%s:%d", BIND, PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Shutting down")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
