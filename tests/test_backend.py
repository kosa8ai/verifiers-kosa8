"""Unit tests with a fake kosa8 Cloud whose buffered execs run the real sh scripts locally."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import kosa8
import pytest
from pydantic import TypeAdapter, ValidationError
from verifiers.v1.configs.runtime import NetworkPolicyConfig
from verifiers.v1.errors import SandboxError
from verifiers.v1.runtimes import RuntimeConfig, backend_cls, provision_runtime

import verifiers_kosa8
from verifiers_kosa8 import Kosa8Backend, Kosa8Config, _process, egress_policy, size_for
from verifiers_kosa8.backend import disk_for

from .fake_kosa8 import FakeCloud


@pytest.fixture(autouse=True)
def fake_cloud(monkeypatch):
    FakeCloud.instances.clear()
    monkeypatch.setattr(kosa8, "AsyncCloud", FakeCloud)
    monkeypatch.setenv("KOSA8_API_KEY", "k8c_test_not_a_real_key")
    return FakeCloud


@pytest.fixture
def config(tmp_path: Path) -> Kosa8Config:
    return Kosa8Config(workdir=str(tmp_path / "app"), run_dir=str(tmp_path / "run"), ttl_s=600, labels={"purpose": "unit"})


@contextlib.asynccontextmanager
async def runtime_for(config: Kosa8Config):
    async with provision_runtime(config) as view:
        yield view


def box_of(view) -> object:
    return FakeCloud.instances[-1].boxes[view.backend.info.id]


# ---- config ----


def test_custom_runtime_config_loads_the_plugin() -> None:
    config = TypeAdapter(RuntimeConfig).validate_python(
        {"type": "custom", "import_path": "verifiers_kosa8.Kosa8Backend", "cpu": 2, "memory": 4, "region": "eu"}
    )
    assert isinstance(config, Kosa8Config)
    assert backend_cls(config) is Kosa8Backend
    assert (config.cpu, config.memory, config.region) == (2, 4, "eu")
    assert isinstance(config, NetworkPolicyConfig)


def test_config_defaults_and_import_path() -> None:
    config = Kosa8Config()
    assert config.import_path == verifiers_kosa8.IMPORT_PATH == "verifiers_kosa8.Kosa8Backend"
    assert config.template == "python" and config.image is None and config.ttl_s == 3600
    assert not config.network_restricted


def test_config_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(RuntimeConfig).validate_python({"type": "custom", "import_path": "verifiers_kosa8.Kosa8Backend", "regoin": "eu"})


@pytest.mark.parametrize("rule", ["https://pypi.org", "pypi.org:443", "pypi.org/simple", "::1", "*.com"])
def test_config_rejects_rules_kosa8_cannot_enforce(rule: str) -> None:
    with pytest.raises(ValidationError, match="kosa8"):
        Kosa8Config(allow=[rule])


def test_config_limits_labels_and_run_dir() -> None:
    with pytest.raises(ValidationError, match="labels"):
        Kosa8Config(labels={f"k{i}": "v" for i in range(15)})
    with pytest.raises(ValidationError, match="run_dir"):
        Kosa8Config(run_dir="/tmp")


@pytest.mark.parametrize(
    "cpu,memory,size",
    [(None, None, "1x2"), (1, 2, "1x2"), (0.25, None, "0.25x0.5"), (2, 1, "2x4"), (None, 5, "4x8"), (16, 32, "16x32")],
)
def test_size_for(cpu, memory, size) -> None:
    assert size_for(cpu, memory) == size


def test_size_and_disk_limits() -> None:
    with pytest.raises(SandboxError):
        size_for(32, None)
    assert disk_for(None) is None and disk_for(2) == 8 and disk_for(20.5) == 21
    with pytest.raises(SandboxError):
        disk_for(500)


def test_egress_policy_mapping() -> None:
    routes = ["https://abc.trycloudflare.com/v1", "http://10.1.2.3:8000/mcp"]
    assert egress_policy(Kosa8Config(allow=["pypi.org"]), None) == {"internet": True}
    assert egress_policy(Kosa8Config(allow=["pypi.org", "*.github.com"]), routes) == {
        "internet": False,
        "allow": ["abc.trycloudflare.com", "10.1.2.3", "pypi.org", "*.github.com"],
    }
    assert egress_policy(Kosa8Config(allow=[]), routes) == {"internet": False, "allow": ["abc.trycloudflare.com", "10.1.2.3"]}
    assert egress_policy(Kosa8Config(block=["huggingface.co", "*.hf.co", "10.0.0.0/8"]), routes) == {
        "internet": True,
        "deny": ["huggingface.co", "*.huggingface.co", "*.hf.co", "10.0.0.0/8"],
    }


def test_task_network_policy_composes() -> None:
    config = Kosa8Config(allow=["pypi.org", "github.com"]).with_task_network_policy(NetworkPolicyConfig(allow=["pypi.org"]))
    assert isinstance(config, Kosa8Config) and config.allow == ["pypi.org"]


# ---- lifecycle ----


async def test_start_creates_one_sandbox_and_teardown_deletes_it(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        cloud = FakeCloud.instances[-1]
        kind, kwargs = cloud.calls[0]
        assert kind == "create"
        assert kwargs["template"] == "python" and "image" not in kwargs
        assert kwargs["size"] == "1x2" and kwargs["ttl_s"] == 600 and kwargs["egress"] == {"internet": True}
        assert kwargs["labels"]["purpose"] == "unit" and kwargs["labels"]["verifiers.runtime"] == "verifiers-kosa8"
        assert kwargs["wait"] is False and kwargs["idempotency_key"].startswith("vf-")
        assert Path(config.workdir).is_dir() and Path(config.run_dir).is_dir()
        assert view.backend.sandbox_id == view.info.id == "sbx_fake1"
        assert cloud.api_key == "k8c_test_not_a_real_key"
    assert ("DELETE", "/v1/sandboxes/sbx_fake1", None) in cloud.calls
    assert cloud.closed
    await view.backend.verify_stopped()


async def test_image_and_resources(config: Kosa8Config) -> None:
    config = config.model_copy(update={"image": "python:3.12-alpine", "cpu": 2, "memory": 3, "disk": 10, "region": "eu"})
    async with runtime_for(config):
        _, kwargs = FakeCloud.instances[-1].calls[0]
    assert kwargs["image"] == "python:3.12-alpine" and "template" not in kwargs
    assert (kwargs["size"], kwargs["disk_gb"], kwargs["region"]) == ("2x4", 10, "eu")


async def test_cleanup_is_a_noop_after_teardown(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        pass
    view.backend.cleanup()  # deleted already: no second client, no error


async def test_verify_stopped_refuses_a_live_runtime(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        with pytest.raises(SandboxError, match="live"):
            await view.backend.verify_stopped()


# ---- processes ----


async def test_run(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        result = await view.run(["sh", "-c", 'echo "$GREETING"; pwd; echo diagnostic >&2; exit 3'], {"GREETING": "hi"})
        assert result.exit_code == 3
        lines = result.stdout.splitlines()
        assert lines[0] == "hi" and lines[1].endswith("/app"), lines
        assert result.stderr.strip() == "diagnostic"
        stdin = await view.run(["cat"], {})
        assert stdin.exit_code == 0 and stdin.stdout == ""
        missing = await view.run(["no-such-program-vf"], {})
        assert missing.exit_code == 127


async def test_run_binds_view_env(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        bound = view.with_env({"A": "from view", "B": "x y 'z'"})
        result = await bound.run(["sh", "-c", 'echo "$A|$B"'], {"A": "per call"})
        assert result.stdout.strip() == "per call|x y 'z'"


async def test_run_rejects_bad_env_names(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        with pytest.raises(ValueError, match="environment variable"):
            await view.run(["true"], {"BAD-NAME": "1"})


async def test_run_short_command_is_one_request(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        box = box_of(view)
        before = len(box.exec_bodies)
        await view.run(["true"], {})
        assert len(box.exec_bodies) - before == 1
        assert not any(Path(config.run_dir).iterdir()), "a finished run removes its directory"


async def test_run_large_output_in_chunks(config: Kosa8Config, monkeypatch) -> None:
    monkeypatch.setattr(_process, "CHUNK_BYTES", 64 * 1024)
    async with runtime_for(config) as view:
        script = "import sys; sys.stdout.write('x' * 300000); sys.stderr.write('e' * 150000)"
        result = await view.run(["python3", "-c", script], {})
        assert result.exit_code == 0
        assert len(result.stdout) == 300000 and len(result.stderr) == 150000


async def test_run_outlives_one_request(config: Kosa8Config, monkeypatch) -> None:
    monkeypatch.setattr(_process, "WAIT_S", 0.3)
    async with runtime_for(config) as view:
        result = await view.run(["sh", "-c", "sleep 1.2; echo done"], {})
        assert result.stdout.strip() == "done"
        assert len(box_of(view).exec_bodies) >= 4


async def test_large_command_is_staged(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        big = "y" * 120_000
        result = await view.run(["sh", "-c", 'printf %s "$BIG" | wc -c'], {"BIG": big})
        assert result.stdout.strip() == "120000"
        box = box_of(view)
        assert any(call[0] == "files.write" and call[1].endswith("/cmd") and call[3] == 0o600 for call in box.calls)
        assert max(box.exec_bodies) < _process.BODY_LIMIT


async def test_cancelled_run_kills_the_command(config: Kosa8Config, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(_process, "WAIT_S", 0.2)
    marker = tmp_path / "marker"
    async with runtime_for(config) as view:
        task = asyncio.ensure_future(view.run(["sh", "-c", f"sleep 2; touch {marker}"], {}))
        await asyncio.sleep(0.8)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(2.5)
        assert not marker.exists()


async def test_exec_streams_and_takes_stdin(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        process = await view.exec(["sh", "-c", 'read line; echo "got $line"; echo oops >&2; exit 4'], {})
        await process.write(b"ping\n")
        stdout = b"".join([chunk async for chunk in process.stdout])
        stderr = b"".join([chunk async for chunk in process.stderr])
        assert await process.wait() == 4
        assert stdout.strip() == b"got ping" and stderr.strip() == b"oops"
        assert await process.poll() == 4


async def test_exec_kill(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        sleeper = await view.exec(["sleep", "600"], {})
        assert await sleeper.poll() is None
        await sleeper.kill()
        async with asyncio.timeout(30):
            assert await sleeper.wait() != 0


async def test_exec_output_arrives_while_running(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        process = await view.exec(["sh", "-c", "echo first; sleep 30"], {})
        stream = process.stdout
        async with asyncio.timeout(10):
            assert (await anext(stream)).strip() == b"first"
        await process.kill()
        await process.wait()


async def test_run_background(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        await view.run_background(["sh", "-c", "echo up; sleep 30"], {}, "bg.log")
        async with asyncio.timeout(10):
            while True:
                with contextlib.suppress(SandboxError):
                    if (await view.read("bg.log")).strip() == b"up":
                        break
                await asyncio.sleep(0.1)


async def test_user_switching_fails_cleanly_for_unknown_user(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        result = await view.with_user("no-such-user-vf").run(["id"], {})
        assert result.exit_code == 126 and "no user" in result.stderr


# ---- files ----


async def test_files(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        data = bytes(range(256)) * 64
        await view.write("vf-check/nested/data.bin", data)
        assert (Path(config.workdir) / "vf-check/nested/data.bin").read_bytes() == data
        assert await view.read("vf-check/nested/data.bin") == data
        assert await view.read("vf-check/nested/data.bin", max_bytes=len(data)) == data
        with pytest.raises(SandboxError):
            await view.read("vf-check/nested/data.bin", max_bytes=10)
        await view.write("empty", b"")
        assert await view.read("empty", max_bytes=5) == b""
        assert await view.read("empty", max_bytes=0) == b""
        with pytest.raises(SandboxError):
            await view.read("missing.txt")
        with pytest.raises(SandboxError):
            await view.read("missing.txt", max_bytes=10)


async def test_large_write_uses_streamed_endpoint(config: Kosa8Config, monkeypatch) -> None:
    monkeypatch.setattr(verifiers_kosa8.backend, "PLAIN_FILE_BYTES", 1024)
    async with runtime_for(config) as view:
        await view.write("big.bin", b"z" * 5000)
        assert any(call[0] == "files.write_raw" for call in box_of(view).calls)
        assert await view.read("big.bin") == b"z" * 5000


# ---- network ----


async def test_expose_publishes_a_public_preview_once(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        assert view.published_port == 8000
        url = await view.expose(8000)
        assert url == f"https://8000-{view.info.id}.preview.test"
        assert await view.expose(8000) == url
        assert [c for c in box_of(view).calls if c[0] == "previews.create"] == [("previews.create", 8000, True)]


async def test_prepare_execution_applies_and_reopens(config: Kosa8Config) -> None:
    config = config.model_copy(update={"allow": ["pypi.org"]})
    async with runtime_for(config) as view:
        cloud = FakeCloud.instances[-1]
        await view.backend.prepare_execution(["https://tunnel.example.com"])
        await view.backend.prepare_execution(None)
        puts = [c for c in cloud.calls if c[0] == "PUT"]
        assert puts == [
            ("PUT", f"/v1/sandboxes/{view.info.id}/egress", {"internet": False, "allow": ["tunnel.example.com", "pypi.org"]}),
            ("PUT", f"/v1/sandboxes/{view.info.id}/egress", {"internet": True}),
        ]


async def test_prepare_execution_refuses_an_unapplied_policy(config: Kosa8Config) -> None:
    config = config.model_copy(update={"allow": []})
    async with runtime_for(config) as view:
        FakeCloud.instances[-1].egress_applied = False
        with pytest.raises(SandboxError, match="refusing"):
            await view.backend.prepare_execution([])


async def test_unrestricted_runtime_sends_no_policy(config: Kosa8Config) -> None:
    async with runtime_for(config) as view:
        await view.backend.prepare_execution([])
        assert not [c for c in FakeCloud.instances[-1].calls if c[0] == "PUT"]


# ---- concurrency ----


async def test_many_runtimes_share_one_client(config: Kosa8Config) -> None:
    async def one(i: int) -> str:
        async with runtime_for(config) as view:
            return (await view.run(["sh", "-c", f"echo {i}"], {})).stdout.strip()

    results = await asyncio.gather(*(one(i) for i in range(8)))
    assert results == [str(i) for i in range(8)]
    assert len(FakeCloud.instances) == 1 and FakeCloud.instances[0].created == 8
    assert FakeCloud.instances[0].closed
