"""
Hidden notes kept beside an unfinished download: .NAME.wget-helper

They record what the file was when it started, so that a different file with
the same name can be recognised later. They never hold cookies or URLs (links
can contain access tokens), and are removed once the download completes.
Everything here is best effort: without a note, contents are still compared.
"""

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class Meta:
    total: int
    started: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    etags: dict[str, str] = field(default_factory=dict)     # server -> ETag


def meta_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.wget-helper")


def load(path: Path) -> Meta | None:
    try:
        meta = Meta(**json.loads(meta_path(path).read_text()))
    except (OSError, ValueError, TypeError):
        return None
    if type(meta.total) is not int or not isinstance(meta.etags, dict):
        return None
    return meta


def save(path: Path, meta: Meta) -> None:
    try:
        fd = os.open(meta_path(path),
                     os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(meta), f)
    except OSError as e:
        print(f"Note: could not save {meta_path(path).name} ({e.strerror})")


def remove(path: Path) -> None:
    try:
        meta_path(path).unlink()
    except OSError:
        pass
