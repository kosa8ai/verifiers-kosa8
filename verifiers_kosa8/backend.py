"""The kosa8 runtime for verifiers: every rollout in its own kosa8 Cloud microVM."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import math
import os
import posixpath
import re
import shlex
import time
import uuid
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, model_validator
from verifiers.v1.configs.runtime import CustomRuntimeConfig, NetworkPolicyConfig
from verifiers.v1.errors import SandboxError
from verifiers.v1.runtimes import CustomRuntimeInfo, ProgramResult, Runtime, RuntimeBackend, RuntimeProcess
from verifiers.v1.runtimes.base import SERVICE_PORT
from verifiers.v1.utils.aio import run_shielded

from ._process import EXEC_TIMEOUT_S, Kosa8Process, Runner, command_script

logger = logging.getLogger(__name__)

IMPORT_PATH = "verifiers_kosa8.Kosa8Backend"

#: kosa8 Cloud sandbox sizes, vCPU x GiB.
SIZES: tuple[tuple[float, float], ...] = ((0.25, 0.5), (0.5, 1), (1, 2), (2, 4), (4, 8), (8, 16), (16, 32))
DISK_RANGE_GB = (8, 200)
#: Files the plain files endpoint takes; past this the streamed endpoint is used.
PLAIN_FILE_BYTES = 8 * 1024 * 1024
_DEAD_STATES = ("deleted", "stopped", "error", "expired", "terminated")

_NAME = re.compile(r"^(?=.{1,253}$)[a-z0-9_-]{1,63}(\.[a-z0-9_-]{1,63})*$")


def _host_rule(rule: str) -> str:
    """A verifiers network rule as kosa8 egress takes it: a host name, a ``*.domain``
    wildcard, an IPv4 address or an IPv4 CIDR. Anything else raises ValueError."""
    entry = rule.strip().lower().rstrip(".")
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError:
        network = None
    if network is not None:
        if network.version != 4:
            raise ValueError(f"kosa8 egress rules are IPv4 only, not {rule!r}")
        return str(network) if "/" in entry else str(network.network_address)
    name = entry[2:] if entry.startswith("*.") else entry
    if _NAME.match(name) and not re.fullmatch(r"[0-9.]+", name) and (not entry.startswith("*.") or "." in name):
        return entry
    raise ValueError(
        f"kosa8 cannot enforce the network rule {rule!r}: use a host name (pypi.org), a *.domain wildcard, "
        "an IPv4 address or an IPv4 CIDR, without a scheme, port or path"
    )


class Kosa8Config(CustomRuntimeConfig, NetworkPolicyConfig):
    """``[env.agent.runtime]`` for kosa8. ``type`` and ``import_path`` select it; every other field is optional::

    [env.agent.runtime]
    type = "custom"
    import_path = "verifiers_kosa8.Kosa8Backend"
    cpu = 2
    memory = 4
    """

    type: Literal["custom"] = "custom"
    import_path: str = IMPORT_PATH
    image: str | None = None
    """OCI image to boot (a task's ``image`` takes its place). None boots ``template``."""
    template: str = "python"
    """kosa8 template used when no image is set (``python``: Debian with Python 3.12)."""
    workdir: str | None = None
    """Working directory; None uses the task's workdir, or /app."""
    cpu: float | None = None
    """vCPUs. kosa8 rounds ``cpu`` and ``memory`` up to the smallest size that holds both
    (0.25x0.5, 0.5x1, 1x2, 2x4, 4x8, 8x16 or 16x32 vCPU x GiB). Neither set: 1x2."""
    memory: float | None = None
    """Memory in GiB, a hard ceiling for the whole microVM."""
    disk: float | None = None
    """Disk in GiB, a hard ceiling, rounded up to a whole number from 8 to 200."""
    region: str | None = None
    """``us-ash1``, ``eu-hel1``, ``us`` or ``eu``; None lets kosa8 choose."""
    ttl_s: int | None = Field(3600, ge=60)
    """kosa8 deletes the sandbox this many seconds after it starts, even if this process
    dies before teardown. None keeps it until it is deleted."""
    labels: dict[str, str] = Field(default_factory=dict)
    """Labels stored on each sandbox (at most 14; the runtime adds two)."""
    secrets: list[str] = Field(default_factory=list)
    """Names of kosa8 org secrets the sandbox holds (kosa8 swaps the value in on the way out)."""
    base_url: str | None = None
    """kosa8 API address; None uses ``KOSA8_CLOUD_URL``, then https://api.kosa8.com."""
    api_key_env: str = "KOSA8_API_KEY"
    """Environment variable holding the kosa8 API key (never stored in the config)."""
    run_dir: str = "/.vf-kosa8"
    """Directory in the sandbox for process bookkeeping (stdin FIFOs, output files)."""
    create_timeout_s: float = 600
    """Seconds to wait for a new sandbox to run (a first pull of a large image is slow)."""

    @model_validator(mode="after")
    def _check_kosa8(self) -> Self:
        for rule in self.allow:
            if rule != "*":
                _host_rule(rule)
        for rule in self.block:
            if rule != "*":
                _host_rule(rule)
        if len(self.labels) > 14:
            raise ValueError("a kosa8 sandbox has at most 16 labels; the runtime adds 2, so give at most 14")
        if not self.run_dir.startswith("/") or self.run_dir.rstrip("/") in ("", "/tmp", "/var/tmp"):
            raise ValueError("run_dir must be an absolute path outside /tmp and /var/tmp")
        return self


def size_for(cpu: float | None, memory: float | None) -> str:
    """The smallest kosa8 size with at least ``cpu`` vCPUs and ``memory`` GiB."""
    if cpu is None and memory is None:
        return "1x2"
    for vcpu, gib in SIZES:
        if (cpu is None or cpu <= vcpu) and (memory is None or memory <= gib):
            return f"{vcpu:g}x{gib:g}"
    raise SandboxError(f"kosa8 has no size with {cpu} vCPUs and {memory} GiB; the largest is 16x32")


def disk_for(disk: float | None) -> int | None:
    if disk is None or disk <= 0:
        return None
    gb = max(DISK_RANGE_GB[0], math.ceil(disk))
    if gb > DISK_RANGE_GB[1]:
        raise SandboxError(f"kosa8 disks are at most {DISK_RANGE_GB[1]} GiB, not {disk}")
    return gb


def egress_policy(config: NetworkPolicyConfig, routes: list[str] | None) -> dict[str, Any]:
    """The kosa8 egress policy for a verifiers policy, with ``routes`` (framework endpoints)
    let through. ``routes=None`` opens the network again."""
    if routes is None or not config.network_restricted:
        return {"internet": True}
    hosts = [h for h in (urlsplit(r).hostname for r in routes) if h]
    if config.allow == ["*"]:
        deny: list[str] = []
        for rule in config.block:
            entry = _host_rule(rule)
            deny.append(entry)
            if not entry.startswith("*.") and not entry[0].isdigit():
                deny.append(f"*.{entry}")  # verifiers: a bare blocked domain includes its subdomains
        return {"internet": True, "deny": list(dict.fromkeys(deny))}
    allow = [_host_rule(h) for h in hosts] + [_host_rule(r) for r in config.allow]
    return {"internet": False, "allow": list(dict.fromkeys(allow))}


# One kosa8 client per event loop, shared by every live runtime on it (one HTTP pool).
@dataclass
class _Shared:
    cloud: Any
    leases: int = 0


_clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str | None, str | None], _Shared]] = weakref.WeakKeyDictionary()


