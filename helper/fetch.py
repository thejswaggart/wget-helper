#!/usr/bin/env python3
"""
Runs in the terminal window: check for existing files, ask, run wget.

Usage: fetch.py JOB.json   (written by wget_helper.py, deleted once read)

Nothing is resumed, and no second copy (name.1) is made, without asking.
"""

import json
import os
import re
import signal
import subprocess
import sys
from http.client import HTTPException
from pathlib import Path

from resume import Existing, survey, user_of


def say(text: str = ""):
    # Text from servers must not be able to send terminal escape codes.
    print(re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "?", text), flush=True)


def human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            break
        value /= 1024
    else:
        unit = "TB"
    return f"{size} B" if unit == "B" else f"{value:.1f} {unit}"


def ask(choices: dict[str, str], default: str = "q") -> str:
    """Show the choices and return the chosen key; Enter picks the default."""
    say()
    for key, label in choices.items():
        say(f"  [{key}] {label}" + ("  (default)" if key == default else ""))
    while True:
        answer = input(f"Your choice [{default}]: ").strip().lower() or default
        if answer in choices:
            return answer
        say("Please type one of: " + ", ".join(choices))


def run_wget(job: dict, resume: Path | None = None, second_copy: bool = False) -> int:
    """Run wget.

    -c is only used on a file the user chose to resume, named via -O.
    Otherwise -O is avoided because it overrides --content-disposition, and
    -nc makes wget refuse to create name.1 unless the user agreed to it.
    """
    args = ["wget", "-d", "--no-use-server-timestamps", "--read-timeout=60", "--progress=bar:force"]
    if resume:
        args += ["-c", "-O", str(resume)]
    else:
        args += ["--content-disposition", f"--directory-prefix={job['download_dir']}"]
        if not second_copy:
            args += ["-nc"]
    for k, v in job["headers"].items():
        args += ["--header", f"{k}: {v}"]
    if job["method"] == "POST" and job["post_data"] is not None:
        args += ["--post-data", job["post_data"]]
    args += [job["url"]]
    say()
    # Left alone, wget survives its window closing: it catches SIGHUP, moves
    # to the background and logs to ./wget-log. If SIGHUP is already ignored
    # it does neither, and we stop it ourselves.
    wget = subprocess.Popen(
        args, preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
    try:
        return wget.wait()
    finally:
        if wget.poll() is None:
            wget.terminate()
            try:
                wget.wait(timeout=5)
            except subprocess.TimeoutExpired:
                wget.kill()
                wget.wait()


def window_closed(signum, _frame):
    """Exit via SystemExit so that run_wget stops its wget on the way out."""
    # Closing a terminal can signal us more than once; don't interrupt cleanup.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sys.exit(128 + signum)


def download_new(job: dict) -> int:
    """Download under the server's name; ask if wget finds it is taken."""
    directory = job["download_dir"]
    before = set(os.listdir(directory))
    rc = run_wget(job)
    # With -nc, wget reports success but saves nothing if the name is taken.
    if rc == 0 and not set(os.listdir(directory)) - before:
        say("\nNothing was saved: a file with this name already exists.")
        if ask({"n": "Download again as a separate new copy", "q": "Cancel"}) == "n":
            return run_wget(job, second_copy=True)
        say("Cancelled.")
    return rc


def describe(f: Existing, total: int | None) -> str:
    size = human(f.size) + (f" of {human(total)}" if total is not None else "")
    return f"  {f.path.name}  ({size})\n      {f.problem or 'can be resumed: the end matches the server'}"


def unchanged(f: Existing) -> bool:
    try:
        return f.path.stat().st_size == f.size and not user_of(f.path)
    except OSError:
        return False


def fetch(job: dict) -> int:
    if job["method"] != "GET":
        # Repeating a POST can have side effects, so it is never probed.
        say("This is a POST download, so existing files can't be checked first.")
        return download_new(job)

    while True:
        say("Checking the server and your existing files...")
        try:
            found = survey(job["url"], job["headers"], Path(job["download_dir"]))
        except (OSError, HTTPException, ValueError) as e:
            say(f"\nThe check failed: {e}")
            choice = ask({"n": "Try the download anyway (asks before making a second copy)",
                          "t": "Check again", "q": "Cancel"})
            if choice == "n":
                return download_new(job)
        else:
            if not found.files:
                return download_new(job)
            say("\nYou already have:")
            # Enter resumes the file with the original name. It never acts on
            # a secondary one (name.1): those have to be chosen explicitly.
            choices, resumable, default = {}, {}, "q"
            for f in found.files:
                say(describe(f, found.total))
                if f.problem is None:
                    key = str(len(resumable) + 1)
                    resumable[key] = f
                    choices[key] = f"Resume {f.path.name}"
                    if default == "q" and f.path.name in found.names:
                        default = key
            choices |= {"n": "Download a separate new copy", "t": "Check again", "q": "Cancel"}
            choice = ask(choices, default)
            if choice == "n":
                return run_wget(job, second_copy=True)
            if choice in resumable:
                # The prompt may have been open for a while: look again.
                picked = resumable[choice]
                if unchanged(picked):
                    return run_wget(job, resume=picked.path)
                say(f"\n{picked.path.name} has changed or is now in use.")
        if choice == "q":
            say("Cancelled.")
            return 1


def main() -> int:
    signal.signal(signal.SIGHUP, window_closed)
    signal.signal(signal.SIGTERM, window_closed)
    job_file = Path(sys.argv[1])
    job = json.loads(job_file.read_text())
    job_file.unlink()
    try:
        return fetch(job)
    except (KeyboardInterrupt, EOFError):
        say("\nCancelled.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
