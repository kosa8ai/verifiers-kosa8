"""Processes in a kosa8 sandbox, run over buffered execs (see ``_scripts.py``)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import shlex
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from verifiers.v1.errors import SandboxError
from verifiers.v1.runtimes import RuntimeProcess

from . import _scripts

#: The API takes a 64 KiB JSON body per exec; past this the command script is staged in a file.
BODY_LIMIT = 56_000
#: Raw bytes of each stream one answer carries (base64 grows them by a third; a buffered exec
#: keeps 1 MiB of output).
CHUNK_BYTES = 320 * 1024
#: Seconds one request waits in the sandbox for output or the exit (under the 90 s exec limit).
WAIT_S = 40
#: Seconds the API gives one buffered exec.
EXEC_TIMEOUT_S = 90
#: Bytes of stdin written per request.
STDIN_CHUNK_BYTES = 30_000
#: Bytes of each stream `run` keeps, the tail when a command prints more.
OUTPUT_TAIL_BYTES = 10 * 1024 * 1024

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_B64 = re.compile(rb"[^A-Za-z0-9+/=]")


class ExecAnswer(Protocol):
    exit_code: int | None
    stdout: str
    stderr: str


#: One buffered exec: ``(argv) -> answer``.
ExecFn = Callable[[list[str]], Awaitable[ExecAnswer]]
#: Writes a file into the sandbox (used to stage a command script too large for one request).
StageFn = Callable[[str, bytes], Awaitable[None]]


def command_script(argv: list[str], env: Mapping[str, str], workdir: str) -> str:
    """A shell script that changes to ``workdir``, exports ``env`` and execs ``argv``."""
    if not argv:
        raise ValueError("argv must name a program")
    lines = [f"cd -- {shlex.quote(workdir)} || exit 1"]
    for key, value in env.items():
        if not _ENV_NAME.match(key):
            raise ValueError(f"invalid environment variable name: {key!r}")
        lines.append(f"export {key}={shlex.quote(str(value))}")
    lines.append("exec " + shlex.join(argv))
    return "\n".join(lines) + "\n"


def _b64(text: str) -> bytes:
    cleaned = _B64.sub(b"", text.encode("ascii", errors="ignore"))
    return base64.b64decode(cleaned) if cleaned else b""


@dataclass
class Chunk:
    """One READ answer: the exit code (None while running) and new output."""

    exit_code: int | None
    stdout: bytes
    stderr: bytes
    stdout_size: int
    stderr_size: int


def parse_read(answer: ExecAnswer, run_dir: str) -> Chunk:
    text = answer.stdout
    head, _, rest = text.partition("\n")
    fields = head.split()
    if fields[:1] == ["K8GONE"]:
        raise SandboxError(f"the process run in {run_dir} is gone (the sandbox may have been deleted or restarted)")
    if fields[:1] == ["K8FAIL"]:
        raise SandboxError(f"kosa8 could not start the process: {head[7:]}")
    if answer.exit_code != 0 or len(fields) != 4 or fields[0] != "K8":
        detail = (answer.stderr or answer.stdout).strip()[-300:]
        raise SandboxError(f"kosa8 returned an unexpected answer (exit {answer.exit_code}): {detail}")
    out, sep, err = rest.partition("K8SEP")
    if not sep:
        raise SandboxError("kosa8 returned incomplete process output")
    code = None if fields[1] == "-" else int(fields[1])
    return Chunk(code, _b64(out), _b64(err), int(fields[2]), int(fields[3]))


class Runner:
    """Starts and follows processes in one sandbox through ``exec_fn``."""

    def __init__(self, exec_fn: ExecFn, stage_fn: StageFn, run_root: str) -> None:
        self._exec = exec_fn
        self._stage = stage_fn
        self.run_root = run_root.rstrip("/") or "/"

    def new_run_dir(self) -> str:
        return f"{self.run_root}/{uuid.uuid4().hex}"

    async def start(
        self,
        script: str,
        *,
        user: str | None,
        stdin: bool,
        wait_s: float,
        run_dir: str | None = None,
    ) -> tuple[str, Chunk | None]:
        """Start ``script``; with ``wait_s`` also wait for it and return its first READ answer."""
        run_dir = run_dir or self.new_run_dir()
        tenths = str(max(0, int(wait_s * 10)))
        args = [run_dir, user or "", "1" if stdin else "0", tenths, str(CHUNK_BYTES)]
        argv = ["sh", "-c", _scripts.START, "k8", *args, script, _scripts.MON, _scripts.READ]
        if len(json.dumps({"cmd": argv})) > BODY_LIMIT:
            await self._stage(f"{run_dir}/cmd", script.encode())
            argv[4 + len(args)] = ""
        answer = await self._exec(argv)
        if answer.stdout.strip() == "K8STARTED" and answer.exit_code == 0:
            return run_dir, None
        return run_dir, parse_read(answer, run_dir)

    async def read(self, run_dir: str, out_offset: int, err_offset: int, *, wait_s: float, until_exit: bool, cleanup: bool) -> Chunk:
        argv = [
            "sh", "-c", _scripts.READ, "k8read", run_dir, str(out_offset), str(err_offset),
            str(max(0, int(wait_s * 10))), "x" if until_exit else "o", str(CHUNK_BYTES), "1" if cleanup else "0",
        ]  # fmt: skip
        return parse_read(await self._exec(argv), run_dir)

    async def write_stdin(self, run_dir: str, data: bytes) -> None:
        for start in range(0, len(data), STDIN_CHUNK_BYTES):
            part = base64.b64encode(data[start : start + STDIN_CHUNK_BYTES]).decode()
            answer = await self._exec(["sh", "-c", _scripts.WRITE, "k8write", run_dir, part])
            if answer.exit_code != 0:
                raise SandboxError(f"write to stdin failed: {answer.stderr.strip()[-300:]}")

    async def signal(self, run_dir: str, name: str) -> None:
        await self._exec(["sh", "-c", _scripts.SIGNAL, "k8signal", run_dir, name])

    async def status(self, run_dir: str) -> int | None:
        answer = await self._exec(["sh", "-c", _scripts.STATUS, "k8status", run_dir])
        text = answer.stdout.strip()
        if text == "K8GONE" or answer.exit_code != 0:
            raise SandboxError(f"the process run in {run_dir} is gone")
        return None if text == "-" else int(text)

    async def run(self, script: str, *, user: str | None) -> tuple[int, bytes, bytes]:
        """Run ``script`` to completion (stdin closed) and return its exit code and output."""
        out, err = bytearray(), bytearray()
        run_dir, chunk = await self.start(script, user=user, stdin=False, wait_s=WAIT_S)
        try:
            out_off = err_off = 0
            while True:
                if chunk is not None:
                    out.extend(chunk.stdout)
                    err.extend(chunk.stderr)
                    del out[:-OUTPUT_TAIL_BYTES]
                    del err[:-OUTPUT_TAIL_BYTES]
                    out_off += len(chunk.stdout)
                    err_off += len(chunk.stderr)
                    if chunk.exit_code is not None and out_off >= chunk.stdout_size and err_off >= chunk.stderr_size:
                        return chunk.exit_code, bytes(out), bytes(err)
                chunk = await self.read(run_dir, out_off, err_off, wait_s=WAIT_S, until_exit=True, cleanup=True)
        except BaseException:
            # A cancelled or failed wait must not leave the command running.
            with contextlib.suppress(BaseException):
                await asyncio.shield(self.signal(run_dir, "KILL"))
            raise


class Kosa8Process(RuntimeProcess):
    """A process started by ``Runtime.exec``: stdin is a FIFO, stdout and stderr are read as
    they grow. Reading either stream, or ``wait``, starts one task that follows both."""

    def __init__(self, runner: Runner, run_dir: str) -> None:
        self._runner = runner
        self.run_dir = run_dir
        self.returncode: int | None = None
        self._queues: tuple[asyncio.Queue[bytes | None], asyncio.Queue[bytes | None]] = (asyncio.Queue(), asyncio.Queue())
        self._pump: asyncio.Task[None] | None = None
        self._error: BaseException | None = None
        self._done = asyncio.Event()
        self.stdout: AsyncIterator[bytes] = self._stream(0)
        self.stderr: AsyncIterator[bytes] = self._stream(1)

    def _follow(self) -> None:
        if self._pump is None:
            self._pump = asyncio.ensure_future(self._run_pump())

    async def _run_pump(self) -> None:
        out_off = err_off = 0
        try:
            while True:
                chunk = await self._runner.read(self.run_dir, out_off, err_off, wait_s=WAIT_S, until_exit=False, cleanup=True)
                if chunk.stdout:
                    self._queues[0].put_nowait(chunk.stdout)
                if chunk.stderr:
                    self._queues[1].put_nowait(chunk.stderr)
                out_off += len(chunk.stdout)
                err_off += len(chunk.stderr)
                if chunk.exit_code is not None and out_off >= chunk.stdout_size and err_off >= chunk.stderr_size:
                    self.returncode = chunk.exit_code
                    return
        except BaseException as e:  # handed to the readers
            self._error = e if isinstance(e, Exception) else SandboxError("the process stream was cancelled")
            if not isinstance(e, Exception):
                raise
        finally:
            for queue in self._queues:
                queue.put_nowait(None)
            self._done.set()

    async def _stream(self, index: int) -> AsyncIterator[bytes]:
        self._follow()
        queue = self._queues[index]
        while (data := await queue.get()) is not None:
            yield data
        if self._error is not None:
            raise SandboxError(f"kosa8 process stream failed: {self._error}") from self._error

    async def write(self, data: bytes) -> None:
        await self._runner.write_stdin(self.run_dir, data)

    async def wait(self) -> int:
        self._follow()
        await self._done.wait()
        if self.returncode is None:
            raise SandboxError(f"kosa8 process failed: {self._error}") from self._error
        return self.returncode

    async def poll(self) -> int | None:
        if self.returncode is not None or self._done.is_set():
            return self.returncode
        try:
            return await self._runner.status(self.run_dir)
        except SandboxError:
            return None if not self._done.is_set() else self.returncode

    async def terminate(self) -> None:
        await self._runner.signal(self.run_dir, "TERM")

    async def kill(self) -> None:
        await self._runner.signal(self.run_dir, "KILL")

    def close(self) -> None:
        if self._pump is not None and not self._pump.done():
            self._pump.cancel()
