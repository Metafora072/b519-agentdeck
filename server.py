#!/usr/bin/env python3
"""
AgentDeck — Zero-intrusion, leak-free real-time Web UI for CLI Coding Agents
(Claude Code, Antigravity / Gemini CLI, OpenAI Codex CLI).
- Pure Python 3 stdlib (zero third-party deps).
- Strictly read-only on agent JSONL / SQLite transcripts (byte-offset tailing, no locking).
- SQLite index stores compact text/metadata + byte offsets; bulky tool results,
  thinking blocks, and images are lazy-loaded on demand via seek().
- Bounded SSE subscriber pool with heartbeat & socket timeouts (no FD/thread leaks).
"""

from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import http.cookies
import json
import mimetypes
import os
import queue
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from adapters import (
    BaseAgentAdapter,
    ClaudeAdapter,
    TmuxPaneInfo,
    build_default_adapters,
    detect_agy_run_state,
    detect_codex_run_state,
    find_cli_binary,
    list_all_tmux_panes,
    parse_agy_permission_prompt,
    parse_agy_prompt_box,
    parse_codex_permission_prompt,
    parse_codex_prompt_box,
    sanitize_session_id,
)

# ----------------------------- Configuration -----------------------------

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
APP_VERSION = (
    (APP_DIR / "VERSION").read_text(encoding="utf-8", errors="replace").strip()
    if (APP_DIR / "VERSION").is_file()
    else "1.0.0"
)

CONFIG_DIR = Path(
    os.environ.get("AGENTDECK_CONFIG_DIR", str(Path.home() / ".config" / "agentdeck"))
).expanduser()
DATA_DIR = Path(
    os.environ.get("AGENTDECK_DATA_DIR", str(Path.home() / ".cache" / "agentdeck"))
).expanduser()

HOST = os.environ.get("VIEWER_HOST", "127.0.0.1")
PORT = int(os.environ.get("VIEWER_PORT", "3718"))
SESSION_JSONL_RAW = os.environ.get("SESSION_JSONL", "").strip()
SESSION_JSONL = Path(SESSION_JSONL_RAW).expanduser() if SESSION_JSONL_RAW else None
SESSION_TITLE = os.environ.get("SESSION_TITLE", "").strip()
TMUX_TARGET = os.environ.get("TMUX_TARGET", "").strip()
DB_PATH = Path(os.environ.get("DB_PATH", str(DATA_DIR / "cache.db"))).expanduser()
PASSCODE_FILE = Path(
    os.environ.get("PASSCODE_FILE", str(CONFIG_DIR / "passcode"))
).expanduser()
AGENT_SESSIONS_DIR_RAW = os.environ.get("AGENT_SESSIONS_DIR", "").strip()
AGENT_SESSIONS_DIR = Path(AGENT_SESSIONS_DIR_RAW).expanduser() if AGENT_SESSIONS_DIR_RAW else Path("/nonexistent")
SESSIONS_CONFIG_FILE = Path(
    os.environ.get("SESSIONS_CONFIG_FILE", str(CONFIG_DIR / "sessions.json"))
).expanduser()
SESSIONS_CACHE_DIR = DATA_DIR / "sessions_cache"
STATUSLINE_DIR = Path(
    os.environ.get("AGENTDECK_STATE_DIR", str(DATA_DIR / "statusline"))
).expanduser()
HEARTBEAT_PREFIX = os.environ.get("AGENTDECK_HEARTBEAT_PREFIX", "").strip()
ALLOWED_EMAILS: set[str] = {
    e.strip().lower()
    for e in os.environ.get("AGENTDECK_ALLOWED_EMAILS", "").split(",")
    if e.strip()
}
PRESET_DIRS_RAW = os.environ.get("AGENTDECK_PRESET_DIRS", "").strip()

DISCOVERY_TTL = float(os.environ.get("DISCOVERY_TTL", "2.5"))
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "0.5"))
MAX_SESSIONS = max(2, min(int(os.environ.get("MAX_SESSIONS", "6")), 16))
VIEWER_MEM_LIMIT_MB = max(256, int(os.environ.get("VIEWER_MEM_LIMIT_MB", "1024")))
VALID_TMUX_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
SERVICE_NAME = os.environ.get("AGENTDECK_SERVICE_NAME", "agentdeck.service").strip()
TUNNEL_SERVICE_NAME = os.environ.get("AGENTDECK_TUNNEL_SERVICE", "agentdeck-tunnel.service").strip()

SCHEMA_VERSION = "6"
MAX_SSE_CLIENTS = 20
MAX_DETAIL_CHARS = 160_000
TMUX_CACHE_TTL = 0.8
COOKIE_NAME = "agentdeck_auth"

UPLOAD_DIR = Path(
    os.environ.get("VIEWER_UPLOAD_DIR", f"/tmp/agentdeck-uploads-{os.getuid()}")
)


def get_preset_dirs() -> list[dict[str, str]]:
    home = Path.home().resolve()
    raw_list: list[str] = [str(home)]
    if PRESET_DIRS_RAW:
        for seg in PRESET_DIRS_RAW.split(":"):
            s = seg.strip()
            if s and s not in raw_list:
                raw_list.append(s)
    if "/tmp" not in raw_list:
        raw_list.append("/tmp")
    out: list[dict[str, str]] = []
    for raw in raw_list:
        try:
            p = Path(raw).expanduser().resolve()
            if not p.is_dir():
                continue
            ps = str(p)
            h = str(home)
            lbl = "~" if ps == h else ("~" + ps[len(h) :] if ps.startswith(h + "/") else ps)
            out.append({"path": ps, "label": lbl})
        except Exception:
            continue
    return out
MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB per file
MAX_UPLOAD_FILES = 50
UPLOAD_TTL_SEC = 24 * 3600
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
ALLOWED_FILE_EXTS = IMAGE_EXTS | {
    ".pdf", ".txt", ".md", ".tex", ".bib", ".csv", ".tsv",
    ".json", ".yaml", ".yml", ".py", ".sh", ".log", ".docx", ".xlsx",
}


def detect_image_ext(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    return None


def prune_upload_dir() -> None:
    try:
        if not UPLOAD_DIR.is_dir():
            return
        now = time.time()
        entries: list[tuple[float, Path]] = []
        for p in UPLOAD_DIR.iterdir():
            if not p.is_file():
                continue
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if now - mt > UPLOAD_TTL_SEC:
                try:
                    p.unlink()
                except OSError:
                    pass
            else:
                entries.append((mt, p))
        if len(entries) > MAX_UPLOAD_FILES:
            entries.sort(key=lambda x: x[0])
            for _, old_p in entries[: len(entries) - MAX_UPLOAD_FILES]:
                try:
                    old_p.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def save_uploaded_file(raw: bytes, orig_name: str, content_type: str = "") -> dict[str, Any]:
    if not raw:
        raise ValueError("上传文件为空")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError(f"文件过大（上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB）")

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(UPLOAD_DIR, 0o700)
    except OSError:
        pass
    prune_upload_dir()

    clean_orig = Path(orig_name or "upload").name
    orig_ext = Path(clean_orig).suffix.lower()
    img_ext = detect_image_ext(raw)
    if img_ext:
        ext = img_ext
        is_image = True
    elif orig_ext in ALLOWED_FILE_EXTS and orig_ext not in IMAGE_EXTS:
        ext = orig_ext
        is_image = False
    elif (content_type or "").lower().startswith("image/"):
        raise ValueError("图片格式不受支持或文件已损坏（仅支持 PNG / JPG / GIF / WebP）")
    else:
        raise ValueError(f"暂不支持该文件格式：{orig_ext or '未知'}")

    ts_tag = time.strftime("%Y%m%d_%H%M%S")
    rand_hex = hashlib.sha256(os.urandom(16)).hexdigest()[:8]
    if is_image:
        saved_name = f"img_{ts_tag}_{rand_hex}{ext}"
    else:
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(clean_orig).stem).strip("._-")[:36] or "file"
        saved_name = f"file_{ts_tag}_{rand_hex}_{stem}{ext}"

    dest = (UPLOAD_DIR / saved_name).resolve()
    if not dest.is_relative_to(UPLOAD_DIR.resolve()):
        raise ValueError("非法文件路径")
    dest.write_bytes(raw)
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass

    return {
        "ok": True,
        "path": str(dest),
        "name": clean_orig,
        "saved_name": saved_name,
        "is_image": is_image,
        "size": len(raw),
    }


def validate_upload_paths(paths: list[Any]) -> list[str]:
    if not paths:
        return []
    root = UPLOAD_DIR.resolve()
    valid: list[str] = []
    for raw_p in paths[:8]:
        if not isinstance(raw_p, str) or not raw_p.strip():
            continue
        p = Path(raw_p.strip()).resolve()
        if not p.is_relative_to(root) or not p.is_file():
            raise ValueError(f"附件文件不存在或已过期：{Path(raw_p).name}")
        valid.append(str(p))
    return valid


# ----------------------------- Auth Helpers ------------------------------


def load_passcode() -> str:
    try:
        if PASSCODE_FILE.is_file():
            return PASSCODE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def make_auth_token(passcode: str) -> str:
    return hmac.new(
        passcode.encode("utf-8"), b"agentdeck-session-v1", hashlib.sha256
    ).hexdigest()


REQUIRE_CF_ACCESS = os.environ.get("AGENTDECK_REQUIRE_CF_ACCESS", "0").strip() in ("1", "true", "yes")


def check_cf_email_policy(headers: Any) -> tuple[bool, str, str]:
    """Verify optional AGENTDECK_ALLOWED_EMAILS / AGENTDECK_REQUIRE_CF_ACCESS when behind Cloudflare."""
    via_cf = bool(headers.get("Cf-Connecting-Ip") or headers.get("Cf-Ray"))
    cf_email = (headers.get("Cf-Access-Authenticated-User-Email") or "").strip().lower()
    if ALLOWED_EMAILS and via_cf:
        if not cf_email or cf_email not in ALLOWED_EMAILS:
            return False, cf_email, "当前账号不在本实例允许访问的邮箱白名单中"
    if REQUIRE_CF_ACCESS and via_cf and not cf_email:
        return False, cf_email, "未检测到 Cloudflare Access 登录态，已拒绝访问"
    return True, cf_email, ""


def is_authenticated(headers: Any) -> bool:
    passcode = load_passcode()
    if not passcode:
        return True
    expected = make_auth_token(passcode)

    auth_hdr = headers.get("Authorization", "")
    if auth_hdr.startswith("Bearer "):
        tok = auth_hdr[7:].strip()
        if hmac.compare_digest(tok, passcode) or hmac.compare_digest(tok, expected):
            return True

    cookie_hdr = headers.get("Cookie", "")
    if cookie_hdr:
        c = http.cookies.SimpleCookie()
        try:
            c.load(cookie_hdr)
        except http.cookies.CookieError:
            return False
        morsel = c.get(COOKIE_NAME)
        if morsel and hmac.compare_digest(morsel.value, expected):
            return True
    return False


# ----------------------------- Tool Summary ------------------------------


def compact_str(s: str, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    if len(s) > limit:
        return s[: limit - 1] + "…"
    return s


def summarize_tool_use(name: str, inp: Any) -> str:
    if not isinstance(inp, dict):
        return compact_str(str(inp), 100)
    if name == "Bash":
        desc = inp.get("description")
        cmd = inp.get("command", "")
        if desc and cmd:
            return f"{compact_str(str(desc), 50)} · {compact_str(str(cmd), 70)}"
        return compact_str(str(cmd or desc), 110)
    if name == "run_command":
        desc = inp.get("toolSummary") or ""
        cmd = inp.get("CommandLine") or inp.get("command") or ""
        if desc and cmd:
            return f"{compact_str(str(desc), 50)} · {compact_str(str(cmd), 70)}"
        return compact_str(str(cmd or desc), 110)
    if name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "read_file", "write_file", "edit_file"):
        fp = str(inp.get("file_path") or inp.get("notebook_path") or inp.get("Path") or inp.get("path") or "")
        home_pref = str(Path.home()) + "/"
        if fp.startswith(home_pref):
            fp = "~/" + fp[len(home_pref) :]
        return compact_str(fp, 110)
    if name in ("Grep", "Glob", "grep_search", "find_by_name"):
        pat = inp.get("pattern") or inp.get("Query") or inp.get("Pattern") or ""
        path = str(inp.get("path") or inp.get("SearchPath") or inp.get("SearchDirectory") or "")
        home_pref = str(Path.home()) + "/"
        if path.startswith(home_pref):
            path = "~/" + path[len(home_pref) :]
        return compact_str(f"{pat} {path}".strip(), 110)
    if name in ("shell", "shell_command", "exec_command"):
        cmd = inp.get("command") or inp.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        return compact_str(str(cmd), 110)
    if name in ("Agent", "Task", "invoke_subagent"):
        return compact_str(str(inp.get("description") or inp.get("Role") or inp.get("prompt") or inp.get("Prompt") or ""), 110)
    if name in ("WebSearch", "WebFetch", "search_web"):
        return compact_str(str(inp.get("query") or inp.get("url") or ""), 110)
    if name in ("CronCreate", "ScheduleWakeup"):
        return compact_str(str(inp.get("prompt") or inp.get("reason") or ""), 110)
    # Generic fallback
    for k in ("path", "file_path", "command", "query", "url", "description", "prompt", "pattern"):
        if k in inp and inp[k]:
            return compact_str(f"{k}={inp[k]}", 110)
    return compact_str(json.dumps(inp, ensure_ascii=False), 100)


def extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
                elif item.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(json.dumps(item, ensure_ascii=False)[:500])
            else:
                parts.append(str(item))
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


# ----------------------------- SSE Broker --------------------------------


