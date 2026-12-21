"""run_python: run model-written Python in a child process.

Limits: wall-clock timeout (the whole process group is killed), address-space / CPU / file-size /
open-file rlimits where the platform has `resource`, a fresh temporary working directory that is
deleted afterwards, an environment built from scratch (no secrets from the server's environment),
and stdout/stderr capped while they are read. One run at a time per server process, which keeps peak
memory predictable on small (512 MB) plans.

This is resource isolation, not a security sandbox: the code runs as the server's OS user and can
use the network. That is why the tool defaults to "Ask".
"""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

OUTPUT_CAP = 32_000
_SEM = asyncio.Semaphore(1)
# Only these variables reach the child; everything else (DATABASE_URL, APP_PASSWORD, ENCRYPTION_KEY,
# S3 keys, provider keys, ...) is dropped.
_PASS_ENV = ("PATH", "LANG", "LC_ALL", "TZ", "SYSTEMROOT")


def child_env(workdir: str) -> dict[str, str]:
    env = {k: os.environ[k] for k in _PASS_ENV if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.update({
        "HOME": workdir, "TMPDIR": workdir, "TEMP": workdir, "TMP": workdir,
        "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
        "MPLBACKEND": "Agg", "LANG": env.get("LANG", "C.UTF-8"),
    })
    return env


def _limits(mem_mb: int, cpu_s: int, fsize: int):  # pragma: no cover - runs in the child
    def apply() -> None:
        try:
            import resource
        except ImportError:
            return
        for lim, val in (
            (getattr(resource, "RLIMIT_AS", None), mem_mb * 1024 * 1024),
            (getattr(resource, "RLIMIT_CPU", None), cpu_s),
            (getattr(resource, "RLIMIT_FSIZE", None), fsize),
            (getattr(resource, "RLIMIT_NOFILE", None), 256),
            (getattr(resource, "RLIMIT_CORE", None), 0),
        ):
            if lim is None:
                continue
            try:
                soft, hard = resource.getrlimit(lim)
                v = val if hard == resource.RLIM_INFINITY else min(val, hard)
                resource.setrlimit(lim, (v, hard))
            except (ValueError, OSError):
                pass
    return apply


async def _drain(stream: asyncio.StreamReader | None, cap: int) -> tuple[str, bool]:
    if stream is None:
        return "", False
    buf = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if len(buf) < cap:
            buf.extend(chunk[: cap - len(buf)])
            if len(buf) >= cap:
                truncated = True
        else:
            truncated = True  # keep reading so the child never blocks on a full pipe
    return buf.decode("utf-8", errors="replace"), truncated


def safe_rel(workdir: str, name: str) -> Path | None:
    p = (Path(workdir) / name).resolve()
    try:
        p.relative_to(Path(workdir).resolve())
    except ValueError:
        return None
    return p


async def run(
    code: str, timeout: float, mem_mb: int, max_file_bytes: int,
    prepare=None, collect=None,
) -> dict[str, Any]:
    """Run `code`. `prepare(workdir)` copies input files in; `collect(workdir)` saves outputs.
    Both are async callables (or None) and run inside the working directory's lifetime."""
    async with _SEM:
        workdir = tempfile.mkdtemp(prefix="lanternkeep-py-")
        try:
            prepared = await prepare(workdir) if prepare else []
            script = Path(workdir) / "main.py"
            script.write_text(code, encoding="utf-8")
            kwargs: dict[str, Any] = {}
            if os.name == "posix":
                kwargs["preexec_fn"] = _limits(mem_mb, int(timeout) + 2, max_file_bytes)
                kwargs["start_new_session"] = True
            started = time.monotonic()
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-X", "utf8", str(script),
                cwd=workdir, env=child_env(workdir), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **kwargs,
            )
            readers = asyncio.gather(_drain(proc.stdout, OUTPUT_CAP), _drain(proc.stderr, OUTPUT_CAP))
            timed_out = False
            try:
                await asyncio.wait_for(proc.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                timed_out = True
                _kill(proc)
                await proc.wait()
            except asyncio.CancelledError:
                _kill(proc)
                raise
            (out, out_trunc), (err, err_trunc) = await readers
            result: dict[str, Any] = {
                "exit_code": proc.returncode, "timed_out": timed_out,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "stdout": out, "stderr": err,
            }
            if out_trunc or err_trunc:
                result["output_truncated"] = True
            if prepared:
                result["input_files"] = prepared
            if collect:
                result.update(await collect(workdir))
            result["workdir_files"] = sorted(
                str(p.relative_to(workdir)) for p in Path(workdir).rglob("*") if p.is_file() and p.name != "main.py"
            )[:100]
            return result
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


def _kill(proc: asyncio.subprocess.Process) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass
