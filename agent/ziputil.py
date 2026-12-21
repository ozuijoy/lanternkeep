"""Streamed ZIP archives of knowledge-base folders: built while it is sent, with bounded memory
(one chunk of one file at a time), UTF-8 names (the ZIP UTF-8 flag) and empty folders kept."""
from __future__ import annotations

import datetime as dt
import io
import logging
import os
import zipfile
from collections.abc import Callable, Iterable, Iterator
from typing import Any

log = logging.getLogger("agent.zip")

CHUNK = 256 * 1024
# Already-compressed formats: deflate them fast (level 1) instead of working hard for nothing.
_PACKED = {".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic",
           ".mp3", ".mp4", ".m4a", ".mov", ".avi", ".mkv", ".webm", ".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".epub"}


class _Sink(io.RawIOBase):
    """A write-only, non-seekable stream that collects bytes until they are taken."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.pos = 0

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def write(self, b: Any) -> int:
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self) -> int:
        return self.pos

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def _date(v: Any) -> tuple[int, int, int, int, int, int]:
    if isinstance(v, dt.datetime):
        d = v.astimezone(dt.timezone.utc) if v.tzinfo else v
    else:
        d = dt.datetime.now(dt.timezone.utc)
    if d.year < 1980:
        d = d.replace(year=1980)
    return (d.year, d.month, d.day, d.hour, d.minute, d.second)


def stream_zip(folders: Iterable[str], files: Iterable[dict[str, Any]], open_body: Callable[[str], Any]) -> Iterator[bytes]:
    """Yield a ZIP archive. `folders` are archive directory names (without the trailing '/'),
    `files` dicts with "arcname", "s3_key", "updated_at"; `open_body(key)` returns an object
    with iter_chunks(n) and close() (a boto3 StreamingBody). Synchronous: run it in a thread."""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for d in folders:
            zf.mkdir(d.rstrip("/") + "/")
            if sink.buf:
                yield sink.take()
        for f in files:
            zi = zipfile.ZipInfo(f["arcname"], date_time=_date(f.get("updated_at")))
            zi.compress_type = zipfile.ZIP_DEFLATED
            level = 1 if os.path.splitext(f["arcname"])[1].lower() in _PACKED else 6
            for attr in ("compress_level", "_compresslevel"):  # 3.13+ / 3.12
                try:
                    setattr(zi, attr, level)
                    break
                except AttributeError:
                    continue
            zi.external_attr = 0o644 << 16
            body = open_body(f["s3_key"])
            try:
                with zf.open(zi, "w", force_zip64=int(f.get("size") or 0) > 0x7FFF0000) as w:
                    for chunk in body.iter_chunks(CHUNK):
                        w.write(chunk)
                        if len(sink.buf) >= CHUNK:
                            yield sink.take()
            finally:
                body.close()
            if sink.buf:
                yield sink.take()
    if sink.buf:
        yield sink.take()