class SSEBroker:
    def __init__(self, max_clients: int = MAX_SSE_CLIENTS) -> None:
        self._lock = threading.Lock()
        self._clients: collections.OrderedDict[int, queue.Queue[str]] = collections.OrderedDict()
        self._next_id = 1
        self._max_clients = max_clients

    def subscribe(self) -> tuple[int, queue.Queue[str]]:
        q: queue.Queue[str] = queue.Queue(maxsize=16)
        with self._lock:
            cid = self._next_id
            self._next_id += 1
            while len(self._clients) >= self._max_clients:
                _, old_q = self._clients.popitem(last=False)
                try:
                    old_q.put_nowait("__CLOSE__")
                except queue.Full:
                    pass
            self._clients[cid] = q
        return cid, q

    def unsubscribe(self, cid: int) -> None:
        with self._lock:
            self._clients.pop(cid, None)

    def close_all(self) -> None:
        with self._lock:
            queues = list(self._clients.values())
            self._clients.clear()
        for q in queues:
            try:
                q.put_nowait("__CLOSE__")
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait("__CLOSE__")
                except Exception:
                    pass

    def broadcast(self, event_name: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self._lock:
            dead: list[int] = []
            for cid, q in self._clients.items():
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    # Drop oldest and retry; if still full mark dead
                    try:
                        q.get_nowait()
                        q.put_nowait(msg)
                    except Exception:
                        dead.append(cid)
            for cid in dead:
                self._clients.pop(cid, None)

    def count(self) -> int:
        with self._lock:
            return len(self._clients)


# ----------------------------- Indexer & DB ------------------------------


class TranscriptIndex:
    def __init__(
        self,
        jsonl_path: Path | None,
        db_path: Path,
        broker: SSEBroker,
        *,
        session_id: str = "",
        title: str = SESSION_TITLE,
        tmux_target: str = TMUX_TARGET,
        provider: str = "claude",
        capabilities: dict[str, Any] | None = None,
    ) -> None:
        self.jsonl_path: Path | None = jsonl_path
        self.db_path = db_path
        self.broker = broker
        self.session_id = session_id or sanitize_session_id(title)
        self.title = title
        self.tmux_target = tmux_target
        self.provider = provider
        self.capabilities = capabilities or ClaudeAdapter().capabilities()
        self._write_lock = threading.Lock()
        self._stop_event = threading.Event()

        # Runtime state synced with DB meta
        self.file_inode = 0
        self.file_offset = 0
        self.file_size = 0
        self.last_ts = ""
        self.current_turn_id = 0
        self.current_turn_kind = "human"
        self.newest_event_id = 0
        self.runtime_model = ""
        self.runtime_effort = ""
        self.ctx_used_tokens = 0
        self.ctx_window_tokens = 1_000_000
        self.session_cost_usd = 0.0
        self._pending_queue: list[dict[str, Any]] = []
        self._queue_seq = 0
        self._agy_pending_tool_ids: list[str] = []
        self._external_status: dict[str, Any] = {}

        self._init_db()
        self.sync_once(broadcast=False)
        if self.provider == "codex":
            self._hydrate_codex_status()

    def _apply_codex_rate_limits(self, rl: dict[str, Any]) -> None:
        ext_upd: dict[str, Any] = {}
        for src_k in ("primary", "secondary"):
            w = rl.get(src_k)
            if not isinstance(w, dict) or not isinstance(w.get("used_percent"), (int, float)):
                continue
            up = round(float(w["used_percent"]), 1)
            wm = w.get("window_minutes")
            if isinstance(wm, (int, float)) and wm > 0:
                dst_k = "seven_day" if wm >= 1440 else "five_hour"
            else:
                dst_k = "five_hour" if src_k == "primary" else "seven_day"
            ext_upd[dst_k] = {
                "used_pct": up,
                "remaining_pct": round(max(0.0, 100.0 - up), 1),
                "resets_at": w.get("resets_at") or "",
                "window_minutes": int(wm) if isinstance(wm, (int, float)) and wm > 0 else 0,
            }
        if ext_upd:
            if "five_hour" not in ext_upd:
                self._external_status.pop("five_hour", None)
            if "seven_day" not in ext_upd:
                self._external_status.pop("seven_day", None)
            self._external_status.update(ext_upd)

    def _hydrate_codex_status(self) -> None:
        """Read tail of Codex rollout JSONL so model/ctx/quota are populated even on cached restart."""
        if not self.jsonl_path or not self.jsonl_path.is_file():
            return
        try:
            sz = self.jsonl_path.stat().st_size
            read_bytes = min(sz, 384 * 1024)
            with self.jsonl_path.open("rb") as f:
                if sz > read_bytes:
                    f.seek(sz - read_bytes)
                    f.readline()  # align to next full JSONL line
                raw = f.read().decode("utf-8", errors="replace")
            for ln in raw.splitlines():
                if not ln.strip():
                    continue
                if '"token_count"' not in ln and '"thread_settings_applied"' not in ln and '"configuration_update"' not in ln and '"turn_context"' not in ln:
                    continue
                try:
                    d = json.loads(ln)
                except Exception:
                    continue
                t = str(d.get("type") or "")
                pl = d.get("payload")
                if not isinstance(pl, dict):
                    continue
                if t == "turn_context":
                    if pl.get("model"):
                        self.runtime_model = str(pl["model"])
                    if pl.get("effort"):
                        self.runtime_effort = str(pl["effort"])
                elif t == "event_msg":
                    pt = str(pl.get("type") or "")
                    if pt == "thread_settings_applied":
                        ts_obj = pl.get("thread_settings")
                        if isinstance(ts_obj, dict) and ts_obj.get("model"):
                            self.runtime_model = str(ts_obj["model"])
                    elif pt == "configuration_update":
                        if pl.get("model"):
                            self.runtime_model = str(pl["model"])
                        if pl.get("effort"):
                            self.runtime_effort = str(pl["effort"])
                    elif pt == "token_count":
                        info = pl.get("info")
                        if isinstance(info, dict):
                            cw = info.get("model_context_window")
                            if isinstance(cw, (int, float)) and cw > 0:
                                self.ctx_window_tokens = int(cw)
                            lu = info.get("last_token_usage") or info.get("total_token_usage")
                            if isinstance(lu, dict):
                                tot = lu.get("total_tokens")
                                if isinstance(tot, (int, float)) and tot > 0:
                                    self.ctx_used_tokens = int(tot)
                        rl = pl.get("rate_limits")
                        if isinstance(rl, dict):
                            self._apply_codex_rate_limits(rl)
        except OSError:
            pass

    def _connect(self, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            uri = f"file:{self.db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA wal_autocheckpoint=200;")
                conn.execute("PRAGMA temp_store=MEMORY;")

                conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                stored_ver = row["value"] if row else None
                row_path = conn.execute("SELECT value FROM meta WHERE key='file_path'").fetchone()
                stored_path = row_path["value"] if row_path else None

                if stored_ver != SCHEMA_VERSION or stored_path != str(self.jsonl_path or ""):
                    self._recreate_tables(conn)
                else:
                    self._load_state(conn)
            finally:
                conn.close()

    def _recreate_tables(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            DROP TABLE IF EXISTS events;
            DROP TABLE IF EXISTS tool_results;
            DELETE FROM meta;

            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                turn_id INTEGER NOT NULL,
                ts TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL,
                kind TEXT NOT NULL,
                turn_kind TEXT NOT NULL,
                text TEXT NOT NULL DEFAULT '',
                tool_use_id TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                image_count INTEGER NOT NULL DEFAULT 0,
                byte_offset INTEGER NOT NULL DEFAULT 0,
                byte_len INTEGER NOT NULL DEFAULT 0,
                block_index INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE tool_results (
                tool_use_id TEXT PRIMARY KEY,
                is_error INTEGER NOT NULL DEFAULT 0,
                preview TEXT NOT NULL DEFAULT '',
                byte_offset INTEGER NOT NULL DEFAULT 0,
                byte_len INTEGER NOT NULL DEFAULT 0,
                block_index INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX idx_events_turn ON events(turn_id);
            CREATE INDEX idx_events_turn_kind ON events(turn_kind, id);
            CREATE INDEX idx_events_kind ON events(kind, id);
            CREATE INDEX idx_events_tool_use ON events(tool_use_id);
            """
        )
        self.file_inode = 0
        self.file_offset = 0
        self.last_ts = ""
        self.current_turn_id = 0
        self.current_turn_kind = "human"
        self.newest_event_id = 0
        self.runtime_model = ""
        self.runtime_effort = ""
        self.ctx_used_tokens = 0
        self.ctx_window_tokens = 1_000_000
        self.session_cost_usd = 0.0
        self._pending_queue = []
        self._queue_seq = 0
        self._agy_pending_tool_ids = []
        self._save_state(conn)
        conn.commit()

    def _load_state(self, conn: sqlite3.Connection) -> None:
        kv = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
        self.file_inode = int(kv.get("file_inode", "0"))
        self.file_offset = int(kv.get("file_offset", "0"))
        self.last_ts = kv.get("last_ts", "")
        self.current_turn_id = int(kv.get("current_turn_id", "0"))
        self.current_turn_kind = kv.get("current_turn_kind", "human")
        self.runtime_model = kv.get("runtime_model", "")
        self.runtime_effort = kv.get("runtime_effort", "")
        self.ctx_used_tokens = int(kv.get("ctx_used_tokens", "0"))
        self.ctx_window_tokens = int(kv.get("ctx_window_tokens", "1000000"))
        self.session_cost_usd = float(kv.get("session_cost_usd", "0") or 0.0)
        self._queue_seq = int(kv.get("queue_seq", "0") or 0)
        try:
            raw_q = json.loads(kv.get("pending_queue", "[]") or "[]")
            self._pending_queue = raw_q if isinstance(raw_q, list) else []
        except Exception:
            self._pending_queue = []
        try:
            raw_at = json.loads(kv.get("agy_pending_tools", "[]") or "[]")
            self._agy_pending_tool_ids = [str(x) for x in raw_at] if isinstance(raw_at, list) else []
        except Exception:
            self._agy_pending_tool_ids = []
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM events").fetchone()
        self.newest_event_id = int(row["m"]) if row else 0

    def _save_state(self, conn: sqlite3.Connection) -> None:
        pairs = [
            ("schema_version", SCHEMA_VERSION),
            ("file_path", str(self.jsonl_path or "")),
            ("file_inode", str(self.file_inode)),
            ("file_offset", str(self.file_offset)),
            ("last_ts", self.last_ts),
            ("current_turn_id", str(self.current_turn_id)),
            ("current_turn_kind", self.current_turn_kind),
            ("runtime_model", self.runtime_model),
            ("runtime_effort", self.runtime_effort),
            ("ctx_used_tokens", str(self.ctx_used_tokens)),
            ("ctx_window_tokens", str(self.ctx_window_tokens)),
            ("session_cost_usd", f"{self.session_cost_usd:.4f}"),
            ("queue_seq", str(self._queue_seq)),
            ("pending_queue", json.dumps(self._pending_queue, ensure_ascii=False)),
            ("agy_pending_tools", json.dumps(self._agy_pending_tool_ids[-64:], ensure_ascii=False)),
        ]
        conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", pairs)

    def get_human_queue(self) -> list[dict[str, Any]]:
        with self._write_lock:
            return [
                {"id": it.get("id", 0), "ts": it.get("ts", ""), "text": it.get("text", "")}
                for it in self._pending_queue
                if it.get("kind") in ("human", "interrupt")
            ]

    def _consume_queue_text(self, text: str) -> bool:
        """Remove a matching pending queue entry (and any stale orphaned entries ahead of it)."""
        if not self._pending_queue or not text:
            return False
        norm = re.sub(r"\s+", " ", text).strip()[:160]
        if not norm:
            return False
        for qi, qit in enumerate(self._pending_queue):
            q_norm = re.sub(r"\s+", " ", str(qit.get("text") or "")).strip()[:160]
            if q_norm and (q_norm == norm or norm.startswith(q_norm[:80]) or q_norm.startswith(norm[:80])):
                del self._pending_queue[: qi + 1]
                return True
        return False

    def prune_stale_queue_if_idle(self, tmux_state: str, tmux_lines: list[str]) -> bool:
        """Self-heal stale queue items (e.g. left over from a Claude restart/account switch)."""
        if tmux_state != "idle":
            return False
        tail_low = "\n".join(tmux_lines or []).lower()
        if "queued" in tail_low or "edit queued" in tail_low:
            return False
        now = time.time()
        cleared = False
        with self._write_lock:
            if not self._pending_queue:
                return False
            # Only prune if the newest item was enqueued > 5s ago (avoids race right after send)
            newest_at = 0.0
            for it in self._pending_queue:
                ea = it.get("enqueued_at")
                if isinstance(ea, (int, float)):
                    newest_at = max(newest_at, float(ea))
            if newest_at > 0 and (now - newest_at) < 5.0:
                return False
            self._pending_queue.clear()
            conn = self._connect(readonly=False)
            try:
                self._save_state(conn)
                conn.commit()
            finally:
                conn.close()
            cleared = True
        if cleared:
            self.broker.broadcast("queue", {"queue": []})
        return cleared

    def _classify_user_str(self, s: str) -> str:
        stripped = s.strip()
        if HEARTBEAT_PREFIX and stripped.startswith(HEARTBEAT_PREFIX):
            return "heartbeat"
        if stripped.startswith("<task-notification>"):
            return "task_notif"
        if stripped.startswith("<local-command") or stripped.startswith("<command-name>"):
            return "system_cmd"
        if stripped == "[Request interrupted by user]":
            return "interrupt"
        return "human"

    def _summarize_task_notif(self, s: str) -> str:
        m_sum = re.search(r"<summary>(.*?)</summary>", s, re.S)
        m_stat = re.search(r"<status>(.*?)</status>", s, re.S)
        m_id = re.search(r"<task-id>(.*?)</task-id>", s, re.S)
        parts = []
        if m_stat:
            parts.append(f"[{m_stat.group(1).strip()}]")
        if m_sum:
            parts.append(compact_str(m_sum.group(1), 100))
        elif m_id:
            parts.append(f"task {m_id.group(1).strip()}")
        return " ".join(parts) if parts else compact_str(s, 100)

    def rebind_jsonl(self, new_path: Path | None) -> bool:
        """Switch this index to a newly created or resumed JSONL transcript file."""
        cur_str = str(self.jsonl_path) if self.jsonl_path else ""
        new_str = str(new_path) if new_path else ""
        if cur_str == new_str:
            return False
        with self._write_lock:
            self.jsonl_path = new_path
            conn = self._connect(readonly=False)
            try:
                self._recreate_tables(conn)
            finally:
                conn.close()
        self.sync_once(broadcast=False)
        self.broker.broadcast(
            "reload",
            {
                "session_id": self.session_id,
                "jsonl_name": self.jsonl_path.name if self.jsonl_path else "",
                "newest_id": self.newest_event_id,
            },
        )
        return True

    def update_external_status(self, info: dict[str, Any]) -> None:
        if not isinstance(info, dict) or not info:
            return
        with self._write_lock:
            self._external_status.update(info)

    @staticmethod
    def _clean_agy_user_text(raw: str) -> str:
        s = (raw or "").strip()
        m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", s)
        if m:
            s = m.group(1).strip()
        return s

    def _process_agy_record(
        self,
        d: dict[str, Any],
        line_offset: int,
        line_len: int,
        event_batch: list[tuple[Any, ...]],
        tool_res_batch: list[tuple[Any, ...]],
    ) -> int:
        added = 0
        t = str(d.get("type") or "")
        ts = str(d.get("created_at") or d.get("timestamp") or "")
        if ts:
            self.last_ts = ts
        step_idx = d.get("step_index", 0)

        if t == "USER_INPUT":
            txt = self._clean_agy_user_text(str(d.get("content") or ""))
            if not txt:
                return 0
            self.current_turn_id += 1
            self.current_turn_kind = "human"
            self._agy_pending_tool_ids.clear()
            event_batch.append(
                (
                    self.current_turn_id,
                    ts,
                    "user",
                    "human",
                    "human",
                    txt,
                    "",
                    "",
                    compact_str(txt, 100),
                    0,
                    line_offset,
                    line_len,
                    0,
                )
            )
            return 1

        if t == "PLANNER_RESPONSE":
            m_raw = str(d.get("model") or "").strip()
            if m_raw:
                self.runtime_model = m_raw
                em = re.search(r"-(low|medium|high|xhigh|max)$", m_raw, re.I)
                if em:
                    self.runtime_effort = em.group(1).lower()
            in_tok = int(d.get("input_tokens") or 0)
            cache_tok = int(d.get("cache_read_tokens") or 0)
            out_tok = int(d.get("output_tokens") or 0)
            if (in_tok + cache_tok + out_tok) > 0:
                self.ctx_used_tokens = in_tok + cache_tok + out_tok

            if self.current_turn_id == 0:
                self.current_turn_id = 1
                self.current_turn_kind = "human"

            thinking = str(d.get("thinking") or "").strip()
            if thinking:
                event_batch.append(
                    (
                        self.current_turn_id,
                        ts,
                        "assistant",
                        "thinking",
                        self.current_turn_kind,
                        "",
                        "",
                        "",
                        compact_str(thinking, 100),
                        0,
                        line_offset,
                        line_len,
                        0,
                    )
                )
                added += 1

            content = str(d.get("content") or "").strip()
            if content:
                event_batch.append(
                    (
                        self.current_turn_id,
                        ts,
                        "assistant",
                        "text",
                        self.current_turn_kind,
                        content,
                        "",
                        "",
                        compact_str(content, 100),
                        0,
                        line_offset,
                        line_len,
                        0,
                    )
                )
                added += 1

            tool_calls = d.get("tool_calls")
            if isinstance(tool_calls, list):
                for idx, tc in enumerate(tool_calls):
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "tool")
                    targs = tc.get("args") if "args" in tc else tc.get("input")
                    tuid = f"agy_s{step_idx}_{idx}"
                    self._agy_pending_tool_ids.append(tuid)
                    event_batch.append(
                        (
                            self.current_turn_id,
                            ts,
                            "assistant",
                            "tool_use",
                            self.current_turn_kind,
                            "",
                            tuid,
                            tname,
                            summarize_tool_use(tname, targs),
                            0,
                            line_offset,
                            line_len,
                            idx,
                        )
                    )
                    added += 1
            return added

        if t == "GENERIC":
            if self._agy_pending_tool_ids:
                tuid = self._agy_pending_tool_ids.pop(0)
                out_txt = str(d.get("content") or "")
                low = out_txt.lower()
                is_err = 1 if (
                    ("command exited with code " in low and "command exited with code 0" not in low)
                    or low.startswith("error:")
                ) else 0
                tool_res_batch.append(
                    (
                        tuid,
                        is_err,
                        compact_str(out_txt, 200),
                        line_offset,
                        line_len,
                        0,
                    )
                )
            return 0

        if t == "CHECKPOINT":
            event_batch.append(
                (
                    self.current_turn_id,
                    ts,
                    "system",
                    "compact",
                    "compact",
                    "上下文已压缩 (Checkpoint)",
                    "",
                    "",
                    "上下文已压缩 (Checkpoint)",
                    0,
                    line_offset,
                    line_len,
                    0,
                )
            )
            added += 1
            if str(d.get("content") or "").strip():
                event_batch.append(
                    (
                        self.current_turn_id,
                        ts,
                        "system",
                        "compact_summary",
                        "compact",
                        "",
                        "",
                        "",
                        compact_str(str(d.get("content") or ""), 100),
                        0,
                        line_offset,
                        line_len,
                        0,
                    )
                )
                added += 1
            return added

        if t == "SYSTEM_MESSAGE":
            txt = str(d.get("content") or "").strip()
            if txt:
                event_batch.append(
                    (
                        self.current_turn_id,
                        ts,
                        "system",
                        "task_notif",
                        "task_notif",
                        "",
                        "",
                        "",
                        compact_str(txt, 100),
                        0,
                        line_offset,
                        line_len,
                        0,
                    )
                )
                return 1
        return 0

    @staticmethod
    def _extract_codex_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for blk in content:
                if isinstance(blk, dict):
                    bt = blk.get("type")
                    if bt in ("input_text", "output_text", "text", "summary_text"):
                        t = str(blk.get("text") or "")
                        if t:
                            parts.append(t)
                elif isinstance(blk, str):
                    parts.append(blk)
            return "\n".join(parts)
        return ""

    @staticmethod
    def _is_codex_system_user_msg(txt: str) -> bool:
        s = (txt or "").lstrip()
        if not s:
            return True
        return s.startswith(
            (
                "# AGENTS.md",
                "<environment_context>",
                "<INSTRUCTIONS>",
                "<permissions",
                "<skills",
                "<collaboration_mode",
                "<user_instructions>",
            )
        )

    def _process_codex_record(
        self,
        d: dict[str, Any],
        line_offset: int,
        line_len: int,
        event_batch: list[tuple[Any, ...]],
        tool_res_batch: list[tuple[Any, ...]],
    ) -> int:
        t = str(d.get("type") or "")
        ts = str(d.get("timestamp") or "")
        if ts:
            self.last_ts = ts
        pl = d.get("payload")
        if not isinstance(pl, dict):
            return 0

        if t == "event_msg":
            pt = str(pl.get("type") or "")
            if pt == "thread_settings_applied":
                ts_obj = pl.get("thread_settings")
                if isinstance(ts_obj, dict) and ts_obj.get("model"):
                    self.runtime_model = str(ts_obj["model"])
                return 0
            if pt == "token_count":
                info = pl.get("info")
                if isinstance(info, dict):
                    cw = info.get("model_context_window")
                    if isinstance(cw, (int, float)) and cw > 0:
                        self.ctx_window_tokens = int(cw)
                    lu = info.get("last_token_usage") or info.get("total_token_usage")
                    if isinstance(lu, dict):
                        tot = lu.get("total_tokens")
                        if isinstance(tot, (int, float)) and tot > 0:
                            self.ctx_used_tokens = int(tot)
                rl = pl.get("rate_limits")
                if isinstance(rl, dict):
                    self._apply_codex_rate_limits(rl)
                return 0
            return 0

        if t == "compacted":
            event_batch.append(
                (
                    self.current_turn_id,
                    ts,
                    "system",
                    "compact",
                    "compact",
                    "上下文已压缩",
                    "",
                    "",
                    "上下文已压缩",
                    0,
                    line_offset,
                    line_len,
                    0,
                )
            )
            return 1

        if t == "turn_context":
            if pl.get("model"):
                self.runtime_model = str(pl["model"])
            if pl.get("effort"):
                self.runtime_effort = str(pl["effort"]).lower()
            return 0

        if t != "response_item":
            return 0

        pt = str(pl.get("type") or "")
        if pt == "configuration_update":
            reas = pl.get("reasoning")
            if isinstance(reas, dict) and reas.get("effort"):
                self.runtime_effort = str(reas["effort"]).lower()
            return 0

        if pt == "message":
            role = str(pl.get("role") or "")
            txt = self._extract_codex_text(pl.get("content")).strip()
            if not txt:
                return 0
            if role == "user":
                if self._is_codex_system_user_msg(txt):
                    return 0
                self.current_turn_id += 1
                self.current_turn_kind = "human"
                event_batch.append(
                    (
                        self.current_turn_id,
                        ts,
                        "user",
                        "human",
                        "human",
                        txt,
                        "",
                        "",
                        compact_str(txt, 100),
                        0,
                        line_offset,
                        line_len,
                        0,
                    )
                )
                return 1
            if role == "assistant":
                if self.current_turn_id == 0:
                    self.current_turn_id = 1
                    self.current_turn_kind = "human"
                event_batch.append(
                    (
                        self.current_turn_id,
                        ts,
                        "assistant",
                        "text",
                        self.current_turn_kind,
                        txt,
                        "",
                        "",
                        compact_str(txt, 100),
                        0,
                        line_offset,
                        line_len,
                        0,
                    )
                )
                return 1
            return 0

        if pt == "reasoning":
            summ_txt = self._extract_codex_text(pl.get("summary")).strip()
            if not summ_txt:
                return 0
            if self.current_turn_id == 0:
                self.current_turn_id = 1
                self.current_turn_kind = "human"
            event_batch.append(
                (
                    self.current_turn_id,
                    ts,
                    "assistant",
                    "thinking",
                    self.current_turn_kind,
                    "",
                    "",
                    "",
                    compact_str(summ_txt, 100),
                    0,
                    line_offset,
                    line_len,
                    0,
                )
            )
            return 1

        if pt in ("function_call", "custom_tool_call"):
            if self.current_turn_id == 0:
                self.current_turn_id = 1
                self.current_turn_kind = "human"
            tname = str(pl.get("name") or "tool")
            call_id = str(pl.get("call_id") or pl.get("id") or "")
            raw_args = pl.get("arguments") if "arguments" in pl else pl.get("input")
            parsed_args: Any = raw_args
            if isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args)
                except Exception:
                    parsed_args = raw_args
            event_batch.append(
                (
                    self.current_turn_id,
                    ts,
                    "assistant",
                    "tool_use",
                    self.current_turn_kind,
                    "",
                    call_id,
                    tname,
                    summarize_tool_use(tname, parsed_args),
                    0,
                    line_offset,
                    line_len,
                    0,
                )
            )
            return 1

        if pt in ("function_call_output", "custom_tool_call_output"):
            call_id = str(pl.get("call_id") or "")
            if call_id:
                out_txt = self._extract_codex_text(pl.get("output"))
                low = out_txt.lower()
                is_err = 1 if ("exit code:" in low and "exit code: 0" not in low) else 0
                tool_res_batch.append(
                    (
                        call_id,
                        is_err,
                        compact_str(out_txt, 200),
                        line_offset,
                        line_len,
                        0,
                    )
                )
            return 0
        return 0

    def sync_once(self, broadcast: bool = True) -> int:
        if not self.jsonl_path or not self.jsonl_path.is_file():
            return 0
        try:
            st = os.stat(self.jsonl_path)
        except OSError:
            return 0

        self.file_size = st.st_size
        if st.st_ino == self.file_inode and st.st_size == self.file_offset:
            return 0

        with self._write_lock:
            conn = self._connect(readonly=False)
            added_events = 0
            queue_changed = False
            try:
                # Re-stat inside lock
                st = os.stat(self.jsonl_path)
                self.file_size = st.st_size
                if st.st_ino != self.file_inode or st.st_size < self.file_offset:
                    self._recreate_tables(conn)
                    self.file_inode = st.st_ino
                    self.file_offset = 0

                if st.st_size == self.file_offset:
                    return 0

                event_batch: list[tuple[Any, ...]] = []
                tool_res_batch: list[tuple[Any, ...]] = []

                with self.jsonl_path.open("rb") as f:
                    f.seek(self.file_offset)
                    while True:
                        line_offset = f.tell()
                        raw = f.readline()
                        if not raw:
                            break
                        if not raw.endswith(b"\n"):
                            # Partial write in progress; wait for next poll
                            break
                        line_len = len(raw)
                        self.file_offset = line_offset + line_len

                        try:
                            d = json.loads(raw.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:
                            continue

                        if self.provider == "agy":
                            added_events += self._process_agy_record(
                                d, line_offset, line_len, event_batch, tool_res_batch
                            )
                            if len(event_batch) >= 500 or len(tool_res_batch) >= 500:
                                self._flush_batches(conn, event_batch, tool_res_batch)
                            continue

                        if self.provider == "codex":
                            added_events += self._process_codex_record(
                                d, line_offset, line_len, event_batch, tool_res_batch
                            )
                            if len(event_batch) >= 500 or len(tool_res_batch) >= 500:
                                self._flush_batches(conn, event_batch, tool_res_batch)
                            continue

                        t = d.get("type")
                        ts = d.get("timestamp") or ""
                        if ts:
                            self.last_ts = ts

                        if t == "api-request":
                            if d.get("querySource") == "repl_main_thread":
                                params = d.get("params") or {}
                                if isinstance(params, dict):
                                    m = params.get("model")
                                    if m:
                                        self.runtime_model = str(m)
                                    oc = params.get("output_config") or {}
                                    if isinstance(oc, dict) and oc.get("effort"):
                                        self.runtime_effort = str(oc["effort"])
                            continue

                        if t == "cost-state":
                            tc = d.get("totalCostUSD")
                            if isinstance(tc, (int, float)):
                                self.session_cost_usd = float(tc)
                            continue

                        if t == "queue-operation":
                            op = d.get("operation")
                            q_content = d.get("content")
                            if op == "enqueue":
                                if isinstance(q_content, str) and q_content.strip():
                                    q_kind = self._classify_user_str(q_content)
                                    self._queue_seq += 1
                                    self._pending_queue.append(
                                        {
                                            "id": self._queue_seq,
                                            "ts": ts,
                                            "enqueued_at": time.time(),
                                            "kind": q_kind,
                                            "text": q_content[:4000],
                                        }
                                    )
                                    if len(self._pending_queue) > 50:
                                        self._pending_queue = self._pending_queue[-50:]
                                    queue_changed = True
                            elif op == "dequeue":
                                if self._pending_queue:
                                    self._pending_queue.pop(0)
                                    queue_changed = True
                            elif op == "remove":
                                if self._pending_queue:
                                    removed = False
                                    if isinstance(q_content, str) and q_content:
                                        prefix = q_content[:200]
                                        for qi, qit in enumerate(self._pending_queue):
                                            if qit.get("text", "")[:200] == prefix:
                                                self._pending_queue.pop(qi)
                                                removed = True
                                                break
                                    if not removed:
                                        self._pending_queue.pop(0)
                                    queue_changed = True
                            elif op in ("popAll", "clear"):
                                if self._pending_queue:
                                    self._pending_queue.clear()
                                    queue_changed = True
                            continue

                        if t == "attachment":
                            att = d.get("attachment")
                            if isinstance(att, dict) and att.get("type") == "queued_command":
                                prompt = att.get("prompt")
                                if isinstance(prompt, str) and prompt.strip():
                                    if self._consume_queue_text(prompt):
                                        queue_changed = True
                                origin = att.get("origin") or {}
                                origin_kind = origin.get("kind") if isinstance(origin, dict) else ""
                                is_human_q = bool(att.get("humanTurn")) or origin_kind == "human"
                                if is_human_q and isinstance(prompt, str) and prompt.strip():
                                    kind = self._classify_user_str(prompt)
                                    if kind != "system_cmd":
                                        self.current_turn_id += 1
                                        self.current_turn_kind = kind
                                        stored_text = prompt if kind in ("human", "interrupt") else ""
                                        summ = compact_str(prompt, 100)
                                        event_batch.append(
                                            (
                                                self.current_turn_id,
                                                ts,
                                                "user",
                                                kind,
                                                self.current_turn_kind,
                                                stored_text,
                                                "",
                                                "",
                                                summ,
                                                0,
                                                line_offset,
                                                line_len,
                                                0,
                                            )
                                        )
                                        added_events += 1
                            continue

                        if t == "system":
                            sub = d.get("subtype")
                            if sub == "compact_boundary":
                                self.current_turn_id += 1
                                self.current_turn_kind = "compact"
                                meta = d.get("compactMetadata") or {}
                                trig = meta.get("trigger", "")
                                pre = meta.get("preTokens", "")
                                summ = f"Context compacted ({trig}" + (f", {pre} tokens)" if pre else ")")
                                event_batch.append(
                                    (
                                        self.current_turn_id,
                                        ts,
                                        "system",
                                        "compact",
                                        "compact",
                                        "",
                                        "",
                                        "",
                                        summ,
                                        0,
                                        line_offset,
                                        line_len,
                                        0,
                                    )
                                )
                                added_events += 1
                            elif sub == "turn_duration":
                                dur_ms = d.get("durationMs")
                                if isinstance(dur_ms, (int, float)) and dur_ms > 0:
                                    event_batch.append(
                                        (
                                            self.current_turn_id,
                                            ts,
                                            "system",
                                            "duration",
                                            self.current_turn_kind,
                                            str(int(dur_ms)),
                                            "",
                                            "",
                                            "",
                                            0,
                                            line_offset,
                                            line_len,
                                            0,
                                        )
                                    )
                                    added_events += 1
                            continue

                        if t == "user":
                            msg = d.get("message") or {}
                            content = msg.get("content")
                            if d.get("isMeta"):
                                if isinstance(content, str) and self._classify_user_str(content) == "heartbeat":
                                    pass  # Keep scheduled heartbeat triggers so turn_kind tracks accurately
                                else:
                                    continue

                            if d.get("isCompactSummary"):
                                # Attach compact summary text lazily via byte offset
                                summ = compact_str(str(content), 120) if isinstance(content, str) else "Compact summary"
                                event_batch.append(
                                    (
                                        self.current_turn_id,
                                        ts,
                                        "system",
                                        "compact_summary",
                                        "compact",
                                        "",
                                        "",
                                        "",
                                        summ,
                                        0,
                                        line_offset,
                                        line_len,
                                        0,
                                    )
                                )
                                added_events += 1
                                continue

                            if isinstance(content, str):
                                if self._consume_queue_text(content):
                                    queue_changed = True
                                kind = self._classify_user_str(content)
                                if kind == "system_cmd":
                                    continue
                                self.current_turn_id += 1
                                self.current_turn_kind = kind
                                if kind == "human" or kind == "interrupt":
                                    stored_text = content
                                    summ = compact_str(content, 100)
                                elif kind == "heartbeat":
                                    stored_text = ""
                                    summ = "定时心跳检查"
                                else:
                                    stored_text = ""
                                    summ = self._summarize_task_notif(content)

                                event_batch.append(
                                    (
                                        self.current_turn_id,
                                        ts,
                                        "user",
                                        kind,
                                        self.current_turn_kind,
                                        stored_text,
                                        "",
                                        "",
                                        summ,
                                        0,
                                        line_offset,
                                        line_len,
                                        0,
                                    )
                                )
                                added_events += 1

                            elif isinstance(content, list):
                                text_parts: list[str] = []
                                img_count = 0
                                has_tool_result = False
                                for idx, blk in enumerate(content):
                                    if not isinstance(blk, dict):
                                        continue
                                    bt = blk.get("type")
                                    if bt == "tool_result":
                                        has_tool_result = True
                                        tuid = str(blk.get("tool_use_id") or "")
                                        if tuid:
                                            is_err = 1 if blk.get("is_error") else 0
                                            res_txt = extract_tool_result_text(blk.get("content"))
                                            preview = compact_str(res_txt, 200)
                                            tool_res_batch.append(
                                                (tuid, is_err, preview, line_offset, line_len, idx)
                                            )
                                    elif bt == "text":
                                        txt = str(blk.get("text") or "")
                                        if txt.strip():
                                            text_parts.append(txt)
                                    elif bt == "image":
                                        img_count += 1

                                if text_parts or img_count > 0:
                                    joined = "\n\n".join(text_parts)
                                    if joined and self._consume_queue_text(joined):
                                        queue_changed = True
                                    kind = self._classify_user_str(joined) if joined else "human"
                                    if kind != "system_cmd":
                                        self.current_turn_id += 1
                                        self.current_turn_kind = kind
                                        stored_text = joined if kind in ("human", "interrupt") else ""
                                        summ = (
                                            self._summarize_task_notif(joined)
                                            if kind == "task_notif"
                                            else compact_str(joined or f"[{img_count} image(s)]", 100)
                                        )
                                        event_batch.append(
                                            (
                                                self.current_turn_id,
                                                ts,
                                                "user",
                                                kind,
                                                self.current_turn_kind,
                                                stored_text,
                                                "",
                                                "",
                                                summ,
                                                img_count,
                                                line_offset,
                                                line_len,
                                                0,
                                            )
                                        )
                                        added_events += 1
                                elif has_tool_result:
                                    pass
                            continue

                        if t == "assistant":
                            msg = d.get("message") or {}
                            if msg.get("model"):
                                self.runtime_model = str(msg["model"])
                            usage = msg.get("usage")
                            if isinstance(usage, dict):
                                ctx_tok = (
                                    int(usage.get("input_tokens") or 0)
                                    + int(usage.get("cache_creation_input_tokens") or 0)
                                    + int(usage.get("cache_read_input_tokens") or 0)
                                )
                                if ctx_tok > 0:
                                    self.ctx_used_tokens = ctx_tok
                            content = msg.get("content")
                            if not isinstance(content, list):
                                continue
                            if self.current_turn_id == 0:
                                self.current_turn_id = 1
                                self.current_turn_kind = "human"

                            for idx, blk in enumerate(content):
                                if not isinstance(blk, dict):
                                    continue
                                bt = blk.get("type")
                                if bt == "thinking":
                                    th = str(blk.get("thinking") or "").strip()
                                    if not th:
                                        continue
                                    summ = f"{len(th)} chars · {compact_str(th, 80)}"
                                    event_batch.append(
                                        (
                                            self.current_turn_id,
                                            ts,
                                            "assistant",
                                            "thinking",
                                            self.current_turn_kind,
                                            "",
                                            "",
                                            "",
                                            summ,
                                            0,
                                            line_offset,
                                            line_len,
                                            idx,
                                        )
                                    )
                                    added_events += 1
                                elif bt == "tool_use":
                                    tuid = str(blk.get("id") or "")
                                    tname = str(blk.get("name") or "Tool")
                                    summ = summarize_tool_use(tname, blk.get("input"))
                                    event_batch.append(
                                        (
                                            self.current_turn_id,
                                            ts,
                                            "assistant",
                                            "tool_use",
                                            self.current_turn_kind,
                                            "",
                                            tuid,
                                            tname,
                                            summ,
                                            0,
                                            line_offset,
                                            line_len,
                                            idx,
                                        )
                                    )
                                    added_events += 1
                                elif bt == "text":
                                    txt = str(blk.get("text") or "").strip()
                                    if not txt:
                                        continue
                                    event_batch.append(
                                        (
                                            self.current_turn_id,
                                            ts,
                                            "assistant",
                                            "text",
                                            self.current_turn_kind,
                                            txt,
                                            "",
                                            "",
                                            compact_str(txt, 100),
                                            0,
                                            line_offset,
                                            line_len,
                                            idx,
                                        )
                                    )
                                    added_events += 1

                        if len(event_batch) >= 500 or len(tool_res_batch) >= 500:
                            self._flush_batches(conn, event_batch, tool_res_batch)

                self._flush_batches(conn, event_batch, tool_res_batch)
                self._save_state(conn)
                conn.commit()

                row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM events").fetchone()
                self.newest_event_id = int(row["m"]) if row else 0
            finally:
                conn.close()

        if broadcast and (added_events > 0):
            self.broker.broadcast(
                "update",
                {
                    "newest_id": self.newest_event_id,
                    "last_ts": self.last_ts,
                    "file_size": self.file_size,
                    "added": added_events,
                },
            )
        if broadcast and queue_changed:
            self.broker.broadcast(
                "queue",
                {
                    "queue": self.get_human_queue(),
                },
            )
        return added_events

    @staticmethod
    def _flush_batches(
        conn: sqlite3.Connection,
        event_batch: list[tuple[Any, ...]],
        tool_res_batch: list[tuple[Any, ...]],
    ) -> None:
        if event_batch:
            conn.executemany(
                """
                INSERT INTO events(
                    turn_id, ts, role, kind, turn_kind, text,
                    tool_use_id, tool_name, summary, image_count,
                    byte_offset, byte_len, block_index
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                event_batch,
            )
            event_batch.clear()
        if tool_res_batch:
            conn.executemany(
                """
                INSERT OR REPLACE INTO tool_results(
                    tool_use_id, is_error, preview, byte_offset, byte_len, block_index
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                tool_res_batch,
            )
            tool_res_batch.clear()

    def start_background_poller(self) -> threading.Thread:
        def _loop() -> None:
            while not self._stop_event.wait(POLL_INTERVAL):
                try:
                    self.sync_once(broadcast=True)
                except Exception as exc:
                    print(f"[poller] error: {exc}", file=sys.stderr, flush=True)

        th = threading.Thread(target=_loop, name="jsonl-poller", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop_event.set()

    # ----------------------------- Queries -------------------------------

    def get_meta(self) -> dict[str, Any]:
        conn = self._connect(readonly=True)
        try:
            stats = {}
            for r in conn.execute("SELECT kind, COUNT(*) AS c FROM events GROUP BY kind"):
                stats[r["kind"]] = r["c"]
            total = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
            first_ts = conn.execute(
                "SELECT ts FROM events WHERE ts != '' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            db_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
            return {
                "session_id": self.session_id,
                "title": self.title,
                "provider": self.provider,
                "tmux_target": self.tmux_target,
                "capabilities": self.capabilities,
                "jsonl_name": self.jsonl_path.name if self.jsonl_path else "",
                "file_size_mb": round(self.file_size / (1024 * 1024), 2),
                "db_size_mb": round(db_bytes / (1024 * 1024), 2),
                "first_ts": first_ts["ts"] if first_ts else "",
                "last_ts": self.last_ts,
                "newest_id": self.newest_event_id,
                "total_events": total,
                "counts": stats,
                "rss_mb": get_rss_mb(),
                "sse_clients": self.broker.count(),
                "tmux_enabled": bool(self.tmux_target),
                "auth_required": bool(load_passcode()),
                "claude": self.get_claude_status(),
            }
        finally:
            conn.close()

    @staticmethod
    def _parse_rate_window(obj: Any) -> dict[str, Any] | None:
        if not isinstance(obj, dict):
            return None
        used_pct: float | None = None
        for k in ("used_percentage", "usedPercentage", "percent_used"):
            v = obj.get(k)
            if isinstance(v, (int, float)):
                used_pct = round(float(v), 1)
                break
        if used_pct is None:
            for k in ("utilization", "ratio"):
                v = obj.get(k)
                if isinstance(v, (int, float)):
                    fv = float(v)
                    used_pct = round(fv * 100.0 if fv <= 1.0 else fv, 1)
                    break
        if used_pct is None:
            for k in ("remaining_percentage", "remainingPercentage"):
                v = obj.get(k)
                if isinstance(v, (int, float)):
                    used_pct = round(max(0.0, 100.0 - float(v)), 1)
                    break
        if used_pct is None:
            return None
        rem_pct = round(max(0.0, 100.0 - used_pct), 1)
        resets_at = obj.get("resets_at") or obj.get("resetsAt") or obj.get("reset_at") or ""
        return {"used_pct": used_pct, "remaining_pct": rem_pct, "resets_at": resets_at}

    def get_claude_status(self) -> dict[str, Any]:
        if self.provider == "agy":
            ext = dict(self._external_status)
            raw_model = self.runtime_model or ext.get("model_id") or ""
            model_disp = ext.get("model_display") or ""
            if not model_disp and raw_model:
                cleaned = re.sub(r"-(low|medium|high|xhigh|max)$", "", raw_model, flags=re.I)
                model_disp = " ".join(w.capitalize() for w in cleaned.split("-") if w)
            effort = ext.get("effort") or self.runtime_effort or ""
            ctx_window = int(ext.get("ctx_window_tokens") or self.ctx_window_tokens or 1_000_000)
            ctx_used = int(ext.get("ctx_used_tokens") or self.ctx_used_tokens or 0)
            ctx_pct = (
                float(ext["ctx_used_pct"])
                if "ctx_used_pct" in ext
                else (round(100.0 * ctx_used / ctx_window, 1) if ctx_window > 0 else 0.0)
            )
            return {
                "model_id": raw_model or ext.get("model_id") or "gemini",
                "model_display": model_disp or raw_model or "Gemini",
                "effort": effort,
                "ctx_used_tokens": ctx_used,
                "ctx_window_tokens": ctx_window,
                "ctx_used_pct": ctx_pct,
                "cost_usd": 0.0,
                "statusline_active": bool(ext),
                "statusline_updated": "",
                "five_hour": ext.get("five_hour"),
                "seven_day": ext.get("seven_day"),
            }

        if self.provider == "codex":
            ext = dict(self._external_status)
            raw_model = ext.get("model_id") or self.runtime_model or ""
            model_disp = ext.get("model_display") or raw_model or "Codex"
            effort = ext.get("effort") or self.runtime_effort or ""
            ctx_window = int(self.ctx_window_tokens or 258_400)
            ctx_used = int(self.ctx_used_tokens or 0)
            ctx_pct = round(100.0 * ctx_used / ctx_window, 1) if ctx_window > 0 else 0.0
            return {
                "model_id": raw_model or "codex",
                "model_display": model_disp,
                "effort": effort,
                "ctx_used_tokens": ctx_used,
                "ctx_window_tokens": ctx_window,
                "ctx_used_pct": ctx_pct,
                "cost_usd": 0.0,
                "statusline_active": bool(ext),
                "statusline_updated": "",
                "five_hour": ext.get("five_hour"),
                "seven_day": ext.get("seven_day"),
            }

        sid = self.jsonl_path.stem if self.jsonl_path else ""
        sl_data: dict[str, Any] = {}
        cands = (
            [
                STATUSLINE_DIR / f"statusline_{sid}.json",
                STATUSLINE_DIR / "statusline_latest.json",
                APP_DIR / f"statusline_{sid}.json",
                APP_DIR / "statusline_latest.json",
            ]
            if sid
            else []
        )
        for cand in cands:
            if cand.is_file():
                try:
                    loaded = json.loads(cand.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        lsid = str(loaded.get("session_id") or loaded.get("sessionId") or "")
                        if cand.name != "statusline_latest.json" or (lsid and lsid == sid):
                            sl_data = loaded
                            break
                except Exception:
                    pass

        model_id = self.runtime_model
        model_display = model_id
        sl_model = sl_data.get("model")
        if isinstance(sl_model, dict):
            model_id = str(sl_model.get("id") or model_id)
            model_display = str(sl_model.get("display_name") or model_id)
        elif isinstance(sl_model, str) and sl_model:
            model_display = sl_model

        effort = self.runtime_effort or ""
        sl_eff = sl_data.get("effort")
        if isinstance(sl_eff, dict) and sl_eff.get("level"):
            effort = str(sl_eff["level"])
        elif isinstance(sl_eff, str) and sl_eff:
            effort = sl_eff
        ctx_window = self.ctx_window_tokens or 1_000_000
        ctx_used = self.ctx_used_tokens
        ctx_used_pct = round(100.0 * ctx_used / ctx_window, 1) if ctx_window > 0 else 0.0

        sl_cw = sl_data.get("context_window")
        if isinstance(sl_cw, dict):
            if isinstance(sl_cw.get("context_window_size"), (int, float)) and sl_cw["context_window_size"] > 0:
                ctx_window = int(sl_cw["context_window_size"])
            if isinstance(sl_cw.get("used_percentage"), (int, float)):
                ctx_used_pct = round(float(sl_cw["used_percentage"]), 1)
            elif ctx_window > 0 and ctx_used > 0:
                ctx_used_pct = round(100.0 * ctx_used / ctx_window, 1)

        cost_usd = self.session_cost_usd
        sl_cost = sl_data.get("cost")
        if isinstance(sl_cost, dict) and isinstance(sl_cost.get("total_cost_usd"), (int, float)):
            cost_usd = max(cost_usd, float(sl_cost["total_cost_usd"]))

        rl_raw = sl_data.get("rate_limits") or sl_data.get("rateLimits") or {}
        five_h = self._parse_rate_window(
            rl_raw.get("five_hour") or rl_raw.get("fiveHour") or rl_raw.get("5h")
        ) if isinstance(rl_raw, dict) else None
        seven_d = self._parse_rate_window(
            rl_raw.get("seven_day") or rl_raw.get("sevenDay") or rl_raw.get("7d")
        ) if isinstance(rl_raw, dict) else None

        return {
            "model_id": model_id,
            "model_display": model_display or model_id or "unknown",
            "effort": effort,
            "ctx_used_tokens": ctx_used,
            "ctx_window_tokens": ctx_window,
            "ctx_used_pct": ctx_used_pct,
            "cost_usd": round(cost_usd, 2),
            "statusline_active": bool(sl_data),
            "statusline_updated": str(sl_data.get("_updated_str") or ""),
            "five_hour": five_h,
            "seven_day": seven_d,
        }

    def query_events(
        self,
        *,
        mode: str = "all",
        show_tools: bool = True,
        before_id: int | None = None,
        after_id: int | None = None,
        limit: int = 80,
        q: str = "",
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 200))
        where: list[str] = []
        params: list[Any] = []

        if mode == "human":
            where.append("e.turn_kind IN ('human', 'interrupt', 'compact')")
        elif mode == "digest":
            where.append(
                "(e.kind IN ('human', 'interrupt', 'compact', 'text', 'duration') OR (e.kind = 'tool_use' AND e.tool_name = 'SendUserFile'))"
            )
            # In digest mode hide duration for heartbeat turns without text? Keep all text, human & SendUserFile!
        # else 'all': show all indexed events

        if not show_tools:
            where.append(
                "(e.kind NOT IN ('tool_use', 'thinking') OR (e.kind = 'tool_use' AND e.tool_name = 'SendUserFile'))"
            )

        if q:
            like = f"%{q}%"
            where.append("(e.text LIKE ? OR e.summary LIKE ? OR e.tool_name LIKE ?)")
            params.extend([like, like, like])

        if after_id is not None:
            where.append("e.id > ?")
            params.append(after_id)
            order = "ORDER BY e.id ASC"
        elif before_id is not None:
            where.append("e.id < ?")
            params.append(before_id)
            order = "ORDER BY e.id DESC"
        else:
            order = "ORDER BY e.id DESC"

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        sql = f"""
            SELECT
                e.id, e.turn_id, e.ts, e.role, e.kind, e.turn_kind,
                e.text, e.tool_use_id, e.tool_name, e.summary, e.image_count,
                e.byte_offset, e.byte_len, e.block_index,
                tr.is_error AS tool_is_error,
                tr.preview AS tool_preview,
                CASE WHEN tr.tool_use_id IS NOT NULL THEN 1 ELSE 0 END AS has_tool_result
            FROM events e
            LEFT JOIN tool_results tr ON e.tool_use_id != '' AND e.tool_use_id = tr.tool_use_id
            {where_sql}
            {order}
            LIMIT ?
        """
        params.append(limit + 1)

        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(sql, params).fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            if after_id is None:
                rows.reverse()

            items: list[dict[str, Any]] = []
            for r in rows:
                it = dict(r)
                b_off = it.pop("byte_offset", 0)
                b_len = it.pop("byte_len", 0)
                b_idx = it.pop("block_index", 0)
                if it.get("kind") == "tool_use" and it.get("tool_name") == "SendUserFile":
                    it["sent_files"] = self._parse_sent_files_meta(b_off, b_len, b_idx)
                items.append(it)
            return {
                "items": items,
                "has_more": has_more,
                "oldest_id": items[0]["id"] if items else None,
                "newest_id": items[-1]["id"] if items else None,
                "latest_global_id": self.newest_event_id,
            }
        finally:
            conn.close()

    def _extract_send_user_file_input(
        self, byte_offset: int, byte_len: int, block_index: int
    ) -> tuple[list[str], str]:
        rec = self._read_jsonl_record(byte_offset, byte_len)
        if not rec:
            return [], ""
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, list) or not (0 <= block_index < len(content)):
            return [], ""
        blk = content[block_index]
        if not isinstance(blk, dict):
            return [], ""
        inp = blk.get("input") or {}
        if not isinstance(inp, dict):
            return [], ""
        raw_files = inp.get("files")
        paths: list[str] = []
        if isinstance(raw_files, list):
            for x in raw_files:
                if isinstance(x, str) and x.strip():
                    paths.append(x.strip())
                elif isinstance(x, dict) and isinstance(x.get("path"), str) and x["path"].strip():
                    paths.append(x["path"].strip())
        elif isinstance(inp.get("file"), str) and inp["file"].strip():
            paths.append(inp["file"].strip())
        elif isinstance(inp.get("path"), str) and inp["path"].strip():
            paths.append(inp["path"].strip())
        caption = str(inp.get("caption") or "").strip()
        return paths, caption

    def _parse_sent_files_meta(
        self, byte_offset: int, byte_len: int, block_index: int
    ) -> dict[str, Any]:
        paths, caption = self._extract_send_user_file_input(byte_offset, byte_len, block_index)
        files_meta: list[dict[str, Any]] = []
        for idx, fp in enumerate(paths):
            p = Path(fp)
            exists = False
            size = 0
            try:
                if p.is_file():
                    exists = True
                    size = p.stat().st_size
            except OSError:
                exists = False
            ext = p.suffix.lower()
            files_meta.append(
                {
                    "idx": idx,
                    "name": p.name or f"file_{idx}",
                    "ext": ext,
                    "is_image": ext in IMAGE_EXTS,
                    "is_pdf": ext == ".pdf",
                    "exists": exists,
                    "size": size,
                }
            )
        return {"caption": caption, "files": files_meta}

    def get_sent_file(self, event_id: int, file_idx: int) -> tuple[str, str, bytes] | None:
        """Read-only zero-copy access to a file explicitly referenced by a SendUserFile event."""
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                "SELECT tool_name, byte_offset, byte_len, block_index FROM events WHERE id = ?",
                (event_id,),
            ).fetchone()
            if not row or row["tool_name"] != "SendUserFile":
                return None
            paths, _ = self._extract_send_user_file_input(
                row["byte_offset"], row["byte_len"], row["block_index"]
            )
            if file_idx < 0 or file_idx >= len(paths):
                return None
            p = Path(paths[file_idx])
            try:
                if not p.is_file():
                    return None
                st = p.stat()
                if st.st_size <= 0 or st.st_size > 50 * 1024 * 1024:
                    return None
                raw = p.read_bytes()
            except OSError:
                return None
            ext = p.suffix.lower()
            mime_map = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".gif": "image/gif",
                ".webp": "image/webp",
                ".svg": "image/svg+xml",
                ".pdf": "application/pdf",
                ".md": "text/markdown; charset=utf-8",
                ".txt": "text/plain; charset=utf-8",
                ".tex": "text/plain; charset=utf-8",
                ".csv": "text/csv; charset=utf-8",
                ".json": "application/json; charset=utf-8",
            }
            mtype = mime_map.get(ext, "application/octet-stream")
            return mtype, p.name, raw
        finally:
            conn.close()

    def _read_jsonl_record(self, byte_offset: int, byte_len: int) -> dict[str, Any] | None:
        if not self.jsonl_path or byte_len <= 0 or byte_len > 25 * 1024 * 1024:
            return None
        try:
            with self.jsonl_path.open("rb") as f:
                f.seek(byte_offset)
                raw = f.read(byte_len)
            return json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            return None

    def get_detail(self, event_id: int) -> dict[str, Any] | None:
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if not row:
                return None
            rec = self._read_jsonl_record(row["byte_offset"], row["byte_len"])
            if not rec:
                return {"id": event_id, "error": "Record unavailable"}

            kind = row["kind"]
            blk_idx = row["block_index"]

            if self.provider == "agy":
                if kind in ("heartbeat", "task_notif", "compact_summary"):
                    return self._cap_detail({"id": event_id, "kind": kind, "content": str(rec.get("content") or "")})
                if kind == "thinking":
                    return self._cap_detail({"id": event_id, "kind": kind, "content": str(rec.get("thinking") or "")})
                if kind == "tool_use":
                    tool_input = ""
                    tcs = rec.get("tool_calls")
                    if isinstance(tcs, list) and 0 <= blk_idx < len(tcs):
                        tc = tcs[blk_idx] or {}
                        inp = tc.get("args") if "args" in tc else tc.get("input")
                        if isinstance(inp, dict) and row["tool_name"] == "run_command" and "CommandLine" in inp:
                            tool_input = str(inp.get("CommandLine") or "")
                            extra = {k: v for k, v in inp.items() if k != "CommandLine"}
                            if extra:
                                tool_input += "\n\n# options: " + json.dumps(extra, ensure_ascii=False)
                        else:
                            tool_input = json.dumps(inp, ensure_ascii=False, indent=2)
                    tool_output = ""
                    is_error = False
                    has_result = False
                    if row["tool_use_id"]:
                        tr = conn.execute(
                            "SELECT * FROM tool_results WHERE tool_use_id = ?",
                            (row["tool_use_id"],),
                        ).fetchone()
                        if tr:
                            has_result = True
                            is_error = bool(tr["is_error"])
                            tr_rec = self._read_jsonl_record(tr["byte_offset"], tr["byte_len"])
                            if tr_rec:
                                tool_output = str(tr_rec.get("content") or "")
                    return self._cap_detail(
                        {
                            "id": event_id,
                            "kind": kind,
                            "tool_name": row["tool_name"],
                            "input": tool_input,
                            "has_result": has_result,
                            "is_error": is_error,
                            "output": tool_output,
                        }
                    )
                return {"id": event_id, "kind": kind, "content": str(rec.get("content") or "")}

            if self.provider == "codex":
                pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                if kind == "thinking":
                    return self._cap_detail(
                        {"id": event_id, "kind": kind, "content": self._extract_codex_text(pl.get("summary"))}
                    )
                if kind == "tool_use":
                    raw_args = pl.get("arguments") if "arguments" in pl else pl.get("input")
                    if isinstance(raw_args, str):
                        try:
                            tool_input = json.dumps(json.loads(raw_args), ensure_ascii=False, indent=2)
                        except Exception:
                            tool_input = raw_args
                    else:
                        tool_input = json.dumps(raw_args, ensure_ascii=False, indent=2)
                    tool_output = ""
                    is_error = False
                    has_result = False
                    if row["tool_use_id"]:
                        tr = conn.execute(
                            "SELECT * FROM tool_results WHERE tool_use_id = ?",
                            (row["tool_use_id"],),
                        ).fetchone()
                        if tr:
                            has_result = True
                            is_error = bool(tr["is_error"])
                            tr_rec = self._read_jsonl_record(tr["byte_offset"], tr["byte_len"])
                            if tr_rec and isinstance(tr_rec.get("payload"), dict):
                                tool_output = self._extract_codex_text(tr_rec["payload"].get("output"))
                    return self._cap_detail(
                        {
                            "id": event_id,
                            "kind": kind,
                            "tool_name": row["tool_name"],
                            "input": tool_input,
                            "has_result": has_result,
                            "is_error": is_error,
                            "output": tool_output,
                        }
                    )
                return {"id": event_id, "kind": kind, "content": self._extract_codex_text(pl.get("content"))}

            msg = rec.get("message") or {}
            content = msg.get("content")

            if kind in ("heartbeat", "task_notif", "compact_summary"):
                full = content if isinstance(content, str) else extract_tool_result_text(content)
                return self._cap_detail({"id": event_id, "kind": kind, "content": full})

            if kind == "thinking":
                if isinstance(content, list) and 0 <= blk_idx < len(content):
                    th = str(content[blk_idx].get("thinking") or "")
                    return self._cap_detail({"id": event_id, "kind": kind, "content": th})
                return {"id": event_id, "kind": kind, "content": ""}

            if kind == "tool_use":
                tool_input = ""
                if isinstance(content, list) and 0 <= blk_idx < len(content):
                    inp = content[blk_idx].get("input")
                    if isinstance(inp, dict) and row["tool_name"] == "Bash" and "command" in inp:
                        tool_input = str(inp.get("command", ""))
                        extra = {k: v for k, v in inp.items() if k != "command"}
                        if extra:
                            tool_input += "\n\n# options: " + json.dumps(extra, ensure_ascii=False)
                    else:
                        tool_input = json.dumps(inp, ensure_ascii=False, indent=2)

                tool_output = ""
                is_error = False
                has_result = False
                if row["tool_use_id"]:
                    tr = conn.execute(
                        "SELECT * FROM tool_results WHERE tool_use_id = ?",
                        (row["tool_use_id"],),
                    ).fetchone()
                    if tr:
                        has_result = True
                        is_error = bool(tr["is_error"])
                        tr_rec = self._read_jsonl_record(tr["byte_offset"], tr["byte_len"])
                        if tr_rec:
                            tr_c = (tr_rec.get("message") or {}).get("content")
                            tr_idx = tr["block_index"]
                            if isinstance(tr_c, list) and 0 <= tr_idx < len(tr_c):
                                tool_output = extract_tool_result_text(tr_c[tr_idx].get("content"))

                return self._cap_detail(
                    {
                        "id": event_id,
                        "kind": kind,
                        "tool_name": row["tool_name"],
                        "input": tool_input,
                        "has_result": has_result,
                        "is_error": is_error,
                        "output": tool_output,
                    }
                )

            return {"id": event_id, "kind": kind, "content": row["text"]}
        finally:
            conn.close()

    @staticmethod
    def _cap_detail(payload: dict[str, Any]) -> dict[str, Any]:
        for key in ("content", "input", "output"):
            val = payload.get(key)
            if isinstance(val, str) and len(val) > MAX_DETAIL_CHARS:
                payload[key] = (
                    val[:MAX_DETAIL_CHARS]
                    + f"\n\n... [truncated {len(val) - MAX_DETAIL_CHARS:,} chars for mobile safety]"
                )
        return payload

    def get_image(self, event_id: int, img_idx: int) -> tuple[str, bytes] | None:
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                "SELECT byte_offset, byte_len FROM events WHERE id = ?", (event_id,)
            ).fetchone()
            if not row:
                return None
            rec = self._read_jsonl_record(row["byte_offset"], row["byte_len"])
            if not rec:
                return None
            content = (rec.get("message") or {}).get("content")
            if not isinstance(content, list):
                return None
            imgs = [b for b in content if isinstance(b, dict) and b.get("type") == "image"]
            if img_idx < 0 or img_idx >= len(imgs):
                return None
            src = imgs[img_idx].get("source") or {}
            if src.get("type") != "base64":
                return None
            media_type = str(src.get("media_type") or "image/png")
            raw_bytes = base64.b64decode(src.get("data") or "")
            return media_type, raw_bytes
        except Exception:
            return None
        finally:
            conn.close()


# ----------------------------- Tmux Controller ---------------------------

ANSI_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
ANSI_ALL_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PERM_OPT_RE = re.compile(r"^\s*(?:│\s*)?(❯|›)?\s*(\d+)\.\s+(.+?)\s*(?:│\s*)?$")
PERM_FOOTER_RE = re.compile(
    r"(esc\s+to\s+cancel|enter\s+to\s+(select|confirm)|tab\s+to\s+amend|↑\s*/?\s*↓|arrow\s+keys|ctrl\+[a-z])",
    re.I,
)
PERM_HEADER_HINT_RE = re.compile(
    r"(do you want to|allow\b|proceed\b|permission|approve|would you like|auto mode|tool use|bash command|edit file|write file|read file|web fetch|\?\s*$)",
    re.I,
)


def parse_claude_permission_prompt(plain_lines: list[str]) -> dict[str, Any] | None:
    """Detect Claude Code's interactive permission/confirmation selector from plain tmux lines.

    Only called when the normal ❯ chat input box is absent (eliminating false positives).
    """
    if not plain_lines:
        return None

    # Inspect the bottom ~32 lines of the screen
    win_start = max(0, len(plain_lines) - 32)
    window = plain_lines[win_start:]

    # Scan backwards to locate the option block (1., 2., [3., ...]) near the bottom
    opt_matches: list[tuple[int, bool, int, str]] = []
    for idx, ln in enumerate(window):
        m = PERM_OPT_RE.match(ln)
        if m:
            is_sel = bool(m.group(1))
            num = int(m.group(2))
            label = m.group(3).strip()
            if 1 <= num <= 9 and label:
                opt_matches.append((idx, is_sel, num, label))

    if len(opt_matches) < 2:
        return None

    # Find the last contiguous numbered sequence starting at 1 (1, 2, [3, ...])
    best_seq: list[tuple[int, bool, int, str]] = []
    for start_i in range(len(opt_matches) - 1, -1, -1):
        if opt_matches[start_i][2] != 1:
            continue
        seq = [opt_matches[start_i]]
        expected = 2
        for j in range(start_i + 1, len(opt_matches)):
            prev_line = seq[-1][0]
            cur_line, cur_sel, cur_num, cur_lbl = opt_matches[j]
            if cur_num == expected and (cur_line - prev_line) <= 3:
                seq.append(opt_matches[j])
                expected += 1
            elif cur_line - prev_line > 4:
                break
        if len(seq) >= 2 and any(x[1] for x in seq):
            best_seq = seq
            break

    if not best_seq:
        return None

    first_opt_idx = best_seq[0][0]
    last_opt_idx = best_seq[-1][0]

    # Options must be near the bottom of the terminal (within bottom 10 lines)
    if len(window) - 1 - last_opt_idx > 10:
        return None

    # Check interactive footer below options OR prompt question above options
    footer_lines = window[last_opt_idx + 1 :]
    has_footer = any(PERM_FOOTER_RE.search(ln) for ln in footer_lines)

    # Extract context above first option (up to nearest top separator or max 18 lines)
    ctx_start = max(0, first_opt_idx - 18)
    for k in range(first_opt_idx - 1, ctx_start - 1, -1):
        if window[k].count("─") >= 20 or window[k].count("═") >= 20 or "╭" in window[k]:
            ctx_start = k + 1
            break
    ctx_lines = [ln.rstrip() for ln in window[ctx_start:first_opt_idx]]
    while ctx_lines and not ctx_lines[0].strip():
        ctx_lines.pop(0)
    while ctx_lines and not ctx_lines[-1].strip():
        ctx_lines.pop()

    has_header = any(PERM_HEADER_HINT_RE.search(ln) for ln in ctx_lines[-6:])
    if not (has_footer or has_header):
        return None

    # Merge any wrapped continuation lines into their option label
    options: list[dict[str, Any]] = []
    selected_idx = 0
    for oi, (line_i, is_sel, num, label) in enumerate(best_seq):
        if is_sel:
            selected_idx = oi
        next_line_i = best_seq[oi + 1][0] if oi + 1 < len(best_seq) else min(len(window), line_i + 2)
        extra_parts = [label]
        for mid in range(line_i + 1, next_line_i):
            mid_txt = window[mid].strip().strip("│").strip()
            if (
                not mid_txt
                or PERM_FOOTER_RE.search(mid_txt)
                or mid_txt.count("─") >= 10
                or mid_txt.startswith(("↑", "↓"))
                or "more lines" in mid_txt.lower()
            ):
                break
            extra_parts.append(mid_txt)
        full_label = " ".join(extra_parts)
        is_free_text = any(
            kw in full_label.lower()
            for kw in ("type here", "tell claude", "other", "输入", "说明")
        )
        options.append(
            {
                "index": oi,
                "num": num,
                "label": full_label,
                "selected": is_sel,
                "free_text": is_free_text,
            }
        )

    title = ctx_lines[-1].strip().strip("│").strip() if ctx_lines else "Claude 等待权限确认"
    context_text = "\n".join(ctx_lines)
    # Strip dynamic auto-block countdown timers (e.g. "will automatically block this request in 1:17")
    # from the hash input so ticking seconds don't invalidate the user's approval click!
    stable_ctx_lines: list[str] = []
    for ln in ctx_lines:
        low = ln.lower()
        if "automatically block" in low or "unattended session" in low or "auto-block" in low:
            cleaned_ln = re.sub(r"\bin\s+\d+:\d{2}\b", "in <T>", ln)
            cleaned_ln = re.sub(
                r"\bin\s+\d+\s*(?:s|sec|secs|seconds?|m|min|mins|minutes?)\b",
                "in <T>",
                cleaned_ln,
                flags=re.I,
            )
            stable_ctx_lines.append(cleaned_ln)
        else:
            stable_ctx_lines.append(ln)
    norm = ("\n".join(stable_ctx_lines) + "\n---\n" + "\n".join(f"{o['num']}.{o['label']}" for o in options)).strip()
    prompt_hash = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]

    return {
        "hash": prompt_hash,
        "title": compact_str(title, 120),
        "context": context_text,
        "options": options,
        "selected_idx": selected_idx,
        "footer": compact_str(" ".join(ln.strip() for ln in footer_lines if ln.strip()), 120),
    }


def parse_claude_prompt_box(ansi_output: str) -> dict[str, Any]:
    """Parse Claude Code's bottom prompt box from `tmux capture-pane -p -e`.

    Distinguishes real user-typed draft text from Claude's dim (`\x1b[2m`)
    ghost suggestion text.
    """
    raw_lines = ansi_output.splitlines()
    plain_lines = [ANSI_ALL_RE.sub("", ln).rstrip() for ln in raw_lines]

    # Trim trailing empty lines
    while plain_lines and not plain_lines[-1].strip():
        plain_lines.pop()
        raw_lines.pop()

    # Locate the two horizontal separator rules bounding the ❯ prompt box near bottom
    search_start = max(0, len(plain_lines) - 24)
    rule_indices = [
        i for i in range(search_start, len(plain_lines)) if plain_lines[i].count("─") >= 20
    ]

    top_rule = bottom_rule = -1
    if len(rule_indices) >= 2:
        for idx in range(len(rule_indices) - 1, 0, -1):
            b = rule_indices[idx]
            t = rule_indices[idx - 1]
            if 1 <= b - t <= 12:
                # Check if prompt chevron exists right after top rule
                first_plain = plain_lines[t + 1].lstrip()
                if first_plain.startswith("❯"):
                    top_rule, bottom_rule = t, b
                    break

    # Prepare ANSI-preserved lines for rich terminal rendering (trim leading/trailing blanks, cap at 120)
    ansi_start = 0
    while ansi_start < len(plain_lines) and not plain_lines[ansi_start].strip():
        ansi_start += 1
    ansi_lines = [ln.rstrip() for ln in raw_lines[ansi_start:]][-120:]

    if top_rule == -1 or bottom_rule == -1:
        perm = parse_claude_permission_prompt(plain_lines)
        tail = [ln for ln in plain_lines if ln.strip()][-24:]
        return {
            "prompt_found": False,
            "draft": "",
            "suggestion": "",
            "permission": perm,
            "plain_tail": tail,
            "above_prompt": tail[-16:],
            "below_prompt": tail[-6:],
            "ansi_lines": ansi_lines,
        }

    prompt_ansi_lines = raw_lines[top_rule + 1 : bottom_rule]
    draft_lines: list[str] = []
    sugg_lines: list[str] = []

    for line_idx, raw_ln in enumerate(prompt_ansi_lines):
        # Strip leading ❯ and following space/nbsp on first prompt line while preserving ANSI state
        s = raw_ln
        is_dim = False
        prefix_stripped = line_idx > 0
        d_chars: list[str] = []
        s_chars: list[str] = []

        pos = 0
        n = len(s)
        while pos < n:
            if s[pos] == "\x1b":
                m_sgr = ANSI_SGR_RE.match(s, pos)
                if m_sgr:
                    codes = [c for c in m_sgr.group(1).split(";") if c != ""]
                    if not codes or "0" in codes or "22" in codes:
                        is_dim = False
                    if "2" in codes:
                        is_dim = True
                    pos = m_sgr.end()
                    continue
                m_any = ANSI_ALL_RE.match(s, pos)
                if m_any:
                    pos = m_any.end()
                    continue
            ch = s[pos]
            pos += 1
            if not prefix_stripped:
                if ch in (" ", "\xa0"):
                    continue
                if ch == "❯":
                    prefix_stripped = True
                    # Consume one optional nbsp/space directly after ❯
                    if pos < n and s[pos] in ("\xa0", " "):
                        pos += 1
                    continue
                prefix_stripped = True
            if is_dim:
                s_chars.append(ch)
            else:
                d_chars.append(ch)

        draft_lines.append("".join(d_chars).rstrip())
        sugg_lines.append("".join(s_chars).rstrip())

    draft = "\n".join(draft_lines).strip()
    suggestion = "\n".join(sugg_lines).strip() if not draft else ""

    return {
        "prompt_found": True,
        "draft": draft,
        "suggestion": suggestion,
        "permission": None,
        "plain_tail": [ln for ln in plain_lines if ln.strip()][-24:],
        "above_prompt": [ln for ln in plain_lines[:top_rule] if ln.strip()][-16:],
        "below_prompt": [ln for ln in plain_lines[bottom_rule + 1 :] if ln.strip()],
        "ansi_lines": ansi_lines,
    }


CLAUDE_SPINNER_PREFIXES = (
    "✢", "✳", "✶", "✻", "✽", "·",
    "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏",
)
CLAUDE_ELAPSED_TOKEN_RE = re.compile(
    r"^(?:(?P<h>\d+)h\s*)?(?:(?P<m>\d+)m\s*)?(?:(?P<s>\d+)s)?$"
)
CLAUDE_DONE_FOR_RE = re.compile(r"\bfor\s+\d+\s*[hms]\b", re.IGNORECASE)


def parse_claude_elapsed_sec(line: str) -> int | None:
    """Extract elapsed seconds from Claude Code spinner parens like '(3m 12s · ↓ 1.2k tokens)'."""
    for m in re.finditer(r"\(([^()]+)\)", line):
        inside = m.group(1)
        for seg in inside.split("·"):
            tok = seg.strip()
            if not tok:
                continue
            dm = CLAUDE_ELAPSED_TOKEN_RE.match(tok)
            if dm and any(dm.group(k) is not None for k in ("h", "m", "s")):
                h = int(dm.group("h") or 0)
                mi = int(dm.group("m") or 0)
                s = int(dm.group("s") or 0)
                return h * 3600 + mi * 60 + s
    return None


def detect_claude_run_state(
    above_lines: list[str], below_lines: list[str] | None = None
) -> tuple[str, str, int | None, bool]:
    """Detect whether Claude is actively running vs idle from lines above & below the prompt box.

    Returns (state, summary, parsed_elapsed_sec, explicit_done).
    """
    below = below_lines or []
    footer_busy = any(
        ("esc to interrupt" in ln.lower() or "ctrl+c to interrupt" in ln.lower())
        for ln in below
    )

    for raw_ln in reversed(above_lines[-14:]):
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith("❯"):
            break
        first = ln[0]
        low = ln.lower()
        if first in CLAUDE_SPINNER_PREFIXES:
            is_done = ("· done " in low) or (
                CLAUDE_DONE_FOR_RE.search(ln) is not None
                and "…" not in ln
                and "interrupt" not in low
            )
            if is_done:
                if footer_busy:
                    return ("busy", "", None, False)
                return ("idle", compact_str(ln, 90), None, True)
            elapsed = parse_claude_elapsed_sec(ln)
            if (
                "…" in ln
                or "esc to interrupt" in low
                or "ctrl+c to interrupt" in low
                or elapsed is not None
            ):
                return ("busy", compact_str(ln, 90), elapsed, False)
        elif (
            (ln.startswith(("●", "⎿")) and ("running" in low and "…" in ln))
            or (ln.startswith("⎿") and "thinking…" in low)
            or (low.startswith("running ") and "…" in ln)
        ):
            return ("busy", compact_str(ln, 90), parse_claude_elapsed_sec(ln), False)

    if footer_busy:
        return ("busy", "", None, False)
    return ("idle", "Idle", None, False)


class TmuxStatusCache:
    def __init__(self, target: str, provider: str = "claude") -> None:
        self.target = target
        self.provider = (provider or "claude").strip().lower()
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._recent_msg_ids: collections.deque[str] = collections.deque(maxlen=100)
        self._last_fetch = 0.0
        self._busy_started_at: float | None = None
        self._last_busy_mono: float = 0.0
        self._last_busy_summary: str = ""
        self._cached: dict[str, Any] = {
            "enabled": bool(target),
            "ok": False,
            "ready": False,
            "lines": [],
            "state": "unknown",
            "draft": "",
            "suggestion": "",
            "error": "",
            "summary": "",
            "busy_started_at": None,
        }

    def _is_expected_cmd(self, pane_cmd: str) -> bool:
        cmd = (pane_cmd or "").strip().lower()
        if self.provider == "agy":
            return cmd == "agy" or cmd.startswith("agy-")
        if self.provider == "codex":
            return cmd in ("codex", "node") or cmd.startswith("codex-")
        return cmd == "claude" or cmd.startswith("claude-")

    @property
    def _brand_label(self) -> str:
        if self.provider == "agy":
            return "Antigravity CLI"
        if self.provider == "codex":
            return "Codex"
        return "Claude"

    def inspect(self, force: bool = False) -> dict[str, Any]:
        if not self.target:
            return {
                "enabled": False,
                "ok": False,
                "ready": False,
                "state": "disabled",
                "pane_cmd": "",
                "draft": "",
                "suggestion": "",
                "error": "未配置 tmux 目标窗口",
                "lines": [],
                "summary": "disabled",
            }
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_fetch < TMUX_CACHE_TTL):
                return dict(self._cached)

            try:
                meta_proc = subprocess.run(
                    [
                        "tmux",
                        "list-panes",
                        "-t",
                        self.target,
                        "-F",
                        "#{pane_current_command}\t#{pane_dead}\t#{pane_pid}\t#{pane_width}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                if meta_proc.returncode != 0 or not meta_proc.stdout.strip():
                    self._cached = {
                        "enabled": True,
                        "ok": False,
                        "ready": False,
                        "state": "offline",
                        "pane_cmd": "",
                        "draft": "",
                        "suggestion": "",
                        "error": f"tmux 会话 {self.target} 不存在或已关闭",
                        "lines": [],
                        "summary": "tmux 会话不可达",
                        "captured_at": time.strftime("%H:%M:%S"),
                    }
                    self._last_fetch = now
                    return dict(self._cached)

                first_line = meta_proc.stdout.strip().splitlines()[0]
                parts = first_line.split("\t")
                pane_cmd = parts[0] if len(parts) > 0 else ""
                pane_dead = parts[1] if len(parts) > 1 else "1"
                try:
                    pane_width = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 80
                except Exception:
                    pane_width = 80

                cap_proc = subprocess.run(
                    ["tmux", "capture-pane", "-t", self.target, "-p", "-e", "-S", "-100"],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                if cap_proc.returncode != 0:
                    self._cached = {
                        "enabled": True,
                        "ok": False,
                        "ready": False,
                        "state": "error",
                        "pane_cmd": pane_cmd,
                        "draft": "",
                        "suggestion": "",
                        "error": "无法读取 tmux 终端画面",
                        "lines": [],
                        "summary": "capture-pane 失败",
                        "captured_at": time.strftime("%H:%M:%S"),
                    }
                    self._last_fetch = now
                    return dict(self._cached)

                status_info: dict[str, Any] = {}
                if self.provider == "agy":
                    agy_box = parse_agy_prompt_box(cap_proc.stdout)
                    plain_all = agy_box["plain_lines"]
                    ansi_all = cap_proc.stdout.splitlines()
                    # Trim trailing blank lines for clean terminal preview
                    last_non_empty = len(plain_all) - 1
                    while last_non_empty >= 0 and not plain_all[last_non_empty].strip():
                        last_non_empty -= 1
                    tail = plain_all[: last_non_empty + 1][-60:] if last_non_empty >= 0 else []
                    ansi_tail = ansi_all[: last_non_empty + 1][-60:] if last_non_empty >= 0 else []
                    status_info = agy_box.get("status_info") or {}
                    perm = parse_agy_permission_prompt(plain_all)
                    run_state, summary = detect_agy_run_state(
                        agy_box["above_prompt"], agy_box["below_prompt"]
                    )
                    parsed_elapsed = parse_claude_elapsed_sec(summary) if run_state == "busy" else None
                    explicit_done = False
                    parsed = {
                        "prompt_found": agy_box["found"],
                        "draft": agy_box["draft"],
                        "suggestion": "",
                        "permission": perm,
                        "ansi_lines": ansi_tail,
                    }
                    joined_plain = "\n".join(plain_all[-20:])
                    not_signed_in = "Select login method" in joined_plain or "currently not signed in" in joined_plain
                elif self.provider == "codex":
                    cdx_box = parse_codex_prompt_box(cap_proc.stdout)
                    plain_all = cdx_box["plain_lines"]
                    ansi_all = cap_proc.stdout.splitlines()
                    last_non_empty = len(plain_all) - 1
                    while last_non_empty >= 0 and not plain_all[last_non_empty].strip():
                        last_non_empty -= 1
                    tail = plain_all[: last_non_empty + 1][-60:] if last_non_empty >= 0 else []
                    ansi_tail = ansi_all[: last_non_empty + 1][-60:] if last_non_empty >= 0 else []
                    status_info = cdx_box.get("status_info") or {}
                    perm = parse_codex_permission_prompt(plain_all)
                    run_state, summary, explicit_done = detect_codex_run_state(
                        cdx_box["above_prompt"], cdx_box["below_prompt"]
                    )
                    parsed_elapsed = parse_claude_elapsed_sec(summary) if run_state == "busy" else None
                    parsed = {
                        "prompt_found": cdx_box["found"],
                        "draft": cdx_box["draft"],
                        "suggestion": "",
                        "permission": perm,
                        "ansi_lines": ansi_tail,
                    }
                    not_signed_in = False
                else:
                    parsed = parse_claude_prompt_box(cap_proc.stdout)
                    tail = parsed["plain_tail"]
                    above_prompt = parsed.get("above_prompt") or tail
                    below_prompt = parsed.get("below_prompt") or []
                    run_state, summary, parsed_elapsed, explicit_done = detect_claude_run_state(
                        above_prompt, below_prompt
                    )
                    not_signed_in = False

                ready = True
                err = ""
                perm = parsed.get("permission")
                cmd_ok = self._is_expected_cmd(pane_cmd)
                if pane_dead != "0":
                    ready = False
                    perm = None
                    err = "tmux 面板进程已退出（dead）"
                elif not cmd_ok:
                    ready = False
                    perm = None
                    err = f"当前终端进程为 {pane_cmd or 'unknown'}（非 {self.provider}），已拒绝发送以防误执行命令"
                elif not_signed_in:
                    ready = False
                    perm = None
                    err = "Antigravity CLI 尚未登录，请先在终端完成登录"
                elif perm is not None:
                    ready = False
                    err = f"{self._brand_label} 正在等待权限确认"
                elif not parsed["prompt_found"]:
                    ready = False
                    err = f"未检测到 {self._brand_label} 正常输入框（可能处于菜单、弹窗或异常状态）"

                final_state = "permission" if perm is not None else (run_state if ready else "blocked")

                # Anti-flicker hysteresis: during a running turn, brief TUI repaint frames or
                # inter-step transitions may momentarily omit the spinner/divider. Hold busy for
                # up to 4s unless an explicit completed line ('✻ ... · done ...') or dead/perm appears.
                if (
                    final_state in ("idle", "blocked")
                    and not explicit_done
                    and pane_dead == "0"
                    and cmd_ok
                    and perm is None
                    and self._last_busy_mono > 0
                    and (now - self._last_busy_mono) < 4.0
                ):
                    final_state = "busy"
                    ready = True
                    err = ""
                    if not summary or summary.lower() == "idle":
                        summary = self._last_busy_summary

                now_epoch = time.time()
                if final_state == "busy":
                    if run_state == "busy":
                        self._last_busy_mono = now
                    if summary and summary.lower() != "idle":
                        self._last_busy_summary = summary
                    elif self._last_busy_summary:
                        summary = self._last_busy_summary
                    if parsed_elapsed is not None:
                        cand = now_epoch - parsed_elapsed
                        if self._busy_started_at is None or abs(cand - self._busy_started_at) > 2.5:
                            self._busy_started_at = cand
                    elif self._busy_started_at is None:
                        self._busy_started_at = now_epoch
                elif final_state == "permission":
                    self._last_busy_mono = now
                    if self._busy_started_at is None:
                        self._busy_started_at = now_epoch
                else:
                    self._busy_started_at = None
                    self._last_busy_mono = 0.0
                    self._last_busy_summary = ""

                self._cached = {
                    "enabled": True,
                    "ok": True,
                    "ready": ready,
                    "state": final_state,
                    "pane_cmd": pane_cmd,
                    "draft": parsed["draft"],
                    "suggestion": parsed["suggestion"],
                    "permission": perm,
                    "error": err,
                    "summary": (perm["title"] if perm else (summary if ready else err)),
                    "busy_started_at": (
                        round(self._busy_started_at, 1)
                        if self._busy_started_at is not None
                        else None
                    ),
                    "status_info": status_info,
                    "lines": tail,
                    "ansi_lines": parsed.get("ansi_lines") or [],
                    "pane_width": pane_width,
                    "captured_at": time.strftime("%H:%M:%S"),
                }
            except Exception as exc:
                self._cached = {
                    "enabled": True,
                    "ok": False,
                    "ready": False,
                    "state": "error",
                    "pane_cmd": "",
                    "draft": "",
                    "suggestion": "",
                    "error": f"检查 tmux 状态失败: {str(exc)[:80]}",
                    "lines": [],
                    "summary": str(exc)[:80],
                    "captured_at": time.strftime("%H:%M:%S"),
                }
            self._last_fetch = now
            return dict(self._cached)

    def get(self) -> dict[str, Any]:
        return self.inspect(force=False)

    def _paste_chunk(self, chunk: str) -> None:
        buf_name = "claude_viewer_send"
        load = subprocess.run(
            ["tmux", "load-buffer", "-b", buf_name, "-"],
            input=chunk.encode("utf-8"),
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        if load.returncode != 0:
            raise RuntimeError(load.stderr.decode("utf-8", errors="replace").strip() or "load-buffer failed")

        paste = subprocess.run(
            ["tmux", "paste-buffer", "-p", "-d", "-b", buf_name, "-t", self.target],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if paste.returncode != 0:
            raise RuntimeError(paste.stderr.strip() or "paste-buffer failed")

    def _paste_and_submit(self, text: str, attachments: list[str] | None = None) -> None:
        att_list = attachments or []
        for idx, att_path in enumerate(att_list):
            is_img = Path(att_path).suffix.lower() in IMAGE_EXTS
            self._paste_chunk(att_path)
            if is_img:
                # Allow Claude Code CLI to asynchronously read the pasted image path into [Image #N]
                time.sleep(0.42)
            else:
                if idx < len(att_list) - 1 or text:
                    self._paste_chunk(" ")
                time.sleep(0.16)

        if text:
            payload = (" " + text) if (att_list and not text.startswith((" ", "\n"))) else text
            self._paste_chunk(payload)
            delay = 0.38 if (len(payload) > 400 or "\n" in payload) else 0.22
            time.sleep(delay)
        elif att_list:
            time.sleep(0.18)

        enter = subprocess.run(
            ["tmux", "send-keys", "-t", self.target, "Enter"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if enter.returncode != 0:
            raise RuntimeError(enter.stderr.strip() or "send-keys Enter failed")

    def clear_draft(self) -> tuple[int, dict[str, Any]]:
        with self._send_lock:
            st = self.inspect(force=True)
            if not st["ready"]:
                return HTTPStatus.CONFLICT, {"ok": False, "error": st["error"], "composer": st}
            if not st["draft"]:
                return HTTPStatus.OK, {"ok": True, "cleared": True, "composer": st}

            # Clear input line(s) safely using C-e + C-u (never Ctrl+C / Escape)
            for _ in range(6):
                subprocess.run(
                    ["tmux", "send-keys", "-t", self.target, "C-e", "C-u"],
                    capture_output=True,
                    timeout=2.0,
                    check=False,
                )
                time.sleep(0.08)
                st = self.inspect(force=True)
                if not st["draft"]:
                    return HTTPStatus.OK, {"ok": True, "cleared": True, "composer": st}

            return HTTPStatus.CONFLICT, {
                "ok": False,
                "error": "草稿未能完全清空，请检查终端状态",
                "composer": st,
            }

    def send_message(
        self,
        mode: str,
        text: str,
        msg_id: str,
        actor: str = "",
        attachments: list[str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        with self._send_lock:
            if msg_id and msg_id in self._recent_msg_ids:
                st = self.inspect(force=True)
                return HTTPStatus.OK, {"ok": True, "duplicate": True, "composer": st}

            st = self.inspect(force=True)
            if not st["ready"]:
                return HTTPStatus.CONFLICT, {"ok": False, "error": st["error"], "composer": st}

            mode = (mode or "text").strip()
            valid_atts: list[str] = []
            try:
                if mode == "draft":
                    if not st["draft"]:
                        return HTTPStatus.CONFLICT, {
                            "ok": False,
                            "error": "tmux 当前没有待发送草稿",
                            "composer": st,
                        }
                    sent_text = st["draft"]
                    enter = subprocess.run(
                        ["tmux", "send-keys", "-t", self.target, "Enter"],
                        capture_output=True,
                        text=True,
                        timeout=3.0,
                        check=False,
                    )
                    if enter.returncode != 0:
                        raise RuntimeError(enter.stderr.strip() or "send-keys Enter failed")
                elif mode == "suggestion":
                    if st["draft"]:
                        return HTTPStatus.CONFLICT, {
                            "ok": False,
                            "error": "tmux 输入框已有未发送草稿，请先清空或发送草稿",
                            "composer": st,
                        }
                    sent_text = text.strip() or st["suggestion"]
                    if not sent_text:
                        return HTTPStatus.CONFLICT, {
                            "ok": False,
                            "error": "当前没有可发送的预览建议",
                            "composer": st,
                        }
                    self._paste_and_submit(sent_text)
                else:
                    sent_text = text.strip()
                    try:
                        valid_atts = validate_upload_paths(attachments or [])
                    except ValueError as ve:
                        return HTTPStatus.BAD_REQUEST, {
                            "ok": False,
                            "error": str(ve),
                            "composer": st,
                        }
                    if not sent_text and not valid_atts:
                        return HTTPStatus.BAD_REQUEST, {
                            "ok": False,
                            "error": "消息和附件不能同时为空",
                            "composer": st,
                        }
                    if len(sent_text) > 20000:
                        return HTTPStatus.BAD_REQUEST, {
                            "ok": False,
                            "error": "消息过长（上限 20000 字符）",
                            "composer": st,
                        }
                    if st["draft"]:
                        return HTTPStatus.CONFLICT, {
                            "ok": False,
                            "error": "tmux 输入框已有未发送草稿，请先清空或直接发送草稿",
                            "composer": st,
                        }
                    self._paste_and_submit(sent_text, attachments=valid_atts)
            except Exception as exc:
                new_st = self.inspect(force=True)
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "error": f"发送到 tmux 失败: {str(exc)[:120]}",
                    "composer": new_st,
                }

            if msg_id:
                self._recent_msg_ids.append(msg_id)
            print(
                f"[agentdeck] sent mode={mode} chars={len(sent_text)} attachments={len(valid_atts)} actor={actor or 'local'}",
                flush=True,
            )
            time.sleep(0.18)
            new_st = self.inspect(force=True)
            return HTTPStatus.OK, {
                "ok": True,
                "sent_text": sent_text,
                "composer": new_st,
            }

    def respond_permission(
        self,
        prompt_hash: str,
        action: str,
        option_index: int | None = None,
        reply_text: str = "",
        actor: str = "",
    ) -> tuple[int, dict[str, Any]]:
        with self._send_lock:
            st = self.inspect(force=True)
            perm = st.get("permission")
            if not self._is_expected_cmd(st.get("pane_cmd", "")):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": st.get("error") or f"当前终端进程不是 {self.provider}，已拒绝操作",
                    "composer": st,
                }
            if not perm:
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "权限弹窗已消失或已被处理，未发送任何按键",
                    "composer": st,
                }
            if not prompt_hash or perm.get("hash") != prompt_hash:
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "权限弹窗内容已变化，为防误操作已拒绝，请查看最新弹窗后再确认",
                    "composer": st,
                }

            try:
                if action == "cancel":
                    proc = subprocess.run(
                        ["tmux", "send-keys", "-t", self.target, "Escape"],
                        capture_output=True,
                        text=True,
                        timeout=3.0,
                        check=False,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError(proc.stderr.strip() or "send-keys Escape failed")
                    chosen_label = "Escape (cancel)"
                elif action == "select":
                    opts = perm.get("options") or []
                    if option_index is None or option_index < 0 or option_index >= len(opts):
                        return HTTPStatus.BAD_REQUEST, {
                            "ok": False,
                            "error": "无效选项序号",
                            "composer": st,
                        }
                    cur_idx = int(perm.get("selected_idx") or 0)
                    delta = option_index - cur_idx
                    key = "Down" if delta > 0 else "Up"
                    for _ in range(abs(delta)):
                        proc = subprocess.run(
                            ["tmux", "send-keys", "-t", self.target, key],
                            capture_output=True,
                            text=True,
                            timeout=2.0,
                            check=False,
                        )
                        if proc.returncode != 0:
                            raise RuntimeError(proc.stderr.strip() or f"send-keys {key} failed")
                        time.sleep(0.06)

                    time.sleep(0.08)
                    chosen_opt = opts[option_index]
                    chosen_label = f"{chosen_opt['num']}. {chosen_opt['label']}"
                    if reply_text.strip() and chosen_opt.get("free_text"):
                        self._paste_and_submit(reply_text.strip())
                    else:
                        proc = subprocess.run(
                            ["tmux", "send-keys", "-t", self.target, "Enter"],
                            capture_output=True,
                            text=True,
                            timeout=3.0,
                            check=False,
                        )
                        if proc.returncode != 0:
                            raise RuntimeError(proc.stderr.strip() or "send-keys Enter failed")
                else:
                    return HTTPStatus.BAD_REQUEST, {
                        "ok": False,
                        "error": "未知操作类型",
                        "composer": st,
                    }
            except Exception as exc:
                new_st = self.inspect(force=True)
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "error": f"发送按键失败: {str(exc)[:100]}",
                    "composer": new_st,
                }

            print(
                f"[agentdeck] permission action={action} chosen={chosen_label!r} hash={prompt_hash} actor={actor or 'local'}",
                flush=True,
            )
            time.sleep(0.25)
            new_st = self.inspect(force=True)
            return HTTPStatus.OK, {
                "ok": True,
                "chosen": chosen_label,
                "composer": new_st,
            }

    def send_now(
        self,
        has_queued_human: bool,
        actor: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Trigger Claude Code CLI's native chat:sendNow chord (Ctrl+X Ctrl+S) safely."""
        if self.provider != "claude":
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": f"{self._brand_label} 不支持 Send now 快捷键",
            }
        with self._send_lock:
            st = self.inspect(force=True)
            if not self._is_expected_cmd(st.get("pane_cmd", "")) or not st.get("ready"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": st.get("error") or "终端当前未就绪，无法触发 Send now",
                    "composer": st,
                }
            if st.get("permission"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "当前正在等待权限确认，请先处理权限弹窗",
                    "composer": st,
                }
            if st.get("draft"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "tmux 输入框有未发送草稿，为防误发已取消 Send now",
                    "composer": st,
                }
            if st.get("state") != "busy":
                return HTTPStatus.OK, {
                    "ok": True,
                    "noop": True,
                    "message": "Claude 当前已空闲，无需 Send now",
                    "composer": st,
                }
            tail_txt = "\n".join(st.get("lines") or []).lower()
            tmux_shows_queue = ("queued" in tail_txt) or ("edit queued" in tail_txt) or ("send now" in tail_txt)
            if not has_queued_human and not tmux_shows_queue:
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "当前队列中没有待发送的人工消息（可能已被 Claude 吸收）",
                    "composer": st,
                }

            try:
                p1 = subprocess.run(
                    ["tmux", "send-keys", "-t", self.target, "C-x"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if p1.returncode != 0:
                    raise RuntimeError(p1.stderr.strip() or "send-keys C-x failed")
                time.sleep(0.06)
                p2 = subprocess.run(
                    ["tmux", "send-keys", "-t", self.target, "C-s"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if p2.returncode != 0:
                    raise RuntimeError(p2.stderr.strip() or "send-keys C-s failed")
            except Exception as exc:
                new_st = self.inspect(force=True)
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "error": f"发送 Send now 快捷键失败: {str(exc)[:100]}",
                    "composer": new_st,
                }

            print(
                f"[agentdeck] send_now chord=C-x+C-s actor={actor or 'local'}",
                flush=True,
            )
            time.sleep(0.25)
            new_st = self.inspect(force=True)
            return HTTPStatus.OK, {
                "ok": True,
                "composer": new_st,
            }

    ALLOWED_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")

    def set_effort(
        self,
        level: str,
        actor: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Switch thinking effort via native `/effort <level>` (or Codex `/model --reasoning=<level>`) when idle."""
        lv = (level or "").strip().lower()
        if lv not in self.ALLOWED_EFFORTS:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": f"无效的思考强度：{level}（支持 {', '.join(self.ALLOWED_EFFORTS)}）",
            }
        with self._send_lock:
            st = self.inspect(force=True)
            if not self._is_expected_cmd(st.get("pane_cmd", "")) or not st.get("ready"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": st.get("error") or "终端当前未就绪，无法切换强度",
                    "composer": st,
                }
            if st.get("permission"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "当前正在等待权限确认，请先处理权限弹窗",
                    "composer": st,
                }
            if st.get("state") != "idle":
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": f"{self._brand_label} 正在运行中，请等本轮完成后再切换思考强度",
                    "composer": st,
                }
            if st.get("draft"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "tmux 输入框有未发送草稿，请先清空或发送草稿再切换强度",
                    "composer": st,
                }
            slash_cmd = f"/model --reasoning={lv}" if self.provider == "codex" else f"/effort {lv}"
            try:
                self._paste_and_submit(slash_cmd)
            except Exception as exc:
                new_st = self.inspect(force=True)
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "error": f"切换思考强度失败: {str(exc)[:100]}",
                    "composer": new_st,
                }
            print(
                f"[agentdeck] set_effort provider={self.provider} level={lv} target={self.target} actor={actor or 'local'}",
                flush=True,
            )
            new_st = {}
            for _ in range(5):
                time.sleep(0.24)
                new_st = self.inspect(force=True)
                si_chk = new_st.get("status_info")
                if isinstance(si_chk, dict) and si_chk.get("effort") == lv:
                    break
            if self.provider == "codex":
                si = new_st.setdefault("status_info", {})
                if isinstance(si, dict) and not new_st.get("draft"):
                    si["effort"] = lv
            return HTTPStatus.OK, {
                "ok": True,
                "level": lv,
                "composer": new_st,
            }

    SAFE_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$", re.I)

    def set_model(
        self,
        model_id: str,
        actor: str = "",
        effort: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Switch active model via native `/model <model_id>` slash command when idle."""
        mid = (model_id or "").strip()
        if not mid or not self.SAFE_MODEL_RE.fullmatch(mid):
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": f"无效的模型标识：{model_id}",
            }
        eff = (effort or "").strip().lower()
        if eff and eff not in self.ALLOWED_EFFORTS:
            eff = ""
        with self._send_lock:
            st = self.inspect(force=True)
            if not self._is_expected_cmd(st.get("pane_cmd", "")) or not st.get("ready"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": st.get("error") or "终端当前未就绪，无法切换模型",
                    "composer": st,
                }
            if st.get("permission"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "当前正在等待权限确认，请先处理权限弹窗",
                    "composer": st,
                }
            if st.get("state") != "idle":
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": f"{self._brand_label} 正在运行中，请等本轮完成后再切换模型",
                    "composer": st,
                }
            if st.get("draft"):
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "tmux 输入框有未发送草稿，请先清空或发送草稿再切换模型",
                    "composer": st,
                }
            if self.provider == "codex" and eff:
                slash_cmd = f"/model {mid} --reasoning={eff}"
            else:
                slash_cmd = f"/model {mid}"
            try:
                self._paste_and_submit(slash_cmd)
            except Exception as exc:
                new_st = self.inspect(force=True)
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "error": f"切换模型失败: {str(exc)[:100]}",
                    "composer": new_st,
                }
            print(
                f"[agentdeck] set_model provider={self.provider} model={mid} effort={eff} target={self.target} actor={actor or 'local'}",
                flush=True,
            )
            new_st = {}
            want_mid = mid.lower()
            for _ in range(5):
                time.sleep(0.26)
                new_st = self.inspect(force=True)
                si_chk = new_st.get("status_info")
                if isinstance(si_chk, dict) and si_chk.get("model_id") == want_mid and (not eff or si_chk.get("effort") == eff):
                    break
            if self.provider == "codex":
                si = new_st.setdefault("status_info", {})
                if isinstance(si, dict) and not new_st.get("draft"):
                    si["model_id"] = want_mid
                    if eff:
                        si["effort"] = eff
            return HTTPStatus.OK, {
                "ok": True,
                "model": mid,
                "composer": new_st,
            }


def get_rss_mb() -> float:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    kb = int(ln.split()[1])
                    return round(kb / 1024.0, 1)
    except OSError:
        pass
    return 0.0


class ResourceMonitor:
    """Lightweight /proc-based live resource tracker for viewer + cloudflared."""

    def __init__(self, manager: "SessionManager") -> None:
        self.manager = manager
        self._lock = threading.Lock()
        self._clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        self._boot_time = self._read_boot_time()
        self._prev_cpu: dict[int, tuple[float, float]] = {}
        self._cached_at = 0.0
        self._cached_base: dict[str, Any] = {}
        self._cf_pid_checked_at = 0.0
        self._cf_pid = 0

    @staticmethod
    def _read_boot_time() -> float:
        try:
            with open("/proc/stat", "r", encoding="utf-8") as f:
                for ln in f:
                    if ln.startswith("btime "):
                        return float(ln.split()[1])
        except OSError:
            pass
        return 0.0

    def _get_cloudflared_pid(self) -> int:
        now = time.monotonic()
        if now - self._cf_pid_checked_at < 5.0 and self._cf_pid > 0:
            if os.path.isdir(f"/proc/{self._cf_pid}"):
                return self._cf_pid
        self._cf_pid_checked_at = now
        self._cf_pid = 0
        for svc in (TUNNEL_SERVICE_NAME, "cloudflared.service"):
            if not svc:
                continue
            try:
                proc = subprocess.run(
                    ["systemctl", "--user", "show", "-p", "MainPID", "--value", svc],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    check=False,
                )
                pid = int((proc.stdout or "0").strip() or "0")
                if pid > 0 and os.path.isdir(f"/proc/{pid}"):
                    self._cf_pid = pid
                    break
            except Exception:
                continue
        return self._cf_pid

    def _read_proc_metrics(self, pid: int, mem_limit_mb: int = 256, tasks_limit: int = 64) -> dict[str, Any]:
        if pid <= 0 or not os.path.isdir(f"/proc/{pid}"):
            return {
                "running": False,
                "pid": 0,
                "rss_mb": 0.0,
                "mem_limit_mb": mem_limit_mb,
                "cpu_pct": 0.0,
                "threads": 0,
                "tasks_limit": tasks_limit,
                "open_fds": 0,
                "uptime_sec": 0,
            }

        rss_mb = 0.0
        threads = 0
        try:
            with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
                for ln in f:
                    if ln.startswith("VmRSS:"):
                        rss_mb = round(int(ln.split()[1]) / 1024.0, 1)
                    elif ln.startswith("Threads:"):
                        threads = int(ln.split()[1])
        except OSError:
            pass

        open_fds = 0
        try:
            open_fds = len(os.listdir(f"/proc/{pid}/fd"))
        except OSError:
            pass

        cpu_pct = 0.0
        uptime_sec = 0
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
                raw = f.read()
            rparen = raw.rfind(")")
            fields = raw[rparen + 2 :].split()
            utime = int(fields[11])
            stime = int(fields[12])
            starttime = int(fields[19])
            proc_cpu_sec = (utime + stime) / float(self._clk_tck)
            now_mono = time.monotonic()
            prev = self._prev_cpu.get(pid)
            if prev is not None:
                dt_wall = now_mono - prev[0]
                dt_cpu = proc_cpu_sec - prev[1]
                if dt_wall > 0.05 and dt_cpu >= 0:
                    cpu_pct = round(100.0 * dt_cpu / dt_wall, 1)
            self._prev_cpu[pid] = (now_mono, proc_cpu_sec)
            # Clean stale pids from map
            if len(self._prev_cpu) > 8:
                for old_pid in list(self._prev_cpu.keys()):
                    if old_pid != pid and old_pid != os.getpid():
                        self._prev_cpu.pop(old_pid, None)
            if self._boot_time > 0:
                uptime_sec = max(0, int(time.time() - (self._boot_time + starttime / float(self._clk_tck))))
        except Exception:
            pass

        return {
            "running": True,
            "pid": pid,
            "rss_mb": rss_mb,
            "mem_limit_mb": mem_limit_mb,
            "cpu_pct": cpu_pct,
            "threads": threads,
            "tasks_limit": tasks_limit,
            "open_fds": open_fds,
            "uptime_sec": uptime_sec,
        }

    @staticmethod
    def _dir_size_bytes(root: Path) -> int:
        total = 0
        try:
            for dirpath, _dirnames, filenames in os.walk(root):
                for fn in filenames:
                    try:
                        total += os.path.getsize(os.path.join(dirpath, fn))
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def snapshot(self, runtime: "SessionRuntime | None" = None) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if now - self._cached_at >= 1.5 or not self._cached_base:
                viewer_m = self._read_proc_metrics(os.getpid(), VIEWER_MEM_LIMIT_MB, 64)
                cf_pid = self._get_cloudflared_pid()
                tunnel_m = self._read_proc_metrics(cf_pid, 256, 128)
                app_bytes = self._dir_size_bytes(APP_DIR)
                data_bytes = self._dir_size_bytes(DATA_DIR) if DATA_DIR.is_dir() and DATA_DIR.resolve() != APP_DIR.resolve() else 0
                cf_bin = Path.home() / ".local/bin/cloudflared"
                cf_bin_bytes = cf_bin.stat().st_size if cf_bin.is_file() else 0

                total_rss = round(viewer_m["rss_mb"] + tunnel_m["rss_mb"], 1)
                total_mem_limit = viewer_m["mem_limit_mb"] + (tunnel_m["mem_limit_mb"] if tunnel_m["running"] else 0)
                total_cpu = round(viewer_m["cpu_pct"] + tunnel_m["cpu_pct"], 1)
                total_threads = viewer_m["threads"] + tunnel_m["threads"]
                total_tasks_limit = viewer_m["tasks_limit"] + (tunnel_m["tasks_limit"] if tunnel_m["running"] else 0)
                total_fds = viewer_m["open_fds"] + tunnel_m["open_fds"]

                self._cached_base = {
                    "ts": time.strftime("%H:%M:%S"),
                    "viewer": viewer_m,
                    "tunnel": tunnel_m,
                    "combined": {
                        "all_running": bool(viewer_m["running"]),
                        "rss_mb": total_rss,
                        "mem_limit_mb": total_mem_limit,
                        "cpu_pct": total_cpu,
                        "threads": total_threads,
                        "tasks_limit": total_tasks_limit,
                        "open_fds": total_fds,
                        "uptime_sec": viewer_m["uptime_sec"],
                    },
                    "app_dir_mb": round((app_bytes + data_bytes) / (1024 * 1024), 2),
                    "cloudflared_mb": round(cf_bin_bytes / (1024 * 1024), 2),
                    "service_disk_mb": round((app_bytes + data_bytes + cf_bin_bytes) / (1024 * 1024), 2),
                    "total_rss_mb": total_rss,
                }
                self._cached_at = now
            base = dict(self._cached_base)

        rt = runtime or self.manager.get_default_session()
        idx = rt.ensure_index() if rt else None
        db_bytes = idx.db_path.stat().st_size if (idx and idx.db_path.is_file()) else 0
        wal_path = Path(str(idx.db_path) + "-wal") if idx else None
        wal_bytes = wal_path.stat().st_size if (wal_path and wal_path.is_file()) else 0

        return {
            "ts": base["ts"],
            "viewer": base["viewer"],
            "tunnel": base["tunnel"],
            "combined": base["combined"],
            "storage": {
                "jsonl_mb": round((idx.file_size if idx else 0) / (1024 * 1024), 2),
                "db_mb": round(db_bytes / (1024 * 1024), 2),
                "wal_kb": round(wal_bytes / 1024.0, 1),
                "app_dir_mb": base["app_dir_mb"],
                "cloudflared_mb": base["cloudflared_mb"],
                "service_disk_mb": base["service_disk_mb"],
                "indexed_events": idx.newest_event_id if idx else 0,
            },
            "sse": {
                "active": self.manager.total_sse_clients(),
                "session_active": rt.broker.count() if rt else 0,
                "max": MAX_SSE_CLIENTS,
            },
            "sessions_count": self.manager.session_count(),
            "claude": idx.get_claude_status() if idx else {},
            "total_rss_mb": base["total_rss_mb"],
        }


# ----------------------------- Subagent Monitor --------------------------

SAFE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")


def _read_tail_text(path: Path, max_bytes: int = 49152) -> tuple[str, bool, int]:
    if not path.is_file():
        return "", False, 0
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            truncated = size > max_bytes
            if truncated:
                f.seek(size - max_bytes)
            raw = f.read(max_bytes)
        txt = raw.decode("utf-8", errors="replace")
        if truncated:
            nl = txt.find("\n")
            if 0 <= nl < 200:
                txt = txt[nl + 1 :]
        return txt, truncated, size
    except OSError:
        return "", False, 0


def _infer_agent_role(tag: str) -> str:
    low = tag.lower()
    for prefix, label in (
        ("astra", "Astra"),
        ("carbon", "Carbon"),
        ("neon", "Neon"),
        ("argon", "Argon"),
        ("codex", "Codex"),
        ("gemini", "Gemini"),
        ("claude", "Claude"),
    ):
        if low.startswith(prefix):
            return label
    return "Agent"


class SubagentMonitor:
    """Read-only tracker for Claude built-in subagents + external agent_sessions."""

    def __init__(self, ext_dir: Path, builtin_dir: Path) -> None:
        self.ext_dir = ext_dir
        self.builtin_dir = builtin_dir
        self._lock = threading.Lock()
        self._clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        self._boot_time = ResourceMonitor._read_boot_time()
        self._cached_at = 0.0
        self._cached: dict[str, Any] = {"running_count": 0, "total_count": 0, "items": []}

    def _check_pid_alive(self, pid: int, tag: str) -> tuple[bool, int, str]:
        if pid <= 0 or not os.path.isdir(f"/proc/{pid}"):
            return False, 0, ""
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode(
                "utf-8", errors="replace"
            )
            if not cmdline:
                return False, 0, ""
            if tag not in cmdline and "run.sh" not in cmdline and "agy" not in cmdline:
                return False, 0, ""
            model = ""
            m = re.search(r"(gemini-[a-z0-9.-]+|claude-[a-z0-9.-]+|gpt-[a-z0-9.-]+|o[134]-[a-z0-9.-]+)", cmdline, re.I)
            if m:
                model = m.group(1)
            uptime = 0
            raw_stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            rparen = raw_stat.rfind(")")
            fields = raw_stat[rparen + 2 :].split()
            starttime = int(fields[19])
            if self._boot_time > 0:
                uptime = max(0, int(time.time() - (self._boot_time + starttime / float(self._clk_tck))))
            return True, uptime, model
        except Exception:
            return False, 0, ""

    def list_agents(self, limit: int = 24, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._cached_at < 2.0) and self._cached.get("items") is not None:
                return self._cached

            items: list[dict[str, Any]] = []

            # 1. External agent_sessions (Astra, Carbon, Neon, etc.)
            if self.ext_dir.is_dir():
                tags: dict[str, dict[str, Path]] = {}
                try:
                    for entry in self.ext_dir.iterdir():
                        if not entry.is_file():
                            continue
                        name = entry.name
                        for suffix, key in (
                            (".final.md", "final"),
                            (".prompt.md", "prompt"),
                            (".log", "log"),
                            (".pid", "pid"),
                        ):
                            if name.endswith(suffix):
                                tag = name[: -len(suffix)]
                                if SAFE_AGENT_ID_RE.match(tag):
                                    tags.setdefault(tag, {})[key] = entry
                                break
                except OSError:
                    pass

                for tag, files in tags.items():
                    mtime = 0.0
                    for p in files.values():
                        try:
                            mtime = max(mtime, p.stat().st_mtime)
                        except OSError:
                            pass

                    running = False
                    elapsed = 0
                    model = ""
                    pid_val = 0
                    if "pid" in files:
                        try:
                            pid_val = int(files["pid"].read_text(encoding="utf-8").strip())
                            running, elapsed, model = self._check_pid_alive(pid_val, tag)
                        except Exception:
                            pass

                    final_size = 0
                    if "final" in files:
                        try:
                            final_size = files["final"].stat().st_size
                        except OSError:
                            pass

                    log_size = 0
                    if "log" in files:
                        try:
                            log_size = files["log"].stat().st_size
                        except OSError:
                            pass

                    preview = ""
                    if final_size > 0 and "final" in files:
                        try:
                            preview = compact_str(
                                files["final"].read_text(encoding="utf-8", errors="replace")[:400], 130
                            )
                        except OSError:
                            pass
                    elif "prompt" in files:
                        try:
                            raw_p = files["prompt"].read_text(encoding="utf-8", errors="replace")[:400]
                            raw_p = re.sub(r"^#+\s*", "", raw_p)
                            preview = compact_str(raw_p, 130)
                        except OSError:
                            pass

                    status = "running" if running else ("done" if final_size > 0 else "exited")
                    items.append(
                        {
                            "source": "external",
                            "id": tag,
                            "name": tag,
                            "role": _infer_agent_role(tag),
                            "model": model,
                            "status": status,
                            "running": running,
                            "pid": pid_val if running else 0,
                            "elapsed_sec": elapsed,
                            "mtime": mtime,
                            "mtime_str": time.strftime("%m-%d %H:%M", time.localtime(mtime)) if mtime else "",
                            "log_kb": round(log_size / 1024.0, 1),
                            "has_final": final_size > 0,
                            "has_log": log_size > 0,
                            "has_prompt": "prompt" in files,
                            "preview": preview,
                        }
                    )

            # 2. Claude Code built-in subagents
            if self.builtin_dir.is_dir():
                try:
                    for meta_path in self.builtin_dir.glob("agent-*.meta.json"):
                        aid = meta_path.name[len("agent-") : -len(".meta.json")]
                        if not SAFE_AGENT_ID_RE.match(aid):
                            continue
                        try:
                            meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
                        except Exception:
                            continue
                        jsonl_p = self.builtin_dir / f"agent-{aid}.jsonl"
                        mtime = meta_path.stat().st_mtime
                        j_size = 0
                        if jsonl_p.is_file():
                            st_j = jsonl_p.stat()
                            mtime = max(mtime, st_j.st_mtime)
                            j_size = st_j.st_size
                        finished = bool(meta.get("finished", True))
                        running = not finished and (time.time() - mtime < 300)
                        items.append(
                            {
                                "source": "builtin",
                                "id": aid,
                                "name": str(meta.get("description") or f"agent-{aid[:8]}"),
                                "role": f"Claude·{meta.get('agentType') or 'subagent'}",
                                "model": str(meta.get("model") or ""),
                                "status": "running" if running else "done",
                                "running": running,
                                "pid": 0,
                                "elapsed_sec": 0,
                                "mtime": mtime,
                                "mtime_str": time.strftime("%m-%d %H:%M", time.localtime(mtime)),
                                "log_kb": round(j_size / 1024.0, 1),
                                "has_final": jsonl_p.is_file(),
                                "has_log": jsonl_p.is_file(),
                                "has_prompt": jsonl_p.is_file(),
                                "preview": str(meta.get("description") or ""),
                            }
                        )
                except OSError:
                    pass

            items.sort(key=lambda x: (0 if x["running"] else 1, -x["mtime"]))
            running_count = sum(1 for x in items if x["running"])
            res = {
                "ts": time.strftime("%H:%M:%S"),
                "running_count": running_count,
                "total_count": len(items),
                "items": items[:limit],
            }
            self._cached = res
            self._cached_at = now
            return res

    def get_detail(self, source: str, agent_id: str, tab: str = "final") -> dict[str, Any] | None:
        if not SAFE_AGENT_ID_RE.match(agent_id):
            return None
        if tab not in ("final", "log", "prompt"):
            tab = "final"

        if source == "external":
            suffix_map = {"final": ".final.md", "log": ".log", "prompt": ".prompt.md"}
            target = (self.ext_dir / (agent_id + suffix_map[tab])).resolve()
            if not str(target).startswith(str(self.ext_dir.resolve())):
                return None
            if not target.is_file():
                return {"id": agent_id, "tab": tab, "content": "", "truncated": False, "size_kb": 0.0}
            max_b = 49152 if tab == "log" else 81920
            txt, trunc, size = _read_tail_text(target, max_bytes=max_b)
            return {
                "id": agent_id,
                "source": source,
                "tab": tab,
                "content": txt,
                "truncated": trunc,
                "size_kb": round(size / 1024.0, 1),
            }

        if source == "builtin":
            jsonl_p = (self.builtin_dir / f"agent-{agent_id}.jsonl").resolve()
            if not str(jsonl_p).startswith(str(self.builtin_dir.resolve())) or not jsonl_p.is_file():
                return None
            first_user = ""
            last_asst = ""
            trace_lines: list[str] = []
            try:
                with jsonl_p.open("r", encoding="utf-8", errors="replace") as f:
                    for raw in f:
                        try:
                            d = json.loads(raw)
                        except Exception:
                            continue
                        t = d.get("type")
                        c = (d.get("message") or {}).get("content")
                        if t == "user" and not first_user:
                            if isinstance(c, str):
                                first_user = c
                            elif isinstance(c, list):
                                first_user = "\n".join(
                                    str(b.get("text", ""))
                                    for b in c
                                    if isinstance(b, dict) and b.get("type") == "text"
                                )
                        elif t == "assistant" and isinstance(c, list):
                            for b in c:
                                if not isinstance(b, dict):
                                    continue
                                bt = b.get("type")
                                if bt == "text" and b.get("text"):
                                    last_asst = str(b["text"])
                                    trace_lines.append("✻ " + compact_str(last_asst, 200))
                                elif bt == "tool_use":
                                    tn = str(b.get("name") or "Tool")
                                    inp = b.get("input")
                                    if tn == "SubagentHandback" and isinstance(inp, dict):
                                        hb = (
                                            inp.get("result")
                                            or inp.get("message")
                                            or inp.get("summary")
                                            or inp.get("content")
                                            or json.dumps(inp, ensure_ascii=False, indent=2)
                                        )
                                        last_asst = str(hb)
                                    trace_lines.append(f"● {tn}: {summarize_tool_use(tn, inp)}")
            except OSError:
                pass

            if tab == "prompt":
                content = first_user
            elif tab == "log":
                content = "\n".join(trace_lines[-120:])
            else:
                content = last_asst
            return {
                "id": agent_id,
                "source": source,
                "tab": tab,
                "content": content[:80000],
                "truncated": len(content) > 80000,
                "size_kb": round(jsonl_p.stat().st_size / 1024.0, 1),
            }

        return None


# ----------------------------- HTTP Server -------------------------------


# ----------------------------- Session Runtime & Manager -----------------


class SessionRuntime:
    """Encapsulates all state (transcript index, tmux cache, SSE broker, subagents) for one tmux session."""

    def __init__(
        self,
        *,
        session_id: str,
        title: str,
        adapter: BaseAgentAdapter,
        tmux_target: str,
        jsonl_path: Path | None,
        db_path: Path,
        cwd: str = "",
        agent_sessions_dir: Path | None = None,
        pinned: bool = False,
        primary: bool = False,
        alive: bool = True,
    ) -> None:
        self.session_id = session_id
        self.title = title
        self.adapter = adapter
        self.provider = adapter.provider
        self.capabilities = adapter.capabilities()
        self.tmux_target = tmux_target
        self.jsonl_path: Path | None = jsonl_path
        self.db_path = db_path
        self.cwd = cwd
        self.agent_sessions_dir = agent_sessions_dir or Path("/nonexistent")
        self.pinned = pinned
        self.primary = primary
        self.alive = alive
        self.dead_since = 0.0

        self.broker = SSEBroker(max_clients=MAX_SSE_CLIENTS)
        self.tmux_cache = TmuxStatusCache(tmux_target, provider=adapter.provider)
        sub_dir = (jsonl_path.with_suffix("") / "subagents") if jsonl_path else Path("/nonexistent")
        self.agent_mon = SubagentMonitor(self.agent_sessions_dir, sub_dir)

        self._init_lock = threading.Lock()
        self._index: TranscriptIndex | None = None
        self._latest_status_info: dict[str, Any] = {}

        # Lightweight cached status for session switcher list
        self.last_state = "unknown"
        self.has_permission = False
        self.last_inspected_at = 0.0
        self.last_watcher_sig: tuple[str, str, int | None, str] | None = None

    @property
    def index_initialized(self) -> bool:
        return self._index is not None

    def ensure_index(self) -> TranscriptIndex:
        if self._index is not None:
            return self._index
        with self._init_lock:
            if self._index is None:
                self._index = TranscriptIndex(
                    self.jsonl_path,
                    self.db_path,
                    self.broker,
                    session_id=self.session_id,
                    title=self.title,
                    tmux_target=self.tmux_target,
                    provider=self.provider,
                    capabilities=self.capabilities,
                )
                if self._latest_status_info:
                    self._index.update_external_status(self._latest_status_info)
            return self._index

    def rebind_jsonl(self, new_path: Path | None) -> bool:
        cur = str(self.jsonl_path) if self.jsonl_path else ""
        nxt = str(new_path) if new_path else ""
        if cur == nxt:
            return False
        self.jsonl_path = new_path
        self.agent_mon.builtin_dir = (
            (new_path.with_suffix("") / "subagents") if new_path else Path("/nonexistent")
        )
        if self._index is not None:
            return self._index.rebind_jsonl(new_path)
        return True

    def update_state_from_inspect(self, st: dict[str, Any]) -> None:
        self.last_state = str(st.get("state") or "unknown")
        self.has_permission = bool(st.get("permission"))
        self.last_inspected_at = time.monotonic()
        si = st.get("status_info")
        if isinstance(si, dict) and si:
            self._latest_status_info.update(si)
            if self._index is not None:
                self._index.update_external_status(si)

    def summary_dict(self) -> dict[str, Any]:
        idx = self._index
        return {
            "id": self.session_id,
            "title": self.title,
            "provider": self.provider,
            "brand_name": self.adapter.brand_name,
            "brand_icon": self.adapter.brand_icon,
            "tmux_target": self.tmux_target,
            "cwd": self.cwd,
            "alive": self.alive,
            "pinned": self.pinned,
            "primary": self.primary,
            "can_close": bool(not self.pinned and not self.primary),
            "state": self.last_state if self.alive else "offline",
            "has_permission": self.has_permission if self.alive else False,
            "has_jsonl": bool(self.jsonl_path and self.jsonl_path.is_file()),
            "jsonl_name": self.jsonl_path.name if self.jsonl_path else "",
            "sse_clients": self.broker.count(),
            "last_ts": idx.last_ts if idx else "",
            "capabilities": self.capabilities,
        }


class SessionManager:
    """Manages multiple tmux agent sessions with read-only auto-discovery and shared bounded pollers."""

    def __init__(self) -> None:
        self.adapters: list[BaseAgentAdapter] = build_default_adapters()
        self._adapters_by_name: dict[str, BaseAgentAdapter] = {
            a.provider: a for a in self.adapters
        }
        self._lock = threading.RLock()
        self._sessions: dict[str, SessionRuntime] = {}
        self._stop_event = threading.Event()
        self._last_discovery_at = 0.0
        self._providers_lock = threading.Lock()
        self._providers_cache: dict[str, Any] | None = None
        self._providers_checked_at = 0.0
        self.default_session_id = sanitize_session_id(SESSION_TITLE) if SESSION_TITLE else ""

        self._seed_primary_session()
        self._load_config_sessions()
        self.discover(force=True)
        self._sync_default_session_id()

    def _get_adapter(self, provider: str) -> BaseAgentAdapter:
        return self._adapters_by_name.get(provider) or self.adapters[0]

    def _sync_default_session_id(self) -> None:
        with self._lock:
            if self.default_session_id and self.default_session_id in self._sessions:
                return
            if self._sessions:
                first_alive = next((sid for sid, r in self._sessions.items() if r.alive), None)
                self.default_session_id = first_alive or next(iter(self._sessions.keys()))
            else:
                self.default_session_id = ""

    def _seed_primary_session(self) -> None:
        if not TMUX_TARGET and not SESSION_JSONL:
            return
        primary_adapter = self._get_adapter("claude")
        jsonl = SESSION_JSONL if (SESSION_JSONL and SESSION_JSONL.is_file()) else None
        sid = self.default_session_id or sanitize_session_id(
            TMUX_TARGET.split(":", 1)[0] if TMUX_TARGET else "primary"
        )
        self.default_session_id = sid
        title = SESSION_TITLE or sid
        rt = SessionRuntime(
            session_id=sid,
            title=title,
            adapter=primary_adapter,
            tmux_target=TMUX_TARGET,
            jsonl_path=jsonl,
            db_path=DB_PATH,
            cwd="",
            agent_sessions_dir=AGENT_SESSIONS_DIR,
            pinned=True,
            primary=True,
            alive=True,
        )
        self._sessions[rt.session_id] = rt

    def _load_config_sessions(self) -> None:
        if not SESSIONS_CONFIG_FILE.is_file():
            return
        try:
            raw = json.loads(SESSIONS_CONFIG_FILE.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            print(f"[sessions] failed to load {SESSIONS_CONFIG_FILE}: {exc}", file=sys.stderr, flush=True)
            return
        items = raw if isinstance(raw, list) else (raw.get("sessions") if isinstance(raw, dict) else [])
        if not isinstance(items, list):
            return
        for entry in items:
            if not isinstance(entry, dict):
                continue
            target = str(entry.get("tmux_target") or "").strip()
            if not target:
                continue
            sid = sanitize_session_id(str(entry.get("id") or entry.get("title") or target))
            if sid in self._sessions:
                continue
            title = str(entry.get("title") or sid).strip() or sid
            provider = str(entry.get("provider") or "claude").strip().lower()
            adapter = self._get_adapter(provider)
            jp_raw = str(entry.get("jsonl_path") or "").strip()
            jp = Path(jp_raw).expanduser() if jp_raw else None
            ag_raw = str(entry.get("agent_sessions_dir") or "").strip()
            ag_dir = Path(ag_raw).expanduser() if ag_raw else None
            db_p = SESSIONS_CACHE_DIR / f"{sid}.db"
            rt = SessionRuntime(
                session_id=sid,
                title=title,
                adapter=adapter,
                tmux_target=target,
                jsonl_path=jp,
                db_path=db_p,
                cwd=str(entry.get("cwd") or ""),
                agent_sessions_dir=ag_dir,
                pinned=True,
                primary=False,
                alive=True,
            )
            self._sessions[sid] = rt

    def get_default_session(self) -> SessionRuntime | None:
        with self._lock:
            if self.default_session_id:
                rt = self._sessions.get(self.default_session_id)
                if rt:
                    return rt
            if self._sessions:
                first_alive = next((r for r in self._sessions.values() if r.alive), None)
                rt = first_alive or next(iter(self._sessions.values()))
                self.default_session_id = rt.session_id
                return rt
            return None

    def get_session(self, session_id: str | None) -> SessionRuntime | None:
        sid = (session_id or "").strip()
        if not sid:
            return self.get_default_session()
        with self._lock:
            rt = self._sessions.get(sid)
            if rt is not None:
                return rt
        # One refresh in case a new tmux session was just started
        self.discover(force=True)
        with self._lock:
            return self._sessions.get(sid)

    def total_sse_clients(self) -> int:
        with self._lock:
            return sum(rt.broker.count() for rt in self._sessions.values())

    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def discover(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_discovery_at) < DISCOVERY_TTL:
            return
        panes = list_all_tmux_panes(timeout=2.0)
        matched: list[tuple[TmuxPaneInfo, BaseAgentAdapter]] = []
        for pane in panes:
            for adapter in self.adapters:
                if adapter.matches_pane(pane):
                    matched.append((pane, adapter))
                    break

        # Count how many matched panes share each tmux session_name for clean labels
        sess_name_counts: dict[str, int] = {}
        for pane, _ in matched:
            sess_name_counts[pane.session_name] = sess_name_counts.get(pane.session_name, 0) + 1

        live_targets = {pane.target for pane, _ in matched}
        all_pane_targets = {pane.target: pane for pane in panes}

        with self._lock:
            self._last_discovery_at = now
            by_target: dict[str, SessionRuntime] = {
                rt.tmux_target: rt for rt in self._sessions.values() if rt.tmux_target
            }
            claimed_jsonls: set[Path] = {
                rt.jsonl_path.resolve()
                for rt in self._sessions.values()
                if rt.pinned and rt.jsonl_path and rt.jsonl_path.is_file()
            }

            # 1. Update existing sessions' liveness
            to_prune: list[str] = []
            for sid, rt in self._sessions.items():
                if rt.tmux_target in live_targets or (rt.pinned and rt.tmux_target in all_pane_targets):
                    rt.alive = True
                    rt.dead_since = 0.0
                    pane_obj = all_pane_targets.get(rt.tmux_target)
                    if pane_obj and pane_obj.cwd:
                        rt.cwd = pane_obj.cwd
                else:
                    rt.alive = False
                    if rt.dead_since <= 0.0:
                        rt.dead_since = now
                    if (not rt.pinned) and rt.broker.count() == 0 and (now - rt.dead_since) > 60.0:
                        to_prune.append(sid)

            for sid in to_prune:
                self._sessions.pop(sid, None)

            # 2. Register new panes & update auto-discovered JSONL bindings
            for pane, adapter in matched:
                existing = by_target.get(pane.target)
                if existing is not None:
                    # Keep pinned primary JSONL fixed unless it was missing; auto-discovered tracks active JSONL
                    if (not existing.pinned) or (existing.jsonl_path is None):
                        others_claimed = {
                            p for p in claimed_jsonls
                            if not existing.jsonl_path or p != existing.jsonl_path.resolve()
                        }
                        resolved = adapter.resolve_jsonl(pane, claimed=others_claimed)
                        if resolved:
                            claimed_jsonls.add(resolved.resolve())
                            existing.rebind_jsonl(resolved)
                    continue

                multi_in_sess = sess_name_counts.get(pane.session_name, 0) > 1
                base_id = (
                    f"{pane.session_name}_{pane.window_index}_{pane.pane_index}"
                    if multi_in_sess
                    else pane.session_name
                )
                sid = sanitize_session_id(base_id)
                if sid in self._sessions:
                    sid = sanitize_session_id(f"{pane.session_name}_{pane.window_index}_{pane.pane_index}")
                title = f"{pane.session_name}:{pane.window_index}.{pane.pane_index}" if multi_in_sess else pane.session_name
                resolved = adapter.resolve_jsonl(pane, claimed=claimed_jsonls)
                if resolved:
                    claimed_jsonls.add(resolved.resolve())

                db_p = SESSIONS_CACHE_DIR / f"{sid}.db"
                rt = SessionRuntime(
                    session_id=sid,
                    title=title,
                    adapter=adapter,
                    tmux_target=pane.target,
                    jsonl_path=resolved,
                    db_path=db_p,
                    cwd=pane.cwd,
                    pinned=False,
                    primary=False,
                    alive=True,
                )
                self._sessions[sid] = rt
                by_target[pane.target] = rt
                print(
                    f"[agentdeck] discovered tmux session id={sid} target={pane.target} "
                    f"provider={adapter.provider} jsonl={resolved.name if resolved else 'none'}",
                    flush=True,
                )
        self._sync_default_session_id()

    def installed_providers(self) -> list[dict[str, Any]]:
        return [
            {
                "id": a.provider,
                "brand_name": a.brand_name,
                "brand_icon": a.brand_icon,
                "installed": a.is_installed(),
            }
            for a in self.adapters
        ]

    def check_providers(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._providers_lock:
            if self._providers_cache is not None:
                age = now - self._providers_checked_at
                if (not force and age < 60.0) or (force and age < 2.0):
                    cached = dict(self._providers_cache)
                    with self._lock:
                        counts: dict[str, int] = {}
                        for r in self._sessions.values():
                            if r.alive:
                                counts[r.provider] = counts.get(r.provider, 0) + 1
                    cached["providers"] = [
                        {**p, "active_sessions": counts.get(p["id"], 0)}
                        for p in cached.get("providers", [])
                    ]
                    return cached

        # Run CLI probes sequentially to stay well within strict systemd TasksMax limits
        results = []
        for a in self.adapters:
            try:
                results.append(a.check_cli_status())
            except Exception:
                results.append(
                    {
                        "id": a.provider,
                        "brand_name": a.brand_name,
                        "brand_icon": a.brand_icon,
                        "cli_name": a.cli_name or a.provider,
                        "installed": a.is_installed(),
                        "version": "",
                        "bin_path": "",
                        "logged_in": False,
                        "status": "not_installed" if not a.is_installed() else "not_logged_in",
                        "auth_method": "",
                        "hint": "检测失败，请稍后重试",
                    }
                )

        with self._lock:
            counts = {}
            for r in self._sessions.values():
                if r.alive:
                    counts[r.provider] = counts.get(r.provider, 0) + 1
        for p in results:
            p["active_sessions"] = counts.get(p["id"], 0)

        payload = {
            "checked_at": time.strftime("%H:%M:%S"),
            "providers": results,
        }
        with self._providers_lock:
            self._providers_cache = dict(payload)
            self._providers_checked_at = time.monotonic()
        return payload

    def list_sessions(self, force: bool = False) -> dict[str, Any]:
        self.discover(force=force)
        now = time.monotonic()
        with self._lock:
            runtimes = list(self._sessions.values())

        for rt in runtimes:
            if rt.alive and (force or (now - rt.last_inspected_at) > 5.0):
                try:
                    st = rt.tmux_cache.inspect(force=False)
                    rt.update_state_from_inspect(st)
                except Exception:
                    pass

        runtimes.sort(
            key=lambda r: (
                0 if r.primary else (1 if r.alive else 2),
                0 if r.has_permission else 1,
                r.title.lower(),
            )
        )
        return {
            "default_session": self.default_session_id,
            "total_sse_clients": self.total_sse_clients(),
            "max_sessions": MAX_SESSIONS,
            "installed_providers": self.installed_providers(),
            "home_dir": str(Path.home().resolve()),
            "preset_dirs": get_preset_dirs(),
            "sessions": [rt.summary_dict() for rt in runtimes],
        }

    def create_session(
        self,
        *,
        name: str,
        provider: str = "claude",
        cwd: str = "",
        permission_mode: str = "default",
        actor: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Launch a new isolated tmux session running Claude, agy, or Codex CLI."""
        sess_name = (name or "").strip()
        prov = (provider or "claude").strip().lower()
        perm_mode = (permission_mode or "default").strip().lower()

        if prov not in ("claude", "agy", "codex"):
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": f"不支持的 Agent 类型：{provider}（仅支持 claude / agy / codex）",
            }
        if perm_mode not in ("default", "auto"):
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": f"不支持的权限模式：{permission_mode}（仅支持 default / auto）",
            }
        if not sess_name:
            sess_name = f"{prov}_{time.strftime('%m%d_%H%M')}"
        if not VALID_TMUX_NAME_RE.fullmatch(sess_name):
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": "会话名仅支持字母、数字、下划线和短横线（1-32 位，以字母或数字开头）",
            }

        # Enforce bounded concurrent sessions
        self.discover(force=True)
        with self._lock:
            alive_count = sum(1 for r in self._sessions.values() if r.alive)
        if alive_count >= MAX_SESSIONS:
            return HTTPStatus.CONFLICT, {
                "ok": False,
                "error": f"当前活跃会话已达上限（{MAX_SESSIONS} 个），请先关闭闲置会话再新建",
            }

        # Validate cwd safely under $HOME or /tmp
        home_dir = Path.home().resolve()
        tmp_dir = Path("/tmp").resolve()
        raw_cwd = (cwd or "").strip() or str(home_dir)
        try:
            cwd_path = Path(raw_cwd).expanduser().resolve()
        except Exception:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "工作目录路径无效"}
        in_allowed = (
            cwd_path == home_dir
            or cwd_path.is_relative_to(home_dir)
            or cwd_path == tmp_dir
            or cwd_path.is_relative_to(tmp_dir)
        )
        if not in_allowed:
            return HTTPStatus.FORBIDDEN, {
                "ok": False,
                "error": f"为安全起见，工作目录仅允许在 {home_dir} 或 /tmp 下",
            }
        if not cwd_path.is_dir():
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": f"目录不存在：{cwd_path}",
            }

        adapter = self._get_adapter(prov)
        agent_bin = adapter.binary_path()
        if not agent_bin or not agent_bin.is_file():
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": f"未在本机找到 {prov} 可执行文件，请先安装 {adapter.cli_name or prov} CLI",
            }

        # Reject duplicate tmux session name
        chk = subprocess.run(
            ["tmux", "has-session", "-t", f"={sess_name}"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if chk.returncode == 0:
            return HTTPStatus.CONFLICT, {
                "ok": False,
                "error": f"tmux 会话 {sess_name} 已存在，请换一个名称",
            }

        # Ensure new tmux server (if none running yet) starts outside viewer's systemd cgroup
        has_server = subprocess.run(
            ["tmux", "list-sessions"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        ).returncode == 0
        tmux_cmd = [
            "tmux",
            "new-session",
            "-d",
            "-s",
            sess_name,
            "-c",
            str(cwd_path),
            "-x",
            "120",
            "-y",
            "36",
        ]
        if not has_server:
            tmux_cmd = ["systemd-run", "--user", "--scope", "--quiet", "--"] + tmux_cmd

        res_new = subprocess.run(
            tmux_cmd,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if res_new.returncode != 0:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {
                "ok": False,
                "error": f"创建 tmux 失败：{res_new.stderr.strip()[:120] or 'unknown error'}",
            }

        # Let interactive bash source ~/.bashrc (proxy env & PATH), then launch whitelisted CLI
        time.sleep(0.35)
        if prov == "claude":
            new_sid = str(uuid.uuid4())
            claude_cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
            env_prefix = (
                f"CLAUDE_CONFIG_DIR={shlex.quote(claude_cfg_dir)} "
                if claude_cfg_dir
                else ""
            )
            launch_cmd = f"{env_prefix}{shlex.quote(str(agent_bin))} --session-id {shlex.quote(new_sid)}"
            if perm_mode == "auto":
                launch_cmd += " --permission-mode auto"
        elif prov == "codex":
            launch_cmd = shlex.quote(str(agent_bin))
            if perm_mode == "auto":
                launch_cmd += " --approve-for-me"
        else:
            launch_cmd = shlex.quote(str(agent_bin))
            if perm_mode == "auto":
                launch_cmd += " --mode auto"

        target = f"{sess_name}:0.0"
        send = subprocess.run(
            ["tmux", "send-keys", "-t", target, "-l", launch_cmd],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if send.returncode == 0:
            subprocess.run(
                ["tmux", "send-keys", "-t", target, "Enter"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )

        # Wait briefly for CLI process to spawn so discovery registers it cleanly
        found_rt: SessionRuntime | None = None
        for _ in range(7):
            time.sleep(0.45)
            self.discover(force=True)
            with self._lock:
                for rt in self._sessions.values():
                    if rt.tmux_target == target:
                        found_rt = rt
                        break
            if found_rt is not None:
                break

        # Fallback: if CLI is still booting, register runtime immediately so frontend can switch right in
        if found_rt is None:
            sid = sanitize_session_id(sess_name)
            adapter = self._get_adapter(prov)
            with self._lock:
                found_rt = SessionRuntime(
                    session_id=sid,
                    title=sess_name,
                    adapter=adapter,
                    tmux_target=target,
                    jsonl_path=None,
                    db_path=SESSIONS_CACHE_DIR / f"{sid}.db",
                    cwd=str(cwd_path),
                    pinned=False,
                    primary=False,
                    alive=True,
                )
                self._sessions[sid] = found_rt

        try:
            st = found_rt.tmux_cache.inspect(force=True)
            found_rt.update_state_from_inspect(st)
        except Exception:
            pass

        print(
            f"[agentdeck] created session id={found_rt.session_id} target={target} "
            f"provider={prov} mode={perm_mode} cwd={cwd_path} actor={actor or 'local'}",
            flush=True,
        )
        self._sync_default_session_id()
        with self._lock:
            for rt in self._sessions.values():
                if rt.broker.count() > 0:
                    rt.broker.broadcast("sessions_hint", {"ts": int(time.time())})

        return HTTPStatus.OK, {
            "ok": True,
            "session_id": found_rt.session_id,
            "session": found_rt.summary_dict(),
        }

    def close_session(
        self,
        *,
        session_id: str,
        actor: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Close a non-pinned tmux session cleanly (preserves all Claude/agy conversation history on disk)."""
        sid = (session_id or "").strip()
        if not sid:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "缺少 session 参数"}
        with self._lock:
            rt = self._sessions.get(sid)
        if rt is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"会话 {sid} 不存在"}
        if rt.primary or rt.pinned:
            return HTTPStatus.FORBIDDEN, {
                "ok": False,
                "error": f"主会话 {rt.title} 受保护，不允许从网页关闭",
            }

        tmux_sess = rt.tmux_target.split(":", 1)[0].strip()
        if tmux_sess:
            proc = subprocess.run(
                ["tmux", "kill-session", "-t", f"={tmux_sess}"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            # Ignore "can't find session" if already exited
            if proc.returncode != 0 and "can't find session" not in (proc.stderr or "").lower():
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "error": f"关闭 tmux 失败：{proc.stderr.strip()[:120]}",
                }

        rt.broker.close_all()
        with self._lock:
            self._sessions.pop(sid, None)
            remaining = list(self._sessions.values())

        for other in remaining:
            if other.broker.count() > 0:
                other.broker.broadcast("sessions_hint", {"ts": int(time.time())})

        print(
            f"[agentdeck] closed session id={sid} tmux={tmux_sess} actor={actor or 'local'}",
            flush=True,
        )
        self._sync_default_session_id()
        return HTTPStatus.OK, {
            "ok": True,
            "closed": sid,
            "default_session": self.default_session_id,
        }

    def start(self) -> None:
        # Eagerly initialize default session index on startup if one exists
        primary = self.get_default_session()
        if primary is not None:
            t0 = time.monotonic()
            idx = primary.ensure_index()
            dt = time.monotonic() - t0
            print(
                f"[agentdeck] indexed default={primary.session_id} "
                f"({idx.jsonl_path.name if idx.jsonl_path else 'none'}) in {dt:.2f}s "
                f"(events={idx.newest_event_id}, rss={get_rss_mb()} MB)",
                flush=True,
            )
        else:
            print(
                f"[agentdeck] started with 0 active tmux sessions (rss={get_rss_mb()} MB)",
                flush=True,
            )

        threading.Thread(target=self._poller_loop, name="session-poller", daemon=True).start()
        threading.Thread(target=self._watcher_loop, name="session-watcher", daemon=True).start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            for rt in self._sessions.values():
                rt.broker.close_all()

    def _poller_loop(self) -> None:
        tick = 0
        while not self._stop_event.wait(POLL_INTERVAL):
            tick += 1
            with self._lock:
                runtimes = list(self._sessions.values())
            for rt in runtimes:
                if not rt.index_initialized:
                    continue
                active = rt.broker.count() > 0 or rt.primary
                if not active and (tick % 10 != 0):
                    continue
                try:
                    rt.ensure_index().sync_once(broadcast=True)
                except Exception as exc:
                    print(f"[poller:{rt.session_id}] error: {exc}", file=sys.stderr, flush=True)
            # Periodically refresh discovery while clients are connected (every ~10s)
            if tick % 20 == 0 and self.total_sse_clients() > 0:
                try:
                    self.discover(force=False)
                except Exception:
                    pass

    def _watcher_loop(self) -> None:
        wait_sec = 2.0
        bg_check_at = 0.0
        while not self._stop_event.wait(wait_sec):
            if self.total_sse_clients() <= 0:
                with self._lock:
                    for rt in self._sessions.values():
                        rt.last_watcher_sig = None
                wait_sec = 2.0
                continue

            now = time.monotonic()
            with self._lock:
                runtimes = list(self._sessions.values())

            any_active_busy = False
            any_hint_changed = False

            for rt in runtimes:
                clients = rt.broker.count()
                if clients > 0:
                    try:
                        st = rt.tmux_cache.inspect(force=False)
                        idx = rt.ensure_index()
                        idx.prune_stale_queue_if_idle(st.get("state", ""), st.get("lines") or [])
                        prev_state = rt.last_state
                        prev_perm = rt.has_permission
                        rt.update_state_from_inspect(st)
                        perm = st.get("permission")
                        cur_state = st.get("state", "")
                        bs = st.get("busy_started_at")
                        bs_bucket = int(round(bs / 3.0)) if isinstance(bs, (int, float)) else None
                        sum_sig = (
                            re.sub(r"\([^()]*\)", "", st.get("summary", "")).strip()
                            if cur_state == "busy"
                            else ""
                        )
                        sig = (cur_state, perm["hash"] if perm else "", bs_bucket, sum_sig)
                        q_items = idx.get_human_queue()
                        if rt.last_watcher_sig is not None and sig != rt.last_watcher_sig:
                            rt.broker.broadcast(
                                "composer",
                                {
                                    "session_id": rt.session_id,
                                    "enabled": st.get("enabled", False),
                                    "ready": st.get("ready", False),
                                    "state": cur_state or "unknown",
                                    "pane_cmd": st.get("pane_cmd", ""),
                                    "draft": st.get("draft", ""),
                                    "suggestion": st.get("suggestion", ""),
                                    "permission": perm,
                                    "error": st.get("error", ""),
                                    "summary": st.get("summary", ""),
                                    "busy_started_at": bs,
                                    "queue": q_items,
                                    "captured_at": st.get("captured_at", ""),
                                },
                            )
                        rt.last_watcher_sig = sig
                        if cur_state in ("busy", "permission") or q_items:
                            any_active_busy = True
                        if prev_state != rt.last_state or prev_perm != rt.has_permission:
                            any_hint_changed = True
                    except Exception:
                        pass
                elif rt.alive and (now - bg_check_at) >= 6.0:
                    try:
                        prev_state = rt.last_state
                        prev_perm = rt.has_permission
                        st = rt.tmux_cache.inspect(force=False)
                        rt.update_state_from_inspect(st)
                        if prev_state != rt.last_state or prev_perm != rt.has_permission:
                            any_hint_changed = True
                    except Exception:
                        pass

            if (now - bg_check_at) >= 6.0:
                bg_check_at = now

            if any_hint_changed:
                for rt in runtimes:
                    if rt.broker.count() > 0:
                        rt.broker.broadcast("sessions_hint", {"ts": int(time.time())})

            wait_sec = 1.5 if any_active_busy else 3.0


# ----------------------------- Update Manager ----------------------------


class UpdateManager:
    """Git-based remote update checker & safe 1-click hot-updater (restarts only agentdeck)."""

    CHECK_TTL_SEC = 6 * 3600  # background auto-check at most once every 6 hours
    FORCE_COOLDOWN_SEC = 15.0

    def __init__(self, repo_dir: Path) -> None:
        self.repo_dir = repo_dir
        self._lock = threading.Lock()
        self._apply_lock = threading.Lock()
        self._cached: dict[str, Any] | None = None
        self._last_checked_at = 0.0

    def _run_git(self, args: list[str], timeout: float = 12.0) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        return subprocess.run(
            ["git", "-C", str(self.repo_dir), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )

    def _is_git_repo(self) -> bool:
        return (self.repo_dir / ".git").exists()

    @staticmethod
    def _sanitize_remote_url(url: str) -> str:
        # Strip embedded credentials if any exist in remote URL
        return re.sub(r"://[^/@]+@", "://", url.strip())

    def check(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if not self._is_git_repo():
                return {
                    "supported": False,
                    "current_version": APP_VERSION,
                    "has_update": False,
                    "reason": "非 git 部署目录，请通过 git clone 安装以启用一键热更新",
                }
            if self._cached is not None:
                age = now - self._last_checked_at
                if (not force and age < self.CHECK_TTL_SEC) or (force and age < self.FORCE_COOLDOWN_SEC):
                    return dict(self._cached)

        res: dict[str, Any] = {
            "supported": True,
            "current_version": APP_VERSION,
            "remote_version": APP_VERSION,
            "branch": "",
            "local_commit": "",
            "remote_commit": "",
            "remote_url": "",
            "behind": 0,
            "ahead": 0,
            "has_update": False,
            "commits": [],
            "dirty": False,
            "offline": False,
            "error": "",
            "checked_at": time.strftime("%H:%M:%S"),
        }

        try:
            r_br = self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], timeout=3.0)
            if r_br.returncode == 0:
                res["branch"] = r_br.stdout.strip()
            r_head = self._run_git(["rev-parse", "--short", "HEAD"], timeout=3.0)
            if r_head.returncode == 0:
                res["local_commit"] = r_head.stdout.strip()
            r_url = self._run_git(["remote", "get-url", "origin"], timeout=3.0)
            if r_url.returncode == 0:
                res["remote_url"] = self._sanitize_remote_url(r_url.stdout)
            r_st = self._run_git(["status", "--porcelain"], timeout=3.0)
            if r_st.returncode == 0:
                res["dirty"] = bool(r_st.stdout.strip())

            r_fetch = self._run_git(
                ["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=4", "fetch", "--quiet", "origin"],
                timeout=6.0,
            )
            if r_fetch.returncode != 0:
                res["offline"] = True
                res["error"] = (r_fetch.stderr or "无法连接远端仓库").strip()[:160]
            else:
                upstream = "@{u}"
                r_up = self._run_git(["rev-parse", "--short", upstream], timeout=3.0)
                if r_up.returncode != 0 and res["branch"]:
                    upstream = f"origin/{res['branch']}"
                    r_up = self._run_git(["rev-parse", "--short", upstream], timeout=3.0)
                if r_up.returncode == 0:
                    res["remote_commit"] = r_up.stdout.strip()
                    r_cnt = self._run_git(["rev-list", "--left-right", "--count", f"HEAD...{upstream}"], timeout=3.0)
                    if r_cnt.returncode == 0:
                        parts = r_cnt.stdout.strip().split()
                        if len(parts) == 2:
                            res["ahead"] = int(parts[0])
                            res["behind"] = int(parts[1])
                    if res["behind"] > 0:
                        res["has_update"] = True
                        r_log = self._run_git(["log", "--oneline", "-n", "5", f"HEAD..{upstream}"], timeout=3.0)
                        if r_log.returncode == 0:
                            res["commits"] = [ln.strip() for ln in r_log.stdout.splitlines() if ln.strip()]
                        r_ver = self._run_git(["show", f"{upstream}:VERSION"], timeout=3.0)
                        if r_ver.returncode == 0 and r_ver.stdout.strip():
                            res["remote_version"] = r_ver.stdout.strip()
        except Exception as exc:
            res["offline"] = True
            res["error"] = str(exc)[:160]

        with self._lock:
            self._cached = dict(res)
            self._last_checked_at = time.monotonic()
        return res

    def _schedule_restart(self) -> None:
        time.sleep(0.6)
        try:
            in_systemd = bool(os.environ.get("INVOCATION_ID"))
            if not in_systemd and SERVICE_NAME:
                chk = subprocess.run(
                    ["systemctl", "--user", "is-active", "--quiet", SERVICE_NAME],
                    timeout=2.0,
                    check=False,
                )
                in_systemd = chk.returncode == 0
            if in_systemd and SERVICE_NAME:
                print(f"[agentdeck] hot-update restarting systemd unit {SERVICE_NAME}...", flush=True)
                subprocess.Popen(
                    ["systemctl", "--user", "restart", SERVICE_NAME],
                    start_new_session=True,
                )
                return
        except Exception as exc:
            print(f"[agentdeck] systemd restart fallback: {exc}", file=sys.stderr, flush=True)
        print("[agentdeck] hot-update re-execing process...", flush=True)
        os.execv(sys.executable, [sys.executable, *sys.argv])

    def apply(self, actor: str = "") -> tuple[int, dict[str, Any]]:
        if not self._is_git_repo():
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": "当前不是 git 仓库部署，无法在线热更新",
            }
        if not self._apply_lock.acquire(blocking=False):
            return HTTPStatus.CONFLICT, {"ok": False, "error": "已有更新任务正在进行中"}
        try:
            r_st = self._run_git(["status", "--porcelain"], timeout=3.0)
            if r_st.returncode == 0 and r_st.stdout.strip():
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": "本地代码目录存在未提交修改，为防覆盖已拒绝热更新（请先在终端处理 git status）",
                }
            old_head = self._run_git(["rev-parse", "HEAD"], timeout=3.0).stdout.strip()
            old_short = old_head[:7]

            r_fetch = self._run_git(["fetch", "--quiet", "origin"], timeout=15.0)
            if r_fetch.returncode != 0:
                return HTTPStatus.BAD_GATEWAY, {
                    "ok": False,
                    "error": f"拉取远端失败：{(r_fetch.stderr or 'network error').strip()[:140]}",
                }

            r_pull = self._run_git(["pull", "--ff-only"], timeout=20.0)
            if r_pull.returncode != 0:
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "error": f"无法 fast-forward 更新：{(r_pull.stderr or r_pull.stdout).strip()[:140]}",
                }

            new_head = self._run_git(["rev-parse", "HEAD"], timeout=3.0).stdout.strip()
            new_short = new_head[:7]
            if new_head == old_head:
                with self._lock:
                    self._last_checked_at = 0.0
                return HTTPStatus.OK, {
                    "ok": True,
                    "restarting": False,
                    "message": "已是最新版本，无需重启",
                    "version": APP_VERSION,
                    "commit": new_short,
                }

            # Verify Python syntax before restarting; rollback immediately on failure
            py_files = [
                str(self.repo_dir / fn)
                for fn in ("server.py", "adapters.py", "statusline.py")
                if (self.repo_dir / fn).is_file()
            ]
            chk = subprocess.run(
                [sys.executable, "-m", "py_compile", *py_files],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            if chk.returncode != 0:
                self._run_git(["reset", "--hard", old_head], timeout=5.0)
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "error": f"新版本语法校验失败，已自动回滚：{chk.stderr.strip()[:140]}",
                }

            new_ver = (
                (self.repo_dir / "VERSION").read_text(encoding="utf-8", errors="replace").strip()
                if (self.repo_dir / "VERSION").is_file()
                else APP_VERSION
            )
            with self._lock:
                self._last_checked_at = 0.0
                self._cached = None

            print(
                f"[agentdeck] hot-update pulled {old_short} -> {new_short} (v{new_ver}) actor={actor or 'local'}",
                flush=True,
            )
            threading.Thread(target=self._schedule_restart, name="hot-restart", daemon=True).start()
            return HTTPStatus.OK, {
                "ok": True,
                "restarting": True,
                "old_commit": old_short,
                "new_commit": new_short,
                "version": new_ver,
                "message": f"已更新至 v{new_ver} ({new_short})，正在平滑重启服务（约 1 秒，不影响运行中的 tmux 会话）...",
            }
        finally:
            self._apply_lock.release()


# ---------------------- Local File Safe Preview & Stream ---------------------

MAX_INLINE_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB auto-inline image cap
MAX_TEXT_PREVIEW_BYTES = 256 * 1024       # 256 KB drawer text/markdown preview cap
LOCAL_STREAM_CHUNK = 65536                # 64 KB constant-memory stream buffer
PDF_RENDER_SEM = threading.BoundedSemaphore(2)

LOCAL_FILE_DENY_NAMES: set[str] = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker",
    "passcode",
    "tunnel.env",
    ".credentials.json",
    "auth.json",
    ".claude.json",
    ".netrc",
    "cookies.sqlite",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
}

