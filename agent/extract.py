"""Text extraction (PDF, DOCX, text/code) and chunking."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".log", ".xml", ".html", ".htm", ".css", ".js", ".mjs", ".ts", ".tsx",
    ".jsx", ".py", ".rb", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cs", ".php",
    ".sh", ".bash", ".zsh", ".sql", ".swift", ".lua", ".r", ".m", ".scala", ".vue", ".svelte", ".tex",
    ".env.example", ".dockerfile", ".gitignore",
}
MAX_TEXT_CHARS = 5_000_000


@dataclass
class Extracted:
    status: str  # ready | no_text_layer | unsupported | error
    text: str = ""
    error: str = ""


def _is_probably_text(path: str) -> bool:
    with open(path, "rb") as f:
        head = f.read(4096)
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        return e.start > len(head) - 4  # cut in the middle of a multibyte char


def extract_text(path: str, filename: str, content_type: str = "") -> Extracted:
    ext = os.path.splitext(filename.lower())[1]
    try:
        if ext == ".pdf" or content_type == "application/pdf":
            from pypdf import PdfReader

            reader = PdfReader(path)
            parts: list[str] = []
            total = 0
            for page in reader.pages:
                t = page.extract_text() or ""
                parts.append(t)
                total += len(t)
                if total > MAX_TEXT_CHARS:
                    break
            text = "\n\n".join(parts).strip()
            if not re.search(r"\w", text):
                return Extracted("no_text_layer")
            return Extracted("ready", text[:MAX_TEXT_CHARS])
        if ext == ".docx":
            import docx

            d = docx.Document(path)
            parts = [p.text for p in d.paragraphs]
            for table in d.tables:
                for row in table.rows:
                    parts.append(" | ".join(c.text for c in row.cells))
            text = "\n".join(parts).strip()
            return Extracted("ready" if text else "no_text_layer", text[:MAX_TEXT_CHARS])
        if ext in TEXT_EXTS or content_type.startswith("text/") or _is_probably_text(path):
            with open(path, "rb") as f:
                raw = f.read(MAX_TEXT_CHARS * 2)
            text = raw.decode("utf-8", errors="replace").replace("\x00", "")
            return Extracted("ready" if text.strip() else "no_text_layer", text[:MAX_TEXT_CHARS])
        return Extracted("unsupported")
    except Exception as exc:
        return Extracted("error", error=type(exc).__name__)


def chunk_text(text: str, size: int = 1000, overlap: int = 150) -> list[str]:
    """Split text into ~size-char chunks, preferring paragraph / sentence boundaries."""
    text = re.sub(r"[ \t]+\n", "\n", text).strip()
    if not text:
        return []
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + size)
        if end < n:
            window = text[start:end]
            cut = -1
            for sep in ("\n\n", "\n", "\u3002", ". ", "\uff01", "\uff1f", "! ", "? ", "\uff1b", "; ", "\uff0c", ", ", " "):
                pos = window.rfind(sep)
                if pos > size // 2:
                    cut = pos + len(sep)
                    break
            if cut > 0:
                end = start + cut
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks
