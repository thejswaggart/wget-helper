"""
Find out which existing files a URL could safely resume.

The filename is often only known from the Content-Disposition response
header, which is too late to add a Range to that same request.  So we ask
twice: a one-byte ranged GET reveals the name, the total size and whether
the server supports ranges.  If a partial with that name exists, we check
its recorded size (see meta.py) and compare samples of its contents before
trusting it: the same name does not have to mean the same file.

This module only looks; fetch.py shows the result and asks what to do.
"""

import os
import re
import stat
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, unquote_to_bytes, urlsplit

import meta

SAMPLE = 64 * 1024      # bytes compared at each spot
SPOTS = 5               # spots compared: the start, the end and in between
TIMEOUT = 20            # seconds without an answer before a probe gives up
MAX_NUMBERED = 20       # how many of name.1, name.2, ... to consider


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never carry credentials to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new and urlsplit(new.full_url).netloc != urlsplit(req.full_url).netloc:
            new.remove_header("Cookie")
            new.remove_header("Authorization")
        return new


class _Prober:
    def __init__(self, url: str, headers: dict):
        self.url = url
        self.headers = headers
        self.opener = urllib.request.build_opener(_Redirects)

    def get(self, byte_range: str | None = None):
        req = urllib.request.Request(self.url, headers=self.headers)
        if byte_range:
            req.add_header("Range", f"bytes={byte_range}")
        return self.opener.open(req, timeout=TIMEOUT)


def _content_range(resp) -> tuple[int, int] | None:
    """(first byte, total size) of a 206 response, else None."""
    if resp.status != 206:
        return None
    m = re.fullmatch(r"\s*bytes\s+(\d+)-\d+/(\d+)\s*",
                     resp.headers.get("Content-Range", ""), re.I)
    return (int(m[1]), int(m[2])) if m else None


def _safe_name(name: str) -> str | None:
    """Reduce a server-supplied name to a bare filename."""
    name = re.split(r"[/\\]", name)[-1].strip()
    if name in ("", ".", "..") or re.search(r"[\x00-\x1f\x7f-\x9f]", name):
        return None
    # Like wget, never create a hidden file because a server said so.
    return "_" + name[1:] if name.startswith(".") else name


def disposition_names(header: str | None) -> list[str]:
    """Filenames in a Content-Disposition header, filename* first."""
    if not header:
        return []
    names = []
    m = re.search(r";\s*filename\*\s*=\s*\"?([\w-]+)'[^']*'([^;\"\s]+)", header, re.I)
    if m:
        try:
            names.append(unquote_to_bytes(m[2]).decode(m[1]))
        except (LookupError, UnicodeDecodeError):
            pass
    m = re.search(r';\s*filename\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;\s]+))', header, re.I)
    if m:
        raw = re.sub(r"\\(.)", r"\1", m[1]) if m[1] is not None else m[2]
        try:
            # http.client decodes headers as latin-1; servers often send UTF-8.
            raw = raw.encode("latin-1").decode("utf-8")
        except UnicodeError:
            pass
        names.append(raw)
    return [n for n in map(_safe_name, names) if n]


def _url_names(url: str) -> list[str]:
    """The name wget derives from a URL when the server supplies none."""
    parts = urlsplit(url)
    base = unquote(parts.path.rsplit("/", 1)[-1]) or "index.html"
    if parts.query:
        base += "?" + unquote(parts.query).replace("/", "%2F")
    name = _safe_name(base)
    return [name] if name else []


def _partials(directory: Path, names: list[str]):
    """Existing non-empty regular files called name, name.1, name.2, ..."""
    for name in dict.fromkeys(names):
        for i in range(MAX_NUMBERED + 1):
            path = directory / (f"{name}.{i}" if i else name)
            try:
                st = path.lstat()
            except (OSError, ValueError):
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size:
                yield path, st.st_size


def user_of(path: Path) -> str | None:
    """Which of our processes has the file open, e.g. "wget (PID 123)"."""
    target = os.stat(path)
    user = None
    for fd in Path("/proc").glob("[0-9]*/fd/*"):
        try:
            if os.path.samestat(os.stat(fd), target):
                proc = fd.parent.parent
                name = (proc / "comm").read_text().strip()
                user = f"{name} (PID {proc.name})"
                if name == "wget":      # more telling than its fetch.py
                    break
        except OSError:
            continue
    return user