LOCAL_IMAGE_EXTS: set[str] = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico"}
LOCAL_MARKDOWN_EXTS: set[str] = {".md", ".markdown", ".mdx"}
LOCAL_CODE_LANG_MAP: dict[str, str] = {
    ".tex": "latex",
    ".bib": "bibtex",
    ".sty": "latex",
    ".cls": "latex",
    ".py": "python",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".js": "javascript",
    ".mjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".jsx": "javascript",
    ".json": "json",
    ".jsonl": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "ini",
    ".ini": "ini",
    ".cfg": "ini",
    ".conf": "ini",
    ".html": "xml",
    ".xml": "xml",
    ".css": "css",
    ".sql": "sql",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cc": "cpp",
    ".cu": "cpp",
    ".cuh": "cpp",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".rb": "ruby",
    ".r": "r",
    ".csv": "plaintext",
    ".tsv": "plaintext",
    ".txt": "plaintext",
    ".log": "plaintext",
    ".diff": "diff",
    ".patch": "diff",
}

LOCAL_MIME_OVERRIDES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".pdf": "application/pdf",
    ".md": "text/markdown; charset=utf-8",
    ".tex": "text/plain; charset=utf-8",
    ".py": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".zip": "application/zip",
}


def _normalize_raw_local_path(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("file://"):
        parsed = urllib.parse.urlsplit(s)
        s = urllib.parse.unquote(parsed.path or "")
    else:
        # Strip #L10-L20 fragment or query if present
        s = s.split("#", 1)[0].split("?", 1)[0]
        s = urllib.parse.unquote(s)
    if s.startswith("~"):
        s = str(Path(s).expanduser())
    return s.strip()


def _get_allowed_local_roots(manager: SessionManager) -> list[Path]:
    roots: list[Path] = []

    def _add(p: Path) -> None:
        try:
            rp = p.expanduser().resolve()
            if rp not in roots:
                roots.append(rp)
        except Exception:
            pass

    home = Path.home()
    _add(home)
    _add(Path("/tmp"))
    uname = home.name
    if uname:
        for cand in (Path(f"/mnt/nvme0/{uname}"), Path(f"/mnt/{uname}"), Path(f"/data/{uname}")):
            if cand.exists():
                _add(cand)
    for pd in get_preset_dirs():
        p_val = pd.get("path") if isinstance(pd, dict) else pd
        if p_val:
            _add(Path(str(p_val)))
    extra_env = os.environ.get("AGENTDECK_LOCAL_FILE_ROOTS", "").strip()
    if extra_env:
        for item in extra_env.split(":"):
            if item.strip():
                _add(Path(item.strip()))
    try:
        for s in (manager.list_sessions(force=False).get("sessions") or []):
            cwd = str(s.get("cwd") or "").strip()
            if cwd:
                _add(Path(cwd))
    except Exception:
        pass
    return roots


def resolve_safe_local_file(raw_path: str, manager: SessionManager) -> tuple[Path | None, str]:
    norm = _normalize_raw_local_path(raw_path)
    if not norm or not norm.startswith("/"):
        return None, "仅支持服务器本机绝对路径"
    try:
        real = Path(norm).resolve(strict=True)
    except FileNotFoundError:
        return None, "文件不存在或已被清理"
    except Exception:
        return None, "路径无法访问"

    if not real.is_file():
        return None, "目标不是普通文件"

    roots = _get_allowed_local_roots(manager)
    if not any(real.is_relative_to(r) for r in roots):
        return None, "路径不在允许的工作区白名单内"

    for part in real.parts:
        low = part.lower()
        if low in LOCAL_FILE_DENY_NAMES:
            return None, "已拦截敏感凭证或配置路径"
    fname_low = real.name.lower()
    if (
        fname_low == ".env"
        or fname_low.startswith(".env.")
        or fname_low.endswith((".pem", ".key", ".p12", ".pfx"))
    ):
        return None, "已拦截敏感密钥文件"

    return real, ""


def _guess_local_mime(fpath: Path) -> str:
    ext = fpath.suffix.lower()
    if ext in LOCAL_MIME_OVERRIDES:
        return LOCAL_MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(fpath.name)
    return guessed or "application/octet-stream"


def _has_pdf_rasterizer() -> bool:
    return bool(shutil.which("mutool") or shutil.which("pdftoppm"))


def _get_pdf_page_count(pdf_path: Path) -> int:
    mutool = shutil.which("mutool")
    if mutool:
        try:
            proc = subprocess.run(
                [mutool, "show", str(pdf_path), "trailer/Root/Pages/Count"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            val = (proc.stdout or "").strip()
            if proc.returncode == 0 and val.isdigit() and int(val) > 0:
                return int(val)
        except Exception:
            pass
        try:
            proc2 = subprocess.run(
                [mutool, "info", "-M", str(pdf_path)],
                capture_output=True,
                text=True,
                timeout=2.5,
            )
            m = re.search(r"^Pages:\s*(\d+)", proc2.stdout or "", re.MULTILINE)
            if m:
                return max(1, int(m.group(1)))
        except Exception:
            pass
    # Lightweight header/body scan fallback (bounded to first 4 MB)
    try:
        with pdf_path.open("rb") as f:
            sample = f.read(4 * 1024 * 1024)
        counts = [int(x) for x in re.findall(rb"/Count\s+(\d+)", sample) if x.isdigit()]
        if counts:
            return max(1, max(counts))
    except Exception:
        pass
    return 1


def _render_pdf_page_png(pdf_path: Path, page: int, dpi: int = 180) -> bytes | None:
    page = max(1, min(page, 2000))
    dpi = max(72, min(dpi, 240))
    if not PDF_RENDER_SEM.acquire(timeout=6.0):
        return None
    try:
        mutool = shutil.which("mutool")
        if mutool:
            proc = subprocess.run(
                [mutool, "draw", "-q", "-F", "png", "-r", str(dpi), "-o", "-", str(pdf_path), str(page)],
                capture_output=True,
                timeout=8.0,
            )
            if proc.returncode == 0 and proc.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
                return proc.stdout
        pdftoppm = shutil.which("pdftoppm")
        if pdftoppm:
            proc = subprocess.run(
                [pdftoppm, "-png", "-r", str(dpi), "-f", str(page), "-l", str(page), "-singlefile", str(pdf_path)],
                capture_output=True,
                timeout=8.0,
            )
            if proc.returncode == 0 and proc.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
                return proc.stdout
        return None
    except Exception:
        return None
    finally:
        PDF_RENDER_SEM.release()


# ----------------------------- HTTP Server -------------------------------


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_handler(
    manager: SessionManager,
    res_mon: ResourceMonitor,
    updater: UpdateManager,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep journal logs concise (only errors or auth events)
            pass

        def _send_json(
            self,
            obj: Any,
            status: int = HTTPStatus.OK,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers:
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(
            self,
            data: bytes,
            content_type: str,
            cache_control: str = "no-cache",
            status: int = HTTPStatus.OK,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            for k, v in (extra_headers or []):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _stream_local_file(
            self,
            fpath: Path,
            download: bool = False,
            inline_img: bool = False,
        ) -> None:
            try:
                st = fpath.stat()
            except OSError:
                self._send_json({"ok": False, "error": "not_found"}, HTTPStatus.NOT_FOUND)
                return

            fsize = st.st_size
            if inline_img and fsize > MAX_INLINE_IMAGE_BYTES:
                self._send_json(
                    {"ok": False, "error": "image_too_large", "size": fsize},
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return

            etag = f'"{st.st_mtime_ns:x}-{fsize:x}"'
            inm = (self.headers.get("If-None-Match") or "").strip()
            if inm and inm == etag and not self.headers.get("Range"):
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "private, no-cache")
                self.end_headers()
                return

            ctype = _guess_local_mime(fpath)
            disp_type = "attachment" if download else "inline"
            fname = fpath.name
            quoted = urllib.parse.quote(fname)
            ascii_fb = re.sub(r"[^A-Za-z0-9._-]", "_", fname) or "file"
            cd_val = f'{disp_type}; filename="{ascii_fb}"; filename*=UTF-8\'\'{quoted}'

            start = 0
            end = max(0, fsize - 1)
            status = HTTPStatus.OK
            rng = (self.headers.get("Range") or "").strip()
            if rng.startswith("bytes=") and fsize > 0:
                m = re.match(r"^bytes=(\d*)-(\d*)$", rng)
                if m:
                    s_str, e_str = m.group(1), m.group(2)
                    if s_str and e_str:
                        start, end = int(s_str), min(int(e_str), fsize - 1)
                    elif s_str:
                        start = int(s_str)
                    elif e_str:
                        start = max(0, fsize - int(e_str))
                    if 0 <= start <= end < fsize:
                        status = HTTPStatus.PARTIAL_CONTENT
                    else:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{fsize}")
                        self.end_headers()
                        return

            length = (end - start + 1) if fsize > 0 else 0
            try:
                with fpath.open("rb") as f:
                    if start > 0:
                        f.seek(start)
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(length))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "private, no-cache")
                    self.send_header("Content-Disposition", cd_val)
                    if status == HTTPStatus.PARTIAL_CONTENT:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{fsize}")
                    if fpath.suffix.lower() == ".svg":
                        self.send_header(
                            "Content-Security-Policy",
                            "default-src 'none'; style-src 'unsafe-inline'; img-src data:",
                        )
                    self.end_headers()
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(LOCAL_STREAM_CHUNK, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError:
                pass

        def _require_auth(self) -> bool:
            ok_email, _cf_email, email_err = check_cf_email_policy(self.headers)
            if not ok_email:
                self._send_json({"error": "forbidden", "message": email_err}, HTTPStatus.FORBIDDEN)
                return False
            if is_authenticated(self.headers):
                return True
            self._send_json({"error": "unauthorized", "auth_required": True}, HTTPStatus.UNAUTHORIZED)
            return False

        def _require_write_auth(self) -> tuple[bool, str]:
            if not self._require_auth():
                return False, ""
            via_cf = bool(self.headers.get("Cf-Connecting-Ip") or self.headers.get("Cf-Ray"))
            cf_email = (self.headers.get("Cf-Access-Authenticated-User-Email") or "").strip()
            has_passcode = bool(load_passcode())
            if via_cf and not cf_email and not has_passcode:
                self._send_json(
                    {
                        "ok": False,
                        "error": "未配置访问口令且未启用 Cloudflare Access，已拒绝公网写入操作",
                    },
                    HTTPStatus.FORBIDDEN,
                )
                return False, ""
            return True, cf_email or "local"

        def _resolve_session(
            self, qs: dict[str, list[str]], body: dict[str, Any] | None = None
        ) -> SessionRuntime | None:
            sid = (qs.get("session", [""])[0] or "").strip()
            if not sid and isinstance(body, dict):
                sid = str(body.get("session") or "").strip()
            rt = manager.get_session(sid)
            if rt is None:
                err_code = "no_sessions" if manager.session_count() == 0 else "session_not_found"
                self._send_json(
                    {"ok": False, "error": err_code, "session": sid},
                    HTTPStatus.NOT_FOUND,
                )
                return None
            return rt

        def do_HEAD(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/login":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 4096:
                        self._send_json({"error": "bad_request"}, HTTPStatus.BAD_REQUEST)
                        return
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    supplied = str(body.get("passcode") or "").strip()
                except Exception:
                    self._send_json({"error": "invalid_json"}, HTTPStatus.BAD_REQUEST)
                    return

                expected_pw = load_passcode()
                if not expected_pw or hmac.compare_digest(supplied, expected_pw):
                    tok = make_auth_token(expected_pw) if expected_pw else "open"
                    is_https = self.headers.get("X-Forwarded-Proto", "") == "https"
                    cookie = (
                        f"{COOKIE_NAME}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
                        + ("; Secure" if is_https else "")
                    )
                    self._send_json({"ok": True}, extra_headers=[("Set-Cookie", cookie)])
                else:
                    time.sleep(0.35)
                    self._send_json({"ok": False, "error": "口令错误"}, HTTPStatus.UNAUTHORIZED)
                return

            if parsed.path == "/api/logout":
                cookie = f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                self._send_json({"ok": True}, extra_headers=[("Set-Cookie", cookie)])
                return

            if parsed.path == "/api/upload":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if length <= 0:
                    self._send_json({"ok": False, "error": "上传内容为空"}, HTTPStatus.BAD_REQUEST)
                    return
                if length > MAX_UPLOAD_BYTES:
                    self._send_json(
                        {"ok": False, "error": f"文件过大（上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB）"},
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    )
                    return
                try:
                    raw = self.rfile.read(length)
                    orig_name = urllib.parse.unquote(self.headers.get("X-Filename", "upload"))
                    ctype = self.headers.get("Content-Type", "")
                    res = save_uploaded_file(raw, orig_name, ctype)
                    print(
                        f"[agentdeck] uploaded file={res['saved_name']} bytes={res['size']} img={res['is_image']} actor={actor or 'local'}",
                        flush=True,
                    )
                    self._send_json(res, HTTPStatus.OK)
                except ValueError as ve:
                    self._send_json({"ok": False, "error": str(ve)}, HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"保存附件失败: {str(exc)[:100]}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if parsed.path == "/api/update/apply":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                code, res = updater.apply(actor=actor)
                self._send_json(res, code)
                return

            if parsed.path == "/api/sessions/create":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 8192:
                        self._send_json({"ok": False, "error": "请求体积异常"}, HTTPStatus.BAD_REQUEST)
                        return
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json({"ok": False, "error": "无效 JSON"}, HTTPStatus.BAD_REQUEST)
                    return
                code, res = manager.create_session(
                    name=str(body.get("name") or ""),
                    provider=str(body.get("provider") or "claude"),
                    cwd=str(body.get("cwd") or ""),
                    permission_mode=str(body.get("permission_mode") or "default"),
                    actor=actor,
                )
                self._send_json(res, code)
                return

            if parsed.path == "/api/sessions/close":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 4096:
                        self._send_json({"ok": False, "error": "请求体积异常"}, HTTPStatus.BAD_REQUEST)
                        return
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json({"ok": False, "error": "无效 JSON"}, HTTPStatus.BAD_REQUEST)
                    return
                code, res = manager.close_session(
                    session_id=str(body.get("session") or ""),
                    actor=actor,
                )
                self._send_json(res, code)
                return

            if parsed.path == "/api/send":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 65536:
                        self._send_json({"ok": False, "error": "请求体积异常"}, HTTPStatus.BAD_REQUEST)
                        return
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json({"ok": False, "error": "无效 JSON"}, HTTPStatus.BAD_REQUEST)
                    return
                rt = self._resolve_session(qs, body)
                if rt is None:
                    return
                idx = rt.ensure_index()
                mode = str(body.get("mode") or "text")
                text = str(body.get("text") or "")
                msg_id = str(body.get("msg_id") or "")[:64]
                raw_atts = body.get("attachments")
                atts = raw_atts if isinstance(raw_atts, list) else []
                code, res = rt.tmux_cache.send_message(
                    mode=mode, text=text, msg_id=msg_id, actor=actor, attachments=atts
                )
                if code == HTTPStatus.OK:
                    time.sleep(0.15)
                    idx.sync_once(broadcast=True)
                if isinstance(res, dict) and isinstance(res.get("composer"), dict):
                    res["composer"]["queue"] = idx.get_human_queue()
                self._send_json(res, code)
                return

            if parsed.path == "/api/send-now":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                body = {}
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if 0 < length <= 4096:
                        body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    body = {}
                rt = self._resolve_session(qs, body if isinstance(body, dict) else None)
                if rt is None:
                    return
                idx = rt.ensure_index()
                idx.sync_once(broadcast=False)
                has_q = len(idx.get_human_queue()) > 0
                code, res = rt.tmux_cache.send_now(has_queued_human=has_q, actor=actor)
                if code == HTTPStatus.OK:
                    idx.sync_once(broadcast=True)
                if isinstance(res, dict) and isinstance(res.get("composer"), dict):
                    res["composer"]["queue"] = idx.get_human_queue()
                self._send_json(res, code)
                return

            if parsed.path == "/api/effort":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 4096:
                        self._send_json({"ok": False, "error": "请求体积异常"}, HTTPStatus.BAD_REQUEST)
                        return
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json({"ok": False, "error": "无效 JSON"}, HTTPStatus.BAD_REQUEST)
                    return
                rt = self._resolve_session(qs, body)
                if rt is None:
                    return
                idx = rt.ensure_index()
                level = str(body.get("level") or "").strip().lower()
                code, res = rt.tmux_cache.set_effort(level=level, actor=actor)
                if code == HTTPStatus.OK:
                    idx.sync_once(broadcast=False)
                if isinstance(res, dict):
                    if isinstance(res.get("composer"), dict):
                        rt.update_state_from_inspect(res["composer"])
                        res["composer"]["queue"] = idx.get_human_queue()
                    res["claude"] = idx.get_claude_status()
                self._send_json(res, code)
                return

            if parsed.path == "/api/model":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 4096:
                        self._send_json({"ok": False, "error": "请求体积异常"}, HTTPStatus.BAD_REQUEST)
                        return
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json({"ok": False, "error": "无效 JSON"}, HTTPStatus.BAD_REQUEST)
                    return
                rt = self._resolve_session(qs, body)
                if rt is None:
                    return
                idx = rt.ensure_index()
                model_id = str(body.get("model") or "").strip()
                effort_lv = str(body.get("effort") or "").strip().lower()
                code, res = rt.tmux_cache.set_model(model_id=model_id, actor=actor, effort=effort_lv)
                if code == HTTPStatus.OK:
                    idx.sync_once(broadcast=False)
                if isinstance(res, dict):
                    if isinstance(res.get("composer"), dict):
                        rt.update_state_from_inspect(res["composer"])
                        res["composer"]["queue"] = idx.get_human_queue()
                    res["claude"] = idx.get_claude_status()
                self._send_json(res, code)
                return

            if parsed.path == "/api/clear-draft":
                ok_auth, _actor = self._require_write_auth()
                if not ok_auth:
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                body = {}
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if 0 < length <= 4096:
                        body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    body = {}
                rt = self._resolve_session(qs, body if isinstance(body, dict) else None)
                if rt is None:
                    return
                code, res = rt.tmux_cache.clear_draft()
                self._send_json(res, code)
                return

            if parsed.path == "/api/permission":
                ok_auth, actor = self._require_write_auth()
                if not ok_auth:
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 16384:
                        self._send_json({"ok": False, "error": "请求体积异常"}, HTTPStatus.BAD_REQUEST)
                        return
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json({"ok": False, "error": "无效 JSON"}, HTTPStatus.BAD_REQUEST)
                    return
                rt = self._resolve_session(qs, body)
                if rt is None:
                    return
                p_hash = str(body.get("prompt_hash") or "").strip()
                action = str(body.get("action") or "select").strip()
                opt_idx = body.get("option_index")
                if opt_idx is not None:
                    try:
                        opt_idx = int(opt_idx)
                    except (TypeError, ValueError):
                        opt_idx = None
                reply_text = str(body.get("reply_text") or "")
                code, res = rt.tmux_cache.respond_permission(
                    prompt_hash=p_hash,
                    action=action,
                    option_index=opt_idx,
                    reply_text=reply_text,
                    actor=actor,
                )
                self._send_json(res, code)
                return

            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            # Static entry & vendor assets (always accessible so login UI renders cleanly)
            if path in ("/", "/index.html"):
                html_path = STATIC_DIR / "index.html"
                if not html_path.is_file():
                    self._send_json({"error": "missing index.html"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_bytes(
                    html_path.read_bytes(),
                    "text/html; charset=utf-8",
                    cache_control="no-store, no-cache, must-revalidate",
                )
                return

            if path.startswith("/vendor/"):
                rel = urllib.parse.unquote(path[len("/vendor/"):]).lstrip("/")
                vendor_root = (STATIC_DIR / "vendor").resolve()
                vpath = (vendor_root / rel).resolve()
                if not rel or not vpath.is_relative_to(vendor_root) or not vpath.is_file():
                    self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
                    return
                suf = vpath.suffix.lower()
                ctype = (
                    "application/javascript; charset=utf-8"
                    if suf == ".js"
                    else "text/css; charset=utf-8"
                    if suf == ".css"
                    else "font/woff2"
                    if suf == ".woff2"
                    else "font/woff"
                    if suf == ".woff"
                    else "font/ttf"
                    if suf == ".ttf"
                    else "application/octet-stream"
                )
                self._send_bytes(
                    vpath.read_bytes(), ctype, cache_control="public, max-age=604800"
                )
                return

            if path == "/api/health":
                self._send_json(
                    {
                        "ok": True,
                        "version": APP_VERSION,
                        "rss_mb": get_rss_mb(),
                        "sse_clients": manager.total_sse_clients(),
                        "sessions": manager.session_count(),
                    }
                )
                return

            if path == "/api/auth-check":
                ok_email, _cf_email, email_err = check_cf_email_policy(self.headers)
                if not ok_email:
                    self._send_json({"error": "forbidden", "message": email_err}, HTTPStatus.FORBIDDEN)
                    return
                self._send_json(
                    {
                        "authenticated": is_authenticated(self.headers),
                        "auth_required": bool(load_passcode()),
                        "title": SESSION_TITLE or "AgentDeck",
                        "version": APP_VERSION,
                        "default_session": manager.default_session_id,
                        "home_dir": str(Path.home().resolve()),
                        "preset_dirs": get_preset_dirs(),
                        "installed_providers": manager.installed_providers(),
                    }
                )
                return

            # All data APIs require authentication
            if not self._require_auth():
                return

            if path == "/api/local-file":
                raw_p = (qs.get("path", [""])[0] or "").strip()
                dl = (qs.get("download", ["0"])[0] == "1")
                inline_img = (qs.get("inline_img", ["0"])[0] == "1")
                fpath, err = resolve_safe_local_file(raw_p, manager)
                if fpath is None:
                    self._send_json({"ok": False, "error": err}, HTTPStatus.NOT_FOUND)
                    return
                self._stream_local_file(fpath, download=dl, inline_img=inline_img)
                return

            if path == "/api/local-preview-meta":
                raw_p = (qs.get("path", [""])[0] or "").strip()
                fpath, err = resolve_safe_local_file(raw_p, manager)
                if fpath is None:
                    self._send_json({"ok": False, "error": err}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    st = fpath.stat()
                except OSError:
                    self._send_json({"ok": False, "error": "文件无法读取"}, HTTPStatus.NOT_FOUND)
                    return
                ext = fpath.suffix.lower()
                fsize = st.st_size
                base_info: dict[str, Any] = {
                    "ok": True,
                    "name": fpath.name,
                    "path": str(fpath),
                    "ext": ext,
                    "size": fsize,
                    "mtime": int(st.st_mtime),
                }
                if ext in LOCAL_IMAGE_EXTS:
                    base_info["kind"] = "image"
                    self._send_json(base_info)
                    return
                if ext == ".pdf":
                    base_info["kind"] = "pdf"
                    base_info["page_count"] = _get_pdf_page_count(fpath)
                    base_info["can_rasterize"] = _has_pdf_rasterizer()
                    self._send_json(base_info)
                    return
                is_md = ext in LOCAL_MARKDOWN_EXTS
                is_code = ext in LOCAL_CODE_LANG_MAP or fpath.name in ("Makefile", "Dockerfile", "README", "LICENSE")
                if is_md or is_code:
                    try:
                        with fpath.open("rb") as f:
                            sample = f.read(MAX_TEXT_PREVIEW_BYTES + 1)
                    except OSError:
                        self._send_json({"ok": False, "error": "读取失败"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                        return
                    truncated = len(sample) > MAX_TEXT_PREVIEW_BYTES
                    if truncated:
                        sample = sample[:MAX_TEXT_PREVIEW_BYTES]
                    # Reject accidental binary disguised with text extension
                    if b"\x00" in sample[:4096]:
                        base_info["kind"] = "binary"
                        self._send_json(base_info)
                        return
                    text = sample.decode("utf-8", errors="replace")
                    base_info["kind"] = "markdown" if is_md else "code"
                    base_info["lang"] = "markdown" if is_md else LOCAL_CODE_LANG_MAP.get(ext, "plaintext")
                    base_info["content"] = text
                    base_info["truncated"] = truncated
                    base_info["preview_limit_kb"] = MAX_TEXT_PREVIEW_BYTES // 1024
                    self._send_json(base_info)
                    return

                base_info["kind"] = "binary"
                self._send_json(base_info)
                return

            if path == "/api/local-pdf-page":
                raw_p = (qs.get("path", [""])[0] or "").strip()
                try:
                    page = int(qs.get("page", ["1"])[0] or 1)
                except ValueError:
                    page = 1
                try:
                    dpi = int(qs.get("dpi", ["180"])[0] or 180)
                except ValueError:
                    dpi = 180
                fpath, err = resolve_safe_local_file(raw_p, manager)
                if fpath is None or fpath.suffix.lower() != ".pdf":
                    self._send_json({"ok": False, "error": err or "不是 PDF 文件"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    st = fpath.stat()
                except OSError:
                    self._send_json({"ok": False, "error": "文件不存在"}, HTTPStatus.NOT_FOUND)
                    return
                etag = f'"pdfp-{st.st_mtime_ns:x}-{st.st_size:x}-{page}-{dpi}"'
                if (self.headers.get("If-None-Match") or "").strip() == etag:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "private, no-cache")
                    self.end_headers()
                    return
                png_bytes = _render_pdf_page_png(fpath, page=page, dpi=dpi)
                if png_bytes is None:
                    self._send_json({"ok": False, "error": "PDF 单页渲染失败"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_bytes(
                    png_bytes,
                    "image/png",
                    cache_control="private, no-cache",
                    extra_headers=[("ETag", etag)],
                )
                return

            if path == "/api/sessions":
                force = (qs.get("force", ["0"])[0] == "1")
                self._send_json(manager.list_sessions(force=force))
                return

            if path == "/api/dirs":
                prefix = (qs.get("prefix", [""])[0] or "").strip()
                self._send_json(suggest_directories(prefix))
                return

            if path == "/api/update/status":
                force = (qs.get("force", ["0"])[0] == "1")
                self._send_json(updater.check(force=force))
                return

            if path == "/api/providers":
                force = (qs.get("force", ["0"])[0] == "1")
                self._send_json(manager.check_providers(force=force))
                return

            rt = self._resolve_session(qs)
            if rt is None:
                return

            if path == "/api/meta":
                idx = rt.ensure_index()
                if rt.provider in ("agy", "codex") and rt.alive and not rt._latest_status_info:
                    try:
                        rt.update_state_from_inspect(rt.tmux_cache.inspect(force=False))
                    except Exception:
                        pass
                m = idx.get_meta()
                m["resources"] = res_mon.snapshot(rt)
                ag = rt.agent_mon.list_agents(limit=24, force=False)
                m["agents_running"] = ag.get("running_count", 0)
                m["agents_total"] = ag.get("total_count", 0)
                m["sessions_count"] = manager.session_count()
                m["alive"] = rt.alive
                self._send_json(m)
                return

            if path == "/api/resources":
                self._send_json(res_mon.snapshot(rt))
                return

            if path == "/api/agents":
                force = (qs.get("force", ["0"])[0] == "1")
                limit = max(1, min(int(qs.get("limit", ["24"])[0] or 24), 60))
                self._send_json(rt.agent_mon.list_agents(limit=limit, force=force))
                return

            if path == "/api/agent-detail":
                src = (qs.get("source", ["external"])[0] or "external").strip()
                aid = (qs.get("id", [""])[0] or "").strip()
                tab = (qs.get("tab", ["final"])[0] or "final").strip()
                det = rt.agent_mon.get_detail(src, aid, tab)
                if det is None:
                    self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
                else:
                    self._send_json(det)
                return

            if path == "/api/status":
                st = rt.tmux_cache.get()
                st["session_id"] = rt.session_id
                st["rss_mb"] = get_rss_mb()
                st["sse_clients"] = rt.broker.count()
                self._send_json(st)
                return

            if path == "/api/composer":
                idx = rt.ensure_index()
                force = (qs.get("force", ["0"])[0] == "1")
                if force:
                    idx.sync_once(broadcast=False)
                st = rt.tmux_cache.inspect(force=force)
                rt.update_state_from_inspect(st)
                idx.prune_stale_queue_if_idle(st.get("state", ""), st.get("lines") or [])
                self._send_json(
                    {
                        "session_id": rt.session_id,
                        "enabled": st.get("enabled", False),
                        "ready": st.get("ready", False),
                        "state": st.get("state", "unknown"),
                        "pane_cmd": st.get("pane_cmd", ""),
                        "draft": st.get("draft", ""),
                        "suggestion": st.get("suggestion", ""),
                        "permission": st.get("permission"),
                        "error": st.get("error", ""),
                        "summary": st.get("summary", ""),
                        "busy_started_at": st.get("busy_started_at"),
                        "queue": idx.get_human_queue(),
                        "captured_at": st.get("captured_at", ""),
                    }
                )
                return

            if path == "/api/events":
                idx = rt.ensure_index()
                mode = (qs.get("mode", ["all"])[0] or "all").strip()
                if mode not in ("all", "human", "digest"):
                    mode = "all"
                show_tools = (qs.get("show_tools", ["1"])[0] != "0")
                limit = int(qs.get("limit", ["80"])[0] or 80)
                before_id = int(qs["before_id"][0]) if "before_id" in qs and qs["before_id"][0] else None
                after_id = int(qs["after_id"][0]) if "after_id" in qs and qs["after_id"][0] else None
                q = (qs.get("q", [""])[0] or "").strip()
                data = idx.query_events(
                    mode=mode,
                    show_tools=show_tools,
                    before_id=before_id,
                    after_id=after_id,
                    limit=limit,
                    q=q,
                )
                data["session_id"] = rt.session_id
                self._send_json(data)
                return

            m_det = re.fullmatch(r"/api/detail/(\d+)", path)
            if m_det:
                det = rt.ensure_index().get_detail(int(m_det.group(1)))
                if det is None:
                    self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
                else:
                    self._send_json(det)
                return

            m_img = re.fullmatch(r"/api/image/(\d+)/(\d+)", path)
            if m_img:
                res = rt.ensure_index().get_image(int(m_img.group(1)), int(m_img.group(2)))
                if res is None:
                    self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
                else:
                    mtype, raw = res
                    self._send_bytes(raw, mtype, cache_control="private, max-age=86400")
                return

            m_sf = re.fullmatch(r"/api/sent-file/(\d+)/(\d+)", path)
            if m_sf:
                res = rt.ensure_index().get_sent_file(int(m_sf.group(1)), int(m_sf.group(2)))
                if res is None:
                    self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
                else:
                    mtype, fname, raw = res
                    dl = (qs.get("download", ["0"])[0] == "1")
                    disp_type = "attachment" if dl else "inline"
                    quoted = urllib.parse.quote(fname)
                    ascii_fb = re.sub(r"[^A-Za-z0-9._-]", "_", fname) or "file"
                    extra = [
                        ("Content-Disposition", f'{disp_type}; filename="{ascii_fb}"; filename*=UTF-8\'\'{quoted}')
                    ]
                    self._send_bytes(
                        raw,
                        mtype,
                        cache_control="private, max-age=300",
                        extra_headers=extra,
                    )
                return

            if path == "/api/stream":
                self._handle_sse(rt)
                return

            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

        def _handle_sse(self, rt: SessionRuntime) -> None:
            idx = rt.ensure_index()
            self.connection.settimeout(10.0)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            cid, q = rt.broker.subscribe()
            try:
                hello = {
                    "session_id": rt.session_id,
                    "newest_id": idx.newest_event_id,
                    "last_ts": idx.last_ts,
                    "file_size": idx.file_size,
                }
                self.wfile.write(
                    f"event: hello\ndata: {json.dumps(hello, ensure_ascii=False)}\n\n".encode("utf-8")
                )
                self.wfile.flush()

                while True:
                    try:
                        msg = q.get(timeout=15.0)
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    if msg == "__CLOSE__":
                        break
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                pass
            finally:
                rt.broker.unsubscribe(cid)

    return Handler


def suggest_directories(prefix: str, limit: int = 20) -> dict[str, Any]:
    """Read-only directory prefix autocomplete strictly scoped to $HOME and /tmp."""
    home_dir = Path.home().resolve()
    tmp_dir = Path("/tmp").resolve()

    def _allowed(p: Path) -> bool:
        try:
            rp = p.resolve()
            return (
                rp == home_dir
                or rp.is_relative_to(home_dir)
                or rp == tmp_dir
                or rp.is_relative_to(tmp_dir)
            )
        except Exception:
            return False

    raw = (prefix or "").strip()
    if not raw or raw == "~":
        expanded = str(home_dir)
        trailing_slash = True
    else:
        trailing_slash = raw.endswith("/")
        if raw.startswith("~/"):
            expanded = str(home_dir / raw[2:])
        elif raw == "/tmp" or raw == "/tmp/":
            expanded = str(tmp_dir)
        else:
            expanded = os.path.expanduser(raw)

    try:
        p = Path(expanded)
    except Exception:
        return {"exact_dir": False, "resolved": "", "items": []}

    exact_dir = False
    resolved_str = ""
    try:
        rp = p.resolve()
        if _allowed(rp) and rp.is_dir():
            exact_dir = True
            resolved_str = str(rp)
    except Exception:
        pass

    # Decide which parent directory to scan and what prefix to filter by
    if trailing_slash:
        scan_dir = p
        needle = ""
    else:
        scan_dir = p.parent
        needle = p.name

    # If the user typed an exact directory with no trailing slash (e.g. ~/myproject),
    # check if any other siblings share the prefix; if not, show its children directly for easy drill-down!
    items: list[dict[str, Any]] = []

    def _scan(base_dir: Path, pref: str) -> list[dict[str, Any]]:
        if not _allowed(base_dir) or not base_dir.is_dir():
            return []
        show_hidden = pref.startswith(".")
        pref_low = pref.lower()
        found: list[tuple[int, str, str]] = []
        try:
            with os.scandir(base_dir) as it:
                for entry in it:
                    name = entry.name
                    if not show_hidden and name.startswith("."):
                        continue
                    if pref and not name.lower().startswith(pref_low):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=True):
                            continue
                        full = Path(entry.path).resolve()
                        if not _allowed(full):
                            continue
                    except OSError:
                        continue
                    # Exact-case prefix matches sort ahead of case-insensitive matches
                    rank = 0 if (not pref or name.startswith(pref)) else 1
                    found.append((rank, name.lower(), str(full)))
        except OSError:
            return []
        found.sort(key=lambda x: (x[0], x[1]))
        out: list[dict[str, Any]] = []
        for _, _, full_s in found[:limit]:
            disp = full_s
            h_str = str(home_dir)
            if disp == h_str:
                disp = "~"
            elif disp.startswith(h_str + "/"):
                disp = "~" + disp[len(h_str) :]
            out.append({"path": full_s, "label": disp, "name": Path(full_s).name})
        return out

    items = _scan(scan_dir, needle)
    if exact_dir and not trailing_slash:
        # If the only sibling match is the directory itself, show its subdirectories for 1-tap drill-down
        non_self = [x for x in items if x["path"] != resolved_str]
        if not non_self:
            items = _scan(Path(resolved_str), "")

    return {
        "exact_dir": exact_dir,
        "resolved": resolved_str,
        "items": items,
    }


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    manager = SessionManager()
    res_mon = ResourceMonitor(manager)
    updater = UpdateManager(APP_DIR)
    manager.start()

    server = ReusableThreadingHTTPServer((HOST, PORT), make_handler(manager, res_mon, updater))

    def _shutdown(signum: int, _frame: Any) -> None:
        print(f"[agentdeck] signal {signum}, shutting down...", flush=True)
        manager.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(
        f"[agentdeck] v{APP_VERSION} listening on http://{HOST}:{PORT} "
        f"(sessions={manager.session_count()}, default={manager.default_session_id or 'none'})",
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        manager.stop()
        server.server_close()


if __name__ == "__main__":
    main()