def _api_key(config: Kosa8Config) -> str | None:
    return os.environ.get(config.api_key_env) or None


def _lease(config: Kosa8Config) -> Any:
    from kosa8 import AsyncCloud

    loop = asyncio.get_running_loop()
    key = (_api_key(config), config.base_url)
    per_loop = _clients.setdefault(loop, {})
    shared = per_loop.get(key)
    if shared is None:
        shared = per_loop[key] = _Shared(AsyncCloud(key[0], base_url=config.base_url, timeout=EXEC_TIMEOUT_S + 30))
    shared.leases += 1
    return shared.cloud


async def _release(config: Kosa8Config, cloud: Any) -> None:
    per_loop = _clients.get(asyncio.get_running_loop(), {})
    key = (_api_key(config), config.base_url)
    shared = per_loop.get(key)
    if shared is None or shared.cloud is not cloud:
        with contextlib.suppress(Exception):
            await cloud.aclose()
        return
    shared.leases -= 1
    if shared.leases <= 0:
        del per_loop[key]
        with contextlib.suppress(Exception):
            await cloud.aclose()


@asynccontextmanager
async def leased_cloud(config: Kosa8Config) -> AsyncIterator[Any]:
    cloud = _lease(config)
    try:
        yield cloud
    finally:
        await _release(config, cloud)


