# Changelog

## 0.1.0

- First version: `Kosa8Backend`, a verifiers v1 `RuntimeBackend` plugin (`type = "custom"`, `import_path = "verifiers_kosa8.Kosa8Backend"`) that runs each rollout in its own kosa8 Cloud microVM sandbox, with `Kosa8Config` for its settings.
- Declares task images, user switching, port exposure, network policies, hard memory and disk limits, and confirmed teardown. Passes verifiers' runtime conformance suite (22/22) on verifiers 0.4.1 and 0.4.2.dev142.
- Processes run over kosa8 buffered exec through small POSIX `sh` scripts: one request for a short command, no 90 s limit, stdin while running, streamed output, process-group signals.
- Files through the kosa8 files API; ports through public kosa8 previews; network policies through the sandbox's host-enforced egress policy.
