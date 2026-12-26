"""
Find out which existing files a URL could safely resume.

The filename is often only known from the Content-Disposition response
header, which is too late to add a Range to that same request.  So we ask
twice: a one-byte ranged GET reveals the name, the total size and whether
the server supports ranges.  If a partial with that name exists, we fetch
the last bytes we already have and compare them before trusting it: the
same name on another server does not have to mean the same file.

This module only looks; fetch.py shows the result and asks what to do.
"""

import os
import re
import stat
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, unquote_to_bytes, urlsplit

OVERLAP = 64 * 1024     # bytes re-fetched and compared before resuming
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
    return name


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
    for fd in Path("/proc").glob("[0-9]*/fd/*"):
        try:
            if os.path.samestat(os.stat(fd), target):
                proc = fd.parent.parent
                return f"{(proc / 'comm').read_text().strip()} (PID {proc.name})"
        except OSError:
            continue
    return None


def _overlap_matches(prober: _Prober, path: Path, size: int, total: int) -> bool:
    start = max(0, size - OVERLAP)
    with open(path, "rb") as f:
        f.seek(start)
        ours = f.read(size - start)
    with prober.get(f"{start}-{size - 1}") as resp:
        if _content_range(resp) != (start, total):
            return False
        return resp.read(len(ours) + 1) == ours


@dataclass
class Existing:
    """A file already in the download directory under the server's name."""
    path: Path
    size: int
    problem: str | None     # why it cannot be resumed; None if it can


@dataclass
class Survey:
    names: list[str] = field(default_factory=list)
    total: int | None = None
    files: list[Existing] = field(default_factory=list)


def _problem(prober: _Prober, path: Path, size: int, total: int | None) -> str | None:
    if total is None:
        return "the server does not support resuming"
    if size > total:
        return "larger than the file on the server"
    try:
        if not _overlap_matches(prober, path, size, total):
            return "different content from the file on the server"
    except OSError as e:    # includes URLError and timeouts
        return f"could not be compared ({e})"
    if size == total:
        return "already complete (same size, and the end matches)"
    user = user_of(path)
    return f"in use by {user}" if user else None


def survey(url: str, headers: dict, directory: Path) -> Survey:
    """Ask the server about `url` and check it against existing files.

    Raises OSError or http.client.HTTPException if the server won't answer.
    """
    prober = _Prober(url, headers)
    with prober.get("0-0") as resp:
        content_range = _content_range(resp)
        names = disposition_names(resp.headers.get("Content-Disposition"))
    total = content_range[1] if content_range else None

    if content_range and not names:
        # Some servers only name the file on a full response.  Read the
        # headers of a plain GET and hang up before the body.
        with prober.get() as resp:
            names = disposition_names(resp.headers.get("Content-Disposition"))
    names = names or _url_names(url)

    return Survey(names, total, [
        Existing(path, size, _problem(prober, path, size, total))
        for path, size in _partials(directory, names)])
