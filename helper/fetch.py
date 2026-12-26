#!/usr/bin/env python3
"""
Runs in the terminal window: check for existing files, ask, run wget.

Usage: fetch.py JOB.json   (written by wget_helper.py, deleted once read)

Nothing is resumed, and no second copy (name.1) is made, without asking.
"""

import itertools
import json
import os
import re
import signal
import subprocess
import sys
from http.client import HTTPException
from pathlib import Path

import meta
from resume import Existing, Survey, human, survey, user_of


def say(text: str = ""):
    # Text from servers must not be able to send terminal escape codes.
    print(re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "?", text), flush=True)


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


def run_wget(job: dict, output: Path | None = None, second_copy: bool = False) -> int:
    """Run wget.

    `output` is a file we reserved or the user chose to resume; -c continues
    it from its current size. Without one, wget picks the server's name, and
    -nc makes it refuse to create name.1 unless the user agreed to it.
    """
    args = ["wget", "-d", "--no-use-server-timestamps", "--read-timeout=60", "--progress=bar:force"]
    if output:
        args += ["-c", "-O", str(output)]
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


def reserve(directory: Path, name: str, second_copy: bool) -> Path:
    """Create an empty file called name, or name.1, ... for a second copy.

    Creating it first means two downloads can never claim the same name.
    Raises FileExistsError if the name is taken and second_copy is False.
    """
    for i in itertools.count():
        path = directory / (f"{name}.{i}" if i else name)
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
            return path
        except FileExistsError:
            if not second_copy:
                raise


def transfer(job: dict, path: Path, found: Survey) -> int:
    """Download into `path`, keeping its meta file until it is complete."""
    if found.total is not None:
        # Keep what an earlier attempt recorded, unless it was another file.
        note = meta.load(path) if path.stat().st_size else None
        if not note or note.total != found.total:
            note = meta.Meta(found.total)
        if found.etag:
            note.etags[found.server] = found.etag
        meta.save(path, note)

    rc = None
    try:
        with open(path, "rb"):      # so other windows see it is in use
            rc = run_wget(job, output=path)
        return rc
    finally:
        size = path.stat().st_size if path.exists() else 0
        if size == 0 and found.total != 0:
            path.unlink(missing_ok=True)
            meta.remove(path)
        elif rc == 0 and found.total is not None:
            if size == found.total:
                meta.remove(path)
            else:
                say(f"\nWarning: expected {found.total:,} bytes but the file has {size:,}.")


def download_as(job: dict, found: Survey, second_copy: bool = False) -> int:
    """Start a new download under the name the server gave."""
    if not found.names:
        return run_wget(job, second_copy=True) if second_copy else download_new(job)
    try:
        path = reserve(Path(job["download_dir"]), found.names[0], second_copy)
    except FileExistsError:
        say(f"\n{found.names[0]} already exists.")
        if ask({"n": "Download a separate new copy", "q": "Cancel"}) == "n":
            return download_as(job, found, second_copy=True)
        say("Cancelled.")
        return 1
    except OSError:     # e.g. the name is too long: wget knows how to shorten it
        return run_wget(job, second_copy=True) if second_copy else download_new(job)
    say(f"Saving as {path.name}")
    return transfer(job, path, found)


def download_new(job: dict) -> int:
    """Let wget pick the server's name; ask if wget finds it is taken."""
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


def describe(f: Existing) -> str:
    size = human(f.size) + (f" of {human(f.total)}" if f.total is not None else "")
    state = f.problem or f.warning or "can be resumed: samples match the server"
    return f"  {f.path.name}  ({size})\n      {state}"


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
                return download_as(job, found)
            say("\nYou already have:")
            # Enter resumes the file with the original name. It never acts on
            # a secondary one (name.1): those have to be chosen explicitly.
            choices, resumable, default = {}, {}, "q"
            for f in found.files:
                say(describe(f))
                if f.complete:
                    meta.remove(f.path)
                if f.problem is None:
                    key = str(len(resumable) + 1)
                    resumable[key] = f
                    choices[key] = f"Resume {f.path.name}"
                    if default == "q" and not f.warning and f.path.name in found.names:
                        default = key
            choices |= {"n": "Download a separate new copy", "t": "Check again", "q": "Cancel"}
            choice = ask(choices, default)
            if choice == "n":
                return download_as(job, found, second_copy=True)
            if choice in resumable:
                # The prompt may have been open for a while: look again.
                picked = resumable[choice]
                if unchanged(picked):
                    return transfer(job, picked.path, found)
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
