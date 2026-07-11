# codex-local-monitor

A read-only, localhost-only dashboard for inspecting local Codex activity and health signals.

It summarizes session-file activity, thread counts, Token trends, job status, recent error counts, and the size/freshness of local Codex metadata stores. It uses only Python's standard library.

## Privacy model

- Binds only to `127.0.0.1`; it is not exposed on the network.
- Does not read `auth.json`, `config.toml`, API keys, token files, prompt bodies, or tool-output bodies.
- Does not include thread titles, thread IDs, or working directories in the recent-thread payload.
- Reads metadata from the local `~/.codex` directory, so use it only on a machine whose local metadata you are authorized to inspect.

## Run

```bash
python3 codex_local_monitor.py
```

Then open <http://127.0.0.1:8765>.

Set a different local port if needed:

```bash
CODEX_MONITOR_PORT=8877 python3 codex_local_monitor.py
```

## Compatibility

The dashboard reads Codex's local session index and SQLite metadata. Those internal schemas can change between Codex releases; unavailable files or incompatible queries are treated as empty data rather than errors.

## Validate

```bash
python3 tests/test_thread_privacy.py
```

## License

MIT. See [LICENSE](LICENSE).
