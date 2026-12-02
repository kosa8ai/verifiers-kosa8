# verifiers-kosa8

**[kosa8](https://kosa8.com): Zero Trust cybersecurity infrastructure for AI agents.** Every agent sealed in its own microVM. Every action verified and recorded.

Run [verifiers](https://github.com/PrimeIntellect-ai/verifiers) rollouts in [kosa8 Cloud](https://kosa8.com) microVM sandboxes. `verifiers-kosa8` is a verifiers v1 **runtime plugin**: a `RuntimeBackend` subclass that verifiers loads through `type = "custom"`, so it needs no change to verifiers itself. Each rollout gets its own sealed kosa8 sandbox, which is deleted when the rollout ends.

It passes all 22 tests of verifiers' own runtime conformance suite (`tests/unit/test_runtimes.py`) on verifiers 0.4.1 and 0.4.2.dev142, both on kosa8's Debian `python` template and on `python:3.12-alpine`.

## Install

```bash
pip install verifiers-kosa8
```

```bash
uv add verifiers-kosa8
```

Install it in every process that loads the run config: verifiers imports the backend while it validates the config.

## Configuration

Set `KOSA8_API_KEY` to a kosa8 Cloud API key. Create one at [app.kosa8.com](https://app.kosa8.com), or run `kosa8 login` (the key it saves is used when `KOSA8_API_KEY` is unset).

```bash
export KOSA8_API_KEY=k8c_live_...
```

kosa8 has a free Starter plan, no card needed. Plans are at [kosa8.com/pricing](https://kosa8.com/pricing/).

## Quick start

Select the runtime for an agent in your run config:

```toml
[env.agent.runtime]
type = "custom"
import_path = "verifiers_kosa8.Kosa8Backend"
cpu = 2
memory = 4
```

or on the command line:

```bash
vf-run my-taskset -n 10 -r 4 \
  --env.agent.runtime.type custom \
  --env.agent.runtime.import-path verifiers_kosa8.Kosa8Backend
```

The agent's section name depends on the environment (`agent` here; `golfer` in the `code-golf` example). From Python, pass the config directly:

```python
import verifiers.v1 as vf
from verifiers_kosa8 import Kosa8Config

agent = vf.AgentConfig(model="...", runtime=Kosa8Config(cpu=2, memory=4, ttl_s=1800))
```

### Model calls from a remote runtime

kosa8 sandboxes are remote, like Prime's. The harness inside each sandbox reaches the model through verifiers' interception server on your machine, so verifiers exposes that server through a tunnel. The default `prime` tunnel needs Prime credentials. Without them, bring your own tunnel and tell verifiers its URL. For example, with a Cloudflare quick tunnel:

```bash
cloudflared tunnel --url http://127.0.0.1:18765    # prints https://<name>.trycloudflare.com
```

```toml
[env.interception]
type = "server"

[env.interception.tunnel]
type = "custom"
url = "https://<name>.trycloudflare.com"
port = 18765
```

[`examples/code_golf.toml`](examples/code_golf.toml) is a complete config, and [`examples/scripted_model.py`](examples/scripted_model.py) is a scripted OpenAI-compatible model for trying the runtime without paying for an LLM.

## Options

| Field | Default | Meaning |
| --- | --- | --- |
| `image` | none | OCI image to boot. A task's `image` takes its place. With none, `template` is booted. |
| `template` | `"python"` | kosa8 template used when there is no image (Debian with Python 3.12). |
| `workdir` | task's, else `/app` | Directory commands start in and relative paths resolve against. |
| `cpu`, `memory` | 1 vCPU, 2 GiB | Rounded up to the smallest kosa8 size that holds both: 0.25x0.5, 0.5x1, 1x2, 2x4, 4x8, 8x16 or 16x32 (vCPU x GiB). Task `resources` apply when these are unset. |
| `disk` | kosa8 default | Disk in GiB, a hard limit, rounded up to a whole number from 8 to 200. |
| `region` | kosa8's choice | `us-ash1`, `eu-hel1`, `us` or `eu`. |
| `ttl_s` | `3600` | kosa8 deletes the sandbox this long after it starts, even if your process dies before teardown. `None` turns it off. |
| `labels` | `{}` | Labels stored on each sandbox (up to 14). The runtime adds `verifiers.runtime` and `verifiers.name`. |
| `secrets` | `[]` | Names of kosa8 org secrets the sandbox holds. kosa8 swaps the real value in on the way out, so it never enters the sandbox. |
| `allow`, `block` | open | verifiers network policy for the agent phase (see below). |
| `base_url` | `https://api.kosa8.com` | kosa8 API address (also `KOSA8_CLOUD_URL`). |
| `api_key_env` | `"KOSA8_API_KEY"` | Environment variable that holds the API key. The key is never stored in the config or in traces. |
| `run_dir` | `"/.vf-kosa8"` | Directory in the sandbox for process bookkeeping. |
| `create_timeout_s` | `600` | How long to wait for a new sandbox (the first pull of a large image is slow). |

## What it supports

| verifiers feature | Status |
| --- | --- |
| Task images (`SUPPORTS_TASK_IMAGES`), container-only harnesses, isolated grading | Yes: any OCI image. |
| Task `agent_user` (`SUPPORTS_USER_SWITCHING`) | Yes: `setpriv` (util-linux) or busybox `su`. |
| Tool servers in their own runtime (`SUPPORTS_PORT_EXPOSURE`) | Yes: a public kosa8 preview URL per port, closed with the sandbox. |
| Network policies (`allow` / `block`) | Yes: enforced on the host by the sandbox's kosa8 egress policy. Rules are host names, `*.domain` wildcards, IPv4 addresses or IPv4 CIDRs. Scheme, port and path rules are refused when the config loads, not widened. |
| Hard memory and disk limits (`SUPPORTS_MEMORY_LIMIT`, `SUPPORTS_DISK_LIMIT`) | Yes: each sandbox is a microVM of a fixed size. |
| Confirmed teardown (`SUPPORTS_STOP_CONFIRMATION`) | Yes: `verify_stopped` checks with the API that the sandbox is gone. |
| Compose services (`SUPPORTS_COMPOSE`) | No. |
| Memory snapshots for rollout checkpointing (`SUPPORTS_MEMORY_SNAPSHOTS`) | Not yet: that interface is still changing in verifiers' development builds. A failed rollout retries from the start. |
| GPUs | No. |

## How it works

- **Lifecycle.** `start()` creates one sandbox with your labels and `ttl_s`, and with the network open for setup. `stop()` deletes it, shielded from cancellation, and an `atexit` hook deletes any sandbox a second Ctrl-C left behind. `ttl_s` is the last backstop.
- **Processes.** kosa8 Cloud's buffered exec returns a command's whole output within 90 seconds. On top of it, small POSIX `sh` scripts (no agent in the image) run each process in its own process group, with stdout and stderr in files and stdin from a FIFO. `run` waits for a short command and returns its result in a single request. A longer command is followed with requests that each wait up to 40 seconds, so no command is held to 90 seconds (`ttl_s` still bounds the sandbox). `exec` streams output as it grows and accepts stdin while the process runs. `kill` and `terminate` signal the whole process group. A cancelled `run` kills its command.
- **Files.** `read` and `write` use the kosa8 files API, with byte ranges for `max_bytes` and the streamed endpoint past 8 MiB. When a task sets `agent_user`, file operations run through exec as that user.
- **Network.** `prepare_execution` sets the sandbox's egress policy before the agent starts. It allows the framework's interception route and the policy's hosts, and refuses to continue if kosa8 does not confirm the policy is applied. `prepare_execution(None)` opens the network again for trusted phases.
- **Concurrency.** All runtimes on one event loop share one HTTP connection pool, and every rollout has its own sandbox. The live test below ran 12 rollouts at once.

## Tested

- verifiers' runtime conformance suite: 22 of 22 tests pass on verifiers 0.4.1 and 0.4.2.dev142, on the `python` template and on `python:3.12-alpine`.
- A live `vf-run` of the `code-golf` example on kosa8 Cloud with a scripted model: 30 rollouts (6 open, then 24 with `allow = []` and 12 at a time), all with reward 1.0, and no sandbox left afterwards.
- A 100-second command with 2 MB of output, and `agent_user` on Alpine.

## Check it yourself

verifiers' conformance suite runs against any runtime config:

```bash
git clone https://github.com/PrimeIntellect-ai/verifiers && cd verifiers
uv sync && uv pip install verifiers-kosa8
uv run pytest tests/unit/test_runtimes.py --runtime \
  '{"type": "custom", "import_path": "verifiers_kosa8.Kosa8Backend", "ttl_s": 600}'
```

## Development

```bash
uv sync
uv run pytest        # unit tests: a fake kosa8 Cloud that runs the real sh scripts locally
uv run ruff check . && uv run ruff format --check .
```

## License

MIT. See [LICENSE](LICENSE) and [NOTICE](NOTICE). verifiers is a project of Prime Intellect. This package is made by kosa8 and is not affiliated with or endorsed by Prime Intellect.