class Kosa8Backend(RuntimeBackend):
    """A verifiers ``RuntimeBackend`` on kosa8 Cloud: one microVM sandbox per runtime.

    Commands run over kosa8's buffered exec through a small ``sh`` protocol (``_scripts.py``),
    so a process can outlive one request, take stdin while it runs and stream its output.
    Files go through the kosa8 files API, ports through public previews, and network
    policies through the sandbox's egress policy, which the host enforces.
    """

    config_class = Kosa8Config
    is_local: ClassVar[bool] = False
    SUPPORTS_TASK_IMAGES: ClassVar[bool] = True
    SUPPORTS_USER_SWITCHING: ClassVar[bool] = True
    SUPPORTS_STOP_CONFIRMATION: ClassVar[bool] = True
    SUPPORTS_MEMORY_LIMIT: ClassVar[bool] = True
    SUPPORTS_DISK_LIMIT: ClassVar[bool] = True
    SUPPORTS_PORT_EXPOSURE: ClassVar[bool] = True

    def __init__(self, config: Kosa8Config, name: str | None = None) -> None:
        super().__init__(name)
        self.config = config.model_copy(update={"workdir": config.workdir or "/app"})
        self.info = CustomRuntimeInfo(**self.config.model_dump())
        self._cloud: Any = None
        self._box: Any = None
        self._deleted = False
        self._previews: dict[int, str] = {}
        self._expose_lock = asyncio.Lock()
        self._processes: weakref.WeakSet[Kosa8Process] = weakref.WeakSet()
        self.runner = Runner(self._exec_raw, self._stage, self.config.run_dir)

    @property
    def sandbox_id(self) -> str | None:
        """The kosa8 sandbox id (``sbx_...``), once it is created."""
        return self.info.id

    @property
    def published_port(self) -> int:
        return SERVICE_PORT

    # ---- lifecycle ----

    async def start(self) -> None:
        from kosa8.errors import Kosa8Error

        started = time.perf_counter()
        self._cloud = _lease(self.config)
        config = self.config
        labels = {**config.labels, "verifiers.runtime": "verifiers-kosa8", "verifiers.name": self.name[:63]}
        create: dict[str, Any] = {
            "template": None if config.image else config.template,
            "image": config.image,
            "size": size_for(config.cpu, config.memory),
            "disk_gb": disk_for(config.disk),
            "region": config.region,
            "ttl_s": config.ttl_s,
            "labels": labels,
            "name": self.name,
            "secrets": list(config.secrets) or None,
            # Setup runs with the network open; `prepare_execution` applies the task's policy.
            "egress": {"internet": True},
            "wait": False,
            "idempotency_key": f"vf-{uuid.uuid4().hex}",
        }
        create = {k: v for k, v in create.items() if v is not None}
        try:
            # Shielded through the id capture: a cancel mid-POST would leave a sandbox that
            # teardown never learned the id of.
            async def create_and_capture_id() -> Any:
                box = await self._cloud.sandboxes.create(**create)
                self._box = box
                self.info.id = box.id
                return box

            box = await run_shielded(create_and_capture_id())
            await box.wait_until_running(timeout=config.create_timeout_s)
            answer = await box.exec(
                ["sh", "-c", 'mkdir -p -- "$1" "$2" && chmod 700 "$2"', "k8", config.workdir, config.run_dir],
                timeout_s=EXEC_TIMEOUT_S,
            )
            if answer.exit_code != 0:
                raise SandboxError(f"could not create {config.workdir}: {answer.stderr.strip()[-300:]}")
        except SandboxError:
            raise
        except (Kosa8Error, OSError, TimeoutError) as e:
            raise SandboxError(f"kosa8 sandbox provisioning failed: {e}") from e
        logger.debug("Started kosa8 runtime %s in %.1fs", self.info.id, time.perf_counter() - started)

    async def teardown(self) -> None:
        for process in list(self._processes):
            process.close()
        cloud, self._cloud = self._cloud, None
        if cloud is None:
            return
        try:
            await self._delete(cloud)
        finally:
            await _release(self.config, cloud)

    async def _delete(self, cloud: Any) -> None:
        from kosa8.errors import Kosa8NotFoundError

        if self.info.id is None or self._deleted:
            return
        try:
            await cloud._request("DELETE", f"/v1/sandboxes/{self.info.id}")
        except Kosa8NotFoundError:
            pass
        except Exception as e:  # teardown is best-effort; ttl_s is the backstop
            logger.warning("Failed to delete kosa8 sandbox %s - %s: %s", self.info.id, type(e).__name__, e)
            return
        self._deleted = True

    def cleanup(self) -> None:
        """Synchronous backstop at interpreter exit: delete the sandbox if teardown did not."""
        if self.info.id is None or self._deleted:
            return
        from kosa8 import Kosa8Cloud
        from kosa8.errors import Kosa8NotFoundError

        try:
            Kosa8Cloud(_api_key(self.config), base_url=self.config.base_url)._request("DELETE", f"/v1/sandboxes/{self.info.id}")
        except Kosa8NotFoundError:
            pass
        except Exception:  # best effort at exit
            return
        self._deleted = True

    async def verify_stopped(self) -> None:
        from kosa8.errors import Kosa8NotFoundError

        if not self.stopped or self.info.borrowed:
            raise SandboxError("cannot confirm termination of a live or borrowed sandbox")
        if self.info.id is None:
            return
        try:
            async with asyncio.timeout(60), leased_cloud(self.config) as cloud:
                delay = 0.2
                while True:
                    try:
                        answer = await cloud._request("GET", f"/v1/sandboxes/{self.info.id}")
                    except Kosa8NotFoundError:
                        return
                    if (answer or {}).get("sandbox", {}).get("state") in _DEAD_STATES:
                        return
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 3)
        except Exception as error:
            raise SandboxError(f"could not confirm kosa8 sandbox {self.info.id} was deleted") from error

    # ---- processes ----

    def _require_box(self) -> Any:
        if self._box is None or self._cloud is None:
            raise SandboxError("the kosa8 runtime is not running (start() not called, or already stopped)")
        return self._box

    async def _exec_raw(self, argv: list[str]) -> Any:
        box = self._require_box()
        try:
            return await box.exec(argv, timeout_s=EXEC_TIMEOUT_S)
        except Exception as e:  # a sandbox/API failure is one rollout's problem, not the eval's
            raise SandboxError(f"kosa8 exec failed: {e}") from e

    async def _stage(self, path: str, data: bytes) -> None:
        box = self._require_box()
        try:
            await box.files.write(path, data, mode=0o600)
        except Exception as e:
            raise SandboxError(f"kosa8 could not stage a command: {e}") from e

    def _script(self, runtime: Runtime, argv: list[str], env: dict[str, str]) -> str:
        return command_script(argv, runtime.process_env(env), self.config.workdir or "/app")

    async def exec(self, runtime: Runtime, argv: list[str], env: dict[str, str]) -> RuntimeProcess:
        script = self._script(runtime, argv, env)
        run_dir, _ = await self.runner.start(script, user=runtime.user, stdin=True, wait_s=0)
        process = Kosa8Process(self.runner, run_dir)
        self._processes.add(process)
        return process

    async def run(self, runtime: Runtime, argv: list[str], env: dict[str, str], **_: Any) -> ProgramResult:
        script = self._script(runtime, argv, env)
        code, out, err = await self.runner.run(script, user=runtime.user)
        return ProgramResult(code, out.decode(errors="replace"), err.decode(errors="replace"))

    async def run_background(self, runtime: Runtime, argv: list[str], env: dict[str, str], log: str) -> None:
        # A detached job: no client connection is held while it runs.
        wrapped = ["sh", "-c", f'exec "$@" > {shlex.quote(log)} 2>&1 < /dev/null', "sh", *argv]
        await self.runner.start(self._script(runtime, wrapped, env), user=runtime.user, stdin=False, wait_s=0)

    # ---- files ----

    def _abs(self, path: str) -> str:
        if not path:
            raise SandboxError("a path is required")
        return posixpath.normpath(path if path.startswith("/") else posixpath.join(self.config.workdir or "/app", path))

    async def read(self, runtime: Runtime, path: str, max_bytes: int | None = None) -> bytes:
        if runtime.user is not None:
            # The files API acts as root; a user view reads through exec, as the user.
            return await super().read(runtime, path, max_bytes)
        from kosa8.errors import Kosa8ApiError

        box = self._require_box()
        target = self._abs(path)
        try:
            if max_bytes is None:
                return await box.files.read_raw(target)
            if max_bytes == 0:
                data = await box.files.read(target, offset=0, length=1)
                return data[:0]
            return await box.files.read(target, offset=0, length=max_bytes)
        except Kosa8ApiError as e:
            if getattr(e, "status", None) == 416:  # an empty file has no byte range to serve
                return b""
            raise SandboxError(f"read {path!r}: {e}") from e
        except Exception as e:
            raise SandboxError(f"read {path!r}: {e}") from e

    async def write(self, runtime: Runtime, path: str, data: bytes) -> None:
        target = self._abs(path)
        if runtime.user is not None:
            # Stage as root, then copy in as the user, so the file is the user's own.
            root = runtime.with_user(None)
            staged = f"/tmp/vf-kosa8-write-{uuid.uuid4().hex}"
            try:
                await root.write(staged, data)
                await root.run(["chmod", "644", staged], {})
                copy = 'mkdir -p "$(dirname "$1")" && cat -- "$2" > "$1"'
                result = await runtime.run(["sh", "-c", copy, "sh", target, staged], {})
            finally:
                await root.run(["rm", "-f", staged], {})
            if result.exit_code != 0:
                raise SandboxError(f"write {path!r}: {result.stderr.strip()[-500:]}")
            return
        box = self._require_box()
        try:
            if len(data) <= PLAIN_FILE_BYTES:
                await box.files.write(target, data)
            else:
                await box.files.write_raw(target, data)
        except Exception as e:
            raise SandboxError(f"write {path!r}: {e}") from e

    # ---- network ----

    async def expose(self, port: int) -> str:
        """Publish ``port`` at a public kosa8 preview URL (no kosa8 sign-in, like Prime's
        exposed ports). It closes when the sandbox is deleted."""
        async with self._expose_lock:
            if port not in self._previews:
                box = self._require_box()
                try:
                    preview = await box.previews.create(port, public=True)
                except Exception as e:
                    raise SandboxError(f"kosa8 expose port {port} failed: {e}") from e
                self._previews[port] = str(preview["url"]).rstrip("/")
        return self._previews[port]

    async def prepare_execution(self, routes: list[str] | None, network: NetworkPolicyConfig | None = None) -> None:
        """Apply the network policy (or ``network``) through the sandbox's kosa8 egress
        policy, which the host enforces from the next packet; ``routes=None`` opens it."""
        if not self.network_restricted:
            return
        policy = egress_policy(network or self.config, routes)
        self._require_box()
        try:
            answer = await self._cloud._request("PUT", f"/v1/sandboxes/{self.info.id}/egress", policy)
        except Exception as e:
            raise SandboxError(f"kosa8 egress policy failed: {e}") from e
        if (answer or {}).get("applied") is False:
            raise SandboxError(f"kosa8 did not apply the egress policy to sandbox {self.info.id}; refusing to start the agent unrestricted")
        logger.debug("Applied egress policy %s to kosa8 runtime %s", policy, self.info.id)