def _sample_ranges(size: int) -> list[tuple[int, int]]:
    """(start, length) of each spot to compare, the end of the file first."""
    if size <= SPOTS * SAMPLE:
        return [(0, size)]
    step = (size - SAMPLE) / (SPOTS - 1)
    return [(round(i * step), SAMPLE) for i in reversed(range(SPOTS))]


def _contents_match(prober: _Prober, path: Path, size: int, total: int) -> bool:
    with open(path, "rb") as f:
        for start, length in _sample_ranges(size):
            f.seek(start)
            ours = f.read(length)
            with prober.get(f"{start}-{start + length - 1}") as resp:
                if _content_range(resp) != (start, total):
                    return False
                if resp.read(length + 1) != ours:
                    return False
    return True


def human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            break
        value /= 1024
    else:
        unit = "TB"
    return f"{size} B" if unit == "B" else f"{value:.1f} {unit}"


@dataclass
class Existing:
    """A file already in the download directory under the server's name."""
    path: Path
    size: int
    total: int | None           # size when complete, if known
    problem: str | None = None  # why it cannot be resumed; None if it can
    warning: str | None = None  # resumable, but the user should think twice
    complete: bool = False


@dataclass
class Survey:
    names: list[str] = field(default_factory=list)
    total: int | None = None    # size of the file on the server
    ranges: bool = False        # whether the server can resume
    server: str = ""
    etag: str | None = None
    files: list[Existing] = field(default_factory=list)


def _examine(prober: _Prober, path: Path, size: int, found: Survey) -> Existing:
    note = meta.load(path)
    if note and size > note.total:
        note = None             # left over from some other, deleted file
    result = Existing(path, size, note.total if note else found.total)

    if note and found.total is not None and note.total != found.total:
        ours, theirs = human(note.total), human(found.total)
        if ours == theirs:
            ours, theirs = f"{note.total:,} bytes", f"{found.total:,} bytes"
        result.problem = f"different file: yours was {ours}, the server has {theirs}"
    elif not found.ranges:
        result.problem = "the server does not support resuming"
    elif size > found.total:
        result.problem = "larger than the file on the server"
    else:
        try:
            matches = _contents_match(prober, path, size, found.total)
        except OSError as e:    # includes URLError and timeouts
            result.problem = f"could not be compared ({e})"
            return result
        if not matches:
            result.problem = "different content from the file on the server"
        elif size == found.total:
            result.complete = True
            result.problem = "already complete (same size, and samples match)"
        elif user := user_of(path):
            result.problem = f"in use by {user}"
        elif note and found.etag and note.etags.get(found.server, found.etag) != found.etag:
            # Not proof: mirrors behind one address can disagree on ETags.
            result.warning = "samples match, but this server says its file has changed"
    return result


def survey(url: str, headers: dict, directory: Path) -> Survey:
    """Ask the server about `url` and check it against existing files.

    Raises OSError or http.client.HTTPException if the server won't answer.
    """
    prober = _Prober(url, headers)
    found = Survey()
    with prober.get("0-0") as resp:
        found.names = disposition_names(resp.headers.get("Content-Disposition"))
        found.server = urlsplit(resp.url).netloc.rpartition("@")[2]
        found.etag = resp.headers.get("ETag")
        if content_range := _content_range(resp):
            found.ranges = True
            found.total = content_range[1]
        elif resp.status == 200 and not resp.headers.get("Content-Encoding"):
            length = resp.headers.get("Content-Length", "")
            found.total = int(length) if length.isdecimal() else None

    if found.ranges and not found.names:
        # Some servers only name the file on a full response.  Read the
        # headers of a plain GET and hang up before the body.
        with prober.get() as resp:
            found.names = disposition_names(resp.headers.get("Content-Disposition"))
    found.names = found.names or _url_names(url)

    found.files = [_examine(prober, path, size, found)
                   for path, size in _partials(directory, found.names)]
    return found
