#!/usr/bin/env python3
"""Read-only local Codex status dashboard.

The server only reads a small allowlist of Codex metadata files. It does not
read auth.json, config.toml, prompt bodies, or OpenAI credentials.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

CODEX_DIR = Path.home() / ".codex"
WORKSPACE_DIR = Path.home() / "Documents" / "Codex"
SESSION_INDEX = CODEX_DIR / "session_index.jsonl"
SESSIONS_DIR = CODEX_DIR / "sessions"
ARCHIVED_SESSIONS_DIR = CODEX_DIR / "archived_sessions"
STATE_DB = CODEX_DIR / "state_5.sqlite"
LOGS_DB = CODEX_DIR / "logs_2.sqlite"

ERROR_KEYWORDS = ("error", "failed", "exception", "traceback", "abort", "timeout", "permission denied")
SAFE_RECENT_LIMIT = 12


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_from_ms(value: int | None) -> str:
    if not value:
        return ""
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def human_size(size: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def safe_stat(path: Path) -> dict:
    try:
        stat = path.stat()
        return {
            "exists": True,
            "size": stat.st_size,
            "size_human": human_size(stat.st_size),
            "modified_ms": int(stat.st_mtime * 1000),
            "modified": iso_from_ms(int(stat.st_mtime * 1000)),
        }
    except OSError:
        return {"exists": False, "size": 0, "size_human": "0 B", "modified_ms": 0, "modified": ""}


def count_files(root: Path, suffix: str | None = None) -> int:
    if not root.exists():
        return 0
    total = 0
    for path in root.rglob("*"):
        if path.is_file() and (suffix is None or path.name.endswith(suffix)):
            total += 1
    return total


def list_recent_files(root: Path, suffix: str | None = None, limit: int = SAFE_RECENT_LIMIT) -> list[dict]:
    if not root.exists():
        return []
    items = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if suffix is not None and not path.name.endswith(suffix):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        rel = str(path.relative_to(CODEX_DIR)) if path.is_relative_to(CODEX_DIR) else path.name
        items.append(
            {
                "path": rel,
                "name": path.name,
                "size": stat.st_size,
                "size_human": human_size(stat.st_size),
                "modified_ms": int(stat.st_mtime * 1000),
                "modified": iso_from_ms(int(stat.st_mtime * 1000)),
            }
        )
    items.sort(key=lambda item: item["modified_ms"], reverse=True)
    return items[:limit]


def read_session_index(limit: int = SAFE_RECENT_LIMIT) -> dict:
    records = []
    seen_ids = set()
    if SESSION_INDEX.exists():
        try:
            lines = SESSION_INDEX.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            thread_id = str(row.get("id", ""))
            if not thread_id or thread_id in seen_ids:
                continue
            seen_ids.add(thread_id)
            records.append(
                {
                    "id": thread_id,
                    "thread_name": str(row.get("thread_name", ""))[:80],
                    "updated_at": str(row.get("updated_at", "")),
                }
            )
            if len(records) >= limit:
                break
    return {"count_unique_recent": len(records), "recent": records}


def sqlite_rows(path: Path, query: str, params: tuple = ()) -> list[sqlite3.Row]:
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def state_summary() -> dict:
    summary = {
        "threads_total": 0,
        "threads_active": 0,
        "tokens_total": 0,
        "tokens_24h": 0,
        "tokens_7d": 0,
        "recent_threads": [],
        "jobs_by_status": [],
        "job_items_by_status": [],
    }
    rows = sqlite_rows(
        STATE_DB,
        "select count(*) c, coalesce(sum(tokens_used), 0) tokens from threads",
    )
    if rows:
        summary["threads_total"] = int(rows[0]["c"])
        summary["tokens_total"] = int(rows[0]["tokens"])
    now_seconds = int(time.time())
    for key, seconds in (("tokens_24h", 86400), ("tokens_7d", 7 * 86400)):
        rows = sqlite_rows(
            STATE_DB,
            "select coalesce(sum(tokens_used), 0) tokens from threads where updated_at >= ?",
            (now_seconds - seconds,),
        )
        if rows:
            summary[key] = int(rows[0]["tokens"] or 0)
    rows = sqlite_rows(STATE_DB, "select count(*) c from threads where archived = 0")
    if rows:
        summary["threads_active"] = int(rows[0]["c"])
    rows = sqlite_rows(
        STATE_DB,
        """
        select source, model_provider, tokens_used, archived,
               coalesce(updated_at_ms, updated_at * 1000) updated_ms
        from threads
        order by coalesce(updated_at_ms, updated_at * 1000) desc
        limit 10
        """,
    )
    for row in rows:
        summary["recent_threads"].append(
            {
                "source": row["source"],
                "model_provider": row["model_provider"],
                "tokens_used": int(row["tokens_used"] or 0),
                "archived": bool(row["archived"]),
                "updated": iso_from_ms(int(row["updated_ms"] or 0)),
            }
        )
    rows = sqlite_rows(STATE_DB, "select status, count(*) c from agent_jobs group by status order by c desc")
    summary["jobs_by_status"] = [{"status": row["status"], "count": int(row["c"])} for row in rows]
    rows = sqlite_rows(STATE_DB, "select status, count(*) c from agent_job_items group by status order by c desc")
    summary["job_items_by_status"] = [{"status": row["status"], "count": int(row["c"])} for row in rows]
    return summary


def logs_summary() -> dict:
    summary = {"by_level": [], "recent_error_count": 0, "recent_targets": []}
    one_day_ago = int(time.time()) - 86400
    rows = sqlite_rows(LOGS_DB, "select level, count(*) c from logs where ts >= ? group by level order by c desc", (one_day_ago,))
    summary["by_level"] = [{"level": row["level"], "count": int(row["c"])} for row in rows]
    rows = sqlite_rows(
        LOGS_DB,
        """
        select count(*) c from logs
        where ts >= ?
          and (
            lower(level) like '%error%'
            or lower(coalesce(feedback_log_body, '')) like '%error%'
            or lower(coalesce(feedback_log_body, '')) like '%failed%'
            or lower(coalesce(feedback_log_body, '')) like '%exception%'
            or lower(coalesce(feedback_log_body, '')) like '%timeout%'
          )
        """,
        (one_day_ago,),
    )
    if rows:
        summary["recent_error_count"] = int(rows[0]["c"])
    rows = sqlite_rows(
        LOGS_DB,
        """
        select target, level, count(*) c, max(ts) latest
        from logs
        where ts >= ?
        group by target, level
        order by latest desc
        limit 10
        """,
        (one_day_ago,),
    )
    for row in rows:
        summary["recent_targets"].append(
            {
                "target": (row["target"] or "")[:100],
                "level": row["level"],
                "count": int(row["c"]),
                "latest": iso_from_ms(int(row["latest"]) * 1000 if row["latest"] else 0),
            }
        )
    return summary


def compact_path(path: str) -> str:
    home = str(Path.home())
    if path.startswith(home):
        return "~" + path[len(home) :]
    return path


def directory_size_shallow(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for path in root.iterdir():
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def build_status() -> dict:
    recent_session_files = list_recent_files(SESSIONS_DIR, ".jsonl", SAFE_RECENT_LIMIT)
    current_ms = now_ms()
    likely_active = [
        item for item in recent_session_files if current_ms - int(item["modified_ms"]) <= 15 * 60 * 1000
    ]
    return {
        "generated_at": iso_from_ms(current_ms),
        "privacy": {
            "mode": "read-only local metadata",
            "skipped": ["auth.json", "config.toml", "prompt bodies", "tool output bodies", "API keys", "tokens"],
        },
        "paths": {
            "codex_dir": str(CODEX_DIR),
            "workspace_dir": str(WORKSPACE_DIR),
        },
        "files": {
            "session_index": safe_stat(SESSION_INDEX),
            "state_db": safe_stat(STATE_DB),
            "logs_db": safe_stat(LOGS_DB),
            "memories_db": safe_stat(CODEX_DIR / "memories_1.sqlite"),
            "goals_db": safe_stat(CODEX_DIR / "goals_1.sqlite"),
            "models_cache": safe_stat(CODEX_DIR / "models_cache.json"),
        },
        "counts": {
            "session_files": count_files(SESSIONS_DIR, ".jsonl"),
            "archived_session_files": count_files(ARCHIVED_SESSIONS_DIR, ".jsonl"),
            "skills": len([p for p in (CODEX_DIR / "skills").iterdir() if p.is_dir()]) if (CODEX_DIR / "skills").exists() else 0,
            "generated_image_folders": len([p for p in (CODEX_DIR / "generated_images").iterdir() if p.is_dir()]) if (CODEX_DIR / "generated_images").exists() else 0,
            "codex_root_file_bytes": directory_size_shallow(CODEX_DIR),
        },
        "activity": {
            "likely_active_session_files": likely_active,
            "recent_session_files": recent_session_files,
            "session_index": read_session_index(),
        },
        "state": state_summary(),
        "logs": logs_summary(),
    }


INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Codex 本地监控</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f6f7f9;
      --panel: #ffffff;
      --text: #18202a;
      --muted: #687386;
      --line: #d9dee7;
      --accent: #146c5c;
      --warn: #ad5f00;
      --bad: #a33434;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #111418;
        --panel: #181d23;
        --text: #eef2f6;
        --muted: #a6b0bf;
        --line: #2b333d;
        --accent: #5bd0b6;
        --warn: #f0b15e;
        --bad: #ff8b8b;
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    header, main { max-width: 1180px; margin: 0 auto; padding: 22px; }
    header { display: flex; justify-content: space-between; gap: 16px; align-items: flex-end; }
    h1 { margin: 0 0 6px; font-size: 28px; letter-spacing: 0; }
    h2 { margin: 0 0 14px; font-size: 17px; letter-spacing: 0; }
    p { margin: 0; color: var(--muted); line-height: 1.5; }
    button {
      border: 1px solid var(--line);
      background: var(--panel);
      color: var(--text);
      padding: 9px 13px;
      border-radius: 7px;
      cursor: pointer;
      font-size: 14px;
    }
    .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; }
    .two { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-top: 14px; }
    section, .metric {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 16px;
    }
    .metric .value { font-size: 28px; font-weight: 700; margin-bottom: 4px; }
    .metric .label { color: var(--muted); font-size: 13px; }
    .ok { color: var(--accent); }
    .warn { color: var(--warn); }
    .bad { color: var(--bad); }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; border-bottom: 1px solid var(--line); padding: 9px 6px; vertical-align: top; }
    th { color: var(--muted); font-weight: 600; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
    .pill {
      display: inline-block;
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 2px 8px;
      font-size: 12px;
      color: var(--muted);
    }
    .stack { display: flex; flex-direction: column; gap: 14px; }
    .small { font-size: 12px; color: var(--muted); }
    .budget {
      display: grid;
      grid-template-columns: 1fr 1fr 1fr;
      gap: 12px;
      align-items: end;
    }
    label { display: block; color: var(--muted); font-size: 12px; margin-bottom: 5px; }
    input {
      width: 100%;
      border: 1px solid var(--line);
      background: var(--panel);
      color: var(--text);
      border-radius: 7px;
      padding: 9px 10px;
      font-size: 14px;
    }
    @media (max-width: 900px) {
      .grid, .two { grid-template-columns: 1fr; }
      header { display: block; }
      button { margin-top: 14px; }
    }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Codex 本地监控</h1>
      <p>只读读取本机 Codex 元数据，不读取账号凭据、配置密钥或提示词正文。</p>
    </div>
    <button onclick="loadStatus()">刷新</button>
  </header>
  <main class="stack">
    <div class="grid" id="metrics"></div>
    <section>
      <h2>Token 用量</h2>
      <div class="budget">
        <div>
          <label for="tokenBudget">本周期总额度（可手填）</label>
          <input id="tokenBudget" inputmode="numeric" placeholder="例如 20000000">
        </div>
        <div>
          <label for="tokenUsedOverride">本周期已用（留空则用本机 7 日统计）</label>
          <input id="tokenUsedOverride" inputmode="numeric" placeholder="自动读取">
        </div>
        <div>
          <button onclick="saveBudget()">保存并计算</button>
        </div>
      </div>
      <div class="grid" id="tokenMetrics" style="margin-top:14px"></div>
      <p class="small" style="margin-top:10px">说明：已用 token 来自本机 Codex 线程数据库；官方账号剩余额度没有可靠本地字段时，需要手填总额度或已用量。</p>
    </section>
    <div class="two">
      <section>
        <h2>最近线程</h2>
        <div id="threads"></div>
      </section>
      <section>
        <h2>最近会话文件</h2>
        <div id="sessions"></div>
      </section>
    </div>
    <div class="two">
      <section>
        <h2>日志概览</h2>
        <div id="logs"></div>
      </section>
      <section>
        <h2>文件状态</h2>
        <div id="files"></div>
      </section>
    </div>
    <section>
      <h2>隐私边界</h2>
      <p id="privacy"></p>
    </section>
  </main>
  <script>
    function esc(value) {
      return String(value ?? "").replace(/[&<>"']/g, s => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[s]));
    }
    function metric(label, value, cls = "") {
      return `<div class="metric"><div class="value ${cls}">${esc(value)}</div><div class="label">${esc(label)}</div></div>`;
    }
    function fmtNum(value) {
      const n = Number(value || 0);
      return Number.isFinite(n) ? n.toLocaleString() : '0';
    }
    function loadBudgetInputs() {
      document.getElementById('tokenBudget').value = localStorage.getItem('codexMonitorTokenBudget') || '';
      document.getElementById('tokenUsedOverride').value = localStorage.getItem('codexMonitorTokenUsedOverride') || '';
    }
    function saveBudget() {
      localStorage.setItem('codexMonitorTokenBudget', document.getElementById('tokenBudget').value.trim());
      localStorage.setItem('codexMonitorTokenUsedOverride', document.getElementById('tokenUsedOverride').value.trim());
      if (window.lastStatus) render(window.lastStatus);
    }
    function renderTokenMetrics(data) {
      const budget = Number(localStorage.getItem('codexMonitorTokenBudget') || 0);
      const override = Number(localStorage.getItem('codexMonitorTokenUsedOverride') || 0);
      const used = override > 0 ? override : Number(data.state.tokens_7d || 0);
      const remaining = budget > 0 ? Math.max(0, budget - used) : null;
      const pct = budget > 0 ? Math.min(100, Math.round((used / budget) * 100)) + '%' : '未设置';
      document.getElementById('tokenMetrics').innerHTML = [
        metric('本机累计 token', fmtNum(data.state.tokens_total)),
        metric('近 24 小时 token', fmtNum(data.state.tokens_24h)),
        metric('近 7 天 token', fmtNum(data.state.tokens_7d)),
        metric('本周期剩余 token', remaining === null ? '未设置' : fmtNum(remaining), remaining !== null && remaining < budget * 0.15 ? 'warn' : 'ok'),
        metric('本周期使用比例', pct, budget > 0 && used > budget * 0.85 ? 'warn' : ''),
        metric('计算口径', override > 0 ? '手填已用' : '本机 7 日')
      ].join('');
    }
    function table(rows, columns) {
      if (!rows || rows.length === 0) return '<p>暂无数据</p>';
      return `<table><thead><tr>${columns.map(c => `<th>${esc(c.label)}</th>`).join("")}</tr></thead><tbody>` +
        rows.map(row => `<tr>${columns.map(c => `<td>${c.render ? c.render(row) : esc(row[c.key])}</td>`).join("")}</tr>`).join("") +
        `</tbody></table>`;
    }
    async function loadStatus() {
      const res = await fetch('/api/status', { cache: 'no-store' });
      const data = await res.json();
      window.lastStatus = data;
      render(data);
    }
    function render(data) {
      const active = data.activity.likely_active_session_files.length;
      document.getElementById('metrics').innerHTML = [
        metric('15 分钟内有写入的会话文件', active, active ? 'ok' : ''),
        metric('非归档线程', data.state.threads_active),
        metric('累计线程', data.state.threads_total),
        metric('24 小时错误/失败日志计数', data.logs.recent_error_count, data.logs.recent_error_count ? 'warn' : 'ok'),
        metric('会话文件', data.counts.session_files),
        metric('归档会话文件', data.counts.archived_session_files),
        metric('本机 Skills', data.counts.skills),
        metric('状态库大小', data.files.state_db.size_human)
      ].join('');
      document.getElementById('threads').innerHTML = table(data.state.recent_threads, [
        { label: '来源', key: 'source' },
        { label: '模型', key: 'model_provider' },
        { label: '更新时间', key: 'updated' },
        { label: 'Token', key: 'tokens_used' },
        { label: '状态', render: r => r.archived ? '<span class="pill">archived</span>' : '<span class="pill">active</span>' }
      ]);
      document.getElementById('sessions').innerHTML = table(data.activity.recent_session_files, [
        { label: '文件', render: r => `<code>${esc(r.path)}</code>` },
        { label: '修改时间', key: 'modified' },
        { label: '大小', key: 'size_human' }
      ]);
      const logRows = data.logs.recent_targets.concat(data.logs.by_level.map(x => ({
        target: 'level summary',
        level: x.level,
        count: x.count,
        latest: ''
      })));
      document.getElementById('logs').innerHTML = table(logRows, [
        { label: '来源', key: 'target' },
        { label: '级别', key: 'level' },
        { label: '数量', key: 'count' },
        { label: '最近', key: 'latest' }
      ]);
      const files = Object.entries(data.files).map(([name, stat]) => ({ name, ...stat }));
      document.getElementById('files').innerHTML = table(files, [
        { label: '项目', key: 'name' },
        { label: '存在', render: r => r.exists ? '<span class="ok">yes</span>' : '<span class="bad">no</span>' },
        { label: '大小', key: 'size_human' },
        { label: '修改时间', key: 'modified' }
      ]);
      document.getElementById('privacy').innerHTML =
        `模式：${esc(data.privacy.mode)}。跳过：${data.privacy.skipped.map(esc).join('、')}。最后刷新：${esc(data.generated_at)}。`;
      renderTokenMetrics(data);
    }
    loadBudgetInputs();
    loadStatus();
    setInterval(loadStatus, 15000);
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(INDEX_HTML.encode("utf-8"))
            return
        if path == "/api/status":
            payload = json.dumps(build_status(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("[%s] %s\n" % (datetime.now().isoformat(timespec="seconds"), fmt % args))


def main() -> int:
    host = "127.0.0.1"
    port = int(os.environ.get("CODEX_MONITOR_PORT", "8765"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Codex local monitor: http://{host}:{port}", flush=True)
    print("Read-only mode. Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
