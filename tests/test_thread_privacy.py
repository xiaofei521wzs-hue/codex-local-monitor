from __future__ import annotations

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("codex_local_monitor", ROOT / "codex_local_monitor.py")
monitor = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(monitor)


def test_recent_thread_payload_hides_identifying_metadata() -> None:
    row = {
        "id": "private-thread-id",
        "title": "Confidential customer work",
        "cwd": "/Users/example/private-project",
        "source": "codex",
        "model_provider": "example",
        "tokens_used": 100,
        "archived": 0,
        "updated_ms": 0,
    }

    def fake_rows(_path, query, _params=()):
        return [row] if "select source, model_provider" in query else []

    monitor.sqlite_rows = fake_rows
    thread = monitor.state_summary()["recent_threads"][0]
    assert "title" not in thread
    assert "cwd" not in thread
    assert thread["tokens_used"] == 100


if __name__ == "__main__":
    test_recent_thread_payload_hides_identifying_metadata()
    print("thread privacy test passed")
