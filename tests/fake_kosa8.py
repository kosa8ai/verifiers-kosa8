"""A stand-in for kosa8 Cloud: buffered execs run the real ``sh`` scripts on this machine,
and the files API reads and writes local files. It records every API call."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kosa8.errors import Kosa8ApiError, Kosa8NotFoundError


@dataclass
class Answer:
    exit_code: int | None
    stdout: str
    stderr: str


def _not_found(what: str) -> Kosa8NotFoundError:
    return Kosa8NotFoundError(f"no such {what}", status=404, code="not_found")


class FakeFiles:
    def __init__(self, box: FakeBox) -> None:
        self.box = box

    def _path(self, path: str) -> Path:
        assert path.startswith("/"), f"the backend sends absolute paths, got {path!r}"
        return Path(path)

    async def read(self, path: str, *, offset: int | None = None, length: int | None = None) -> bytes:
        self.box.calls.append(("files.read", path, offset, length))
        p = self._path(path)
        if not p.is_file():
            raise _not_found(f"file {path}")
        data = p.read_bytes()
        start = offset or 0
        if length is not None and start >= len(data):
            raise Kosa8ApiError("range not satisfiable", status=416, code="range")
        return data[start:] if length is None else data[start : start + length]

    async def read_raw(self, path: str) -> bytes:
        self.box.calls.append(("files.read_raw", path))
        p = self._path(path)
        if not p.is_file():
            raise _not_found(f"file {path}")
        return p.read_bytes()

    async def write(self, path: str, content: bytes, *, mode: int | None = None) -> dict[str, Any]:
        self.box.calls.append(("files.write", path, len(content), mode))
        p = self._path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        if mode is not None:
            p.chmod(mode)
        return {"path": path, "size": len(content)}

    async def write_raw(self, path: str, content: bytes) -> dict[str, Any]:
        self.box.calls.append(("files.write_raw", path, len(content)))
        p = self._path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        return {"path": path, "size": len(content)}


class FakePreviews:
    def __init__(self, box: FakeBox) -> None:
        self.box = box

    async def create(self, port: int, *, public: bool | None = None) -> dict[str, Any]:
        self.box.calls.append(("previews.create", port, public))
        return {"port": port, "public": public, "url": f"https://{port}-{self.box.id}.preview.test/"}


class FakeBox:
    def __init__(self, cloud: FakeCloud, sandbox_id: str, kwargs: dict[str, Any]) -> None:
        self.cloud = cloud
        self.id = sandbox_id
        self.kwargs = kwargs
        self.state = "creating"
        self.calls: list[tuple[Any, ...]] = []
        self.files = FakeFiles(self)
        self.previews = FakePreviews(self)
        self.exec_bodies: list[int] = []

    async def wait_until_running(self, *, timeout: float = 300.0) -> FakeBox:
        self.state = "running"
        return self

    async def exec(self, argv: list[str], *, timeout_s: float | None = None) -> Answer:
        if self.state != "running":
            raise Kosa8ApiError(f"the sandbox is {self.state}", status=409, code="not_running")
        assert timeout_s is not None and 1 <= timeout_s <= 90
        self.exec_bodies.append(sum(len(a) for a in argv))
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/")},
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
        return Answer(proc.returncode, out.decode(errors="replace"), err.decode(errors="replace"))


class FakeSandboxes:
    def __init__(self, cloud: FakeCloud) -> None:
        self.cloud = cloud

    async def create(self, **kwargs: Any) -> FakeBox:
        self.cloud.calls.append(("create", kwargs))
        self.cloud.created += 1
        box = FakeBox(self.cloud, f"sbx_fake{self.cloud.created}", kwargs)
        self.cloud.boxes[box.id] = box
        return box


class FakeCloud:
    """``kosa8.AsyncCloud`` as the backend uses it."""

    instances: list[FakeCloud] = []

    def __init__(self, api_key: str | None = None, *, base_url: str | None = None, timeout: float = 120.0) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self.calls: list[tuple[Any, ...]] = []
        self.boxes: dict[str, FakeBox] = {}
        self.created = 0
        self.closed = False
        self.egress_applied = True
        self.sandboxes = FakeSandboxes(self)
        FakeCloud.instances.append(self)

    async def aclose(self) -> None:
        self.closed = True

    async def _request(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        parts = path.strip("/").split("/")
        box = self.boxes.get(parts[2]) if len(parts) > 2 else None
        if box is None or box.state == "deleted":
            raise _not_found(f"sandbox {parts[2] if len(parts) > 2 else path}")
        if method == "DELETE" and len(parts) == 3:
            box.state = "deleted"
            return None
        if method == "GET" and len(parts) == 3:
            return {"sandbox": {"id": box.id, "state": box.state}}
        if method == "PUT" and parts[3:] == ["egress"]:
            return {"egress": body, "applied": self.egress_applied}
        raise AssertionError(f"unexpected call {method} {path}")
