#!/usr/bin/env python3
"""
Agent adapter abstraction & read-only tmux session discovery for AgentDeck.

Supported CLI agents running inside tmux:
- ClaudeAdapter: Claude Code CLI (`claude`, ~/.claude/projects/)
- AgyAdapter:    Google Antigravity CLI (`agy`, ~/.gemini/antigravity-cli/)
- CodexAdapter:  OpenAI Codex CLI (`codex`, ~/.codex/sessions/ + state_*.sqlite)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SAFE_SESSION_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
HRULE_RE = re.compile(r"^[─━═\-]{16,}$")

# Agy CLI patterns
AGY_BRAILLE_SPIN_RE = re.compile(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]\s+(.+)$")
AGY_RUNNING_TOOL_RE = re.compile(r"^○\s+Running\b.*$")
AGY_STATUS_MODEL_RE = re.compile(
    r"^([^|]+?)(?:\s*\((Low|Medium|High|Xhigh|Max|Neon|Carbon|Argon)\))?\s*\|\s*[─━\s]+\s*"
    r"([0-9.]+[KMB]?)\s*/\s*([0-9.]+[KMB]?)\s*\(([0-9.]+)%\)",
    re.I,
)
AGY_QUOTA_RE = re.compile(
    r"5h:\s*[─━\s]+\s*([0-9.]+)%\s*rem\s*\|\s*([^|]+?)\s*\|\s*7d:\s*[─━\s]+\s*([0-9.]+)%\s*rem\s*\|\s*(.+)$",
    re.I,
)

# Codex CLI patterns
CODEX_BUSY_RE = re.compile(r"^[•◦●⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s+.*(?:esc to interrupt|working\b|running\b|thinking\b)", re.I)
CODEX_DONE_RE = re.compile(r"^(?:Worked|Completed|Ran)\s+for\s+\d+", re.I)
CODEX_STATUS_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*(?:\s+(?!(?:minimal|low|medium|high|xhigh|max|ultra)\b)[A-Za-z0-9][A-Za-z0-9._-]*)?)"
    r"(?:\s+(minimal|low|medium|high|xhigh|max|ultra))?\s*·\s*(/.+|~.*)$",
    re.I,
)
CODEX_MODEL_CHANGED_RE = re.compile(
    r"^[•◦●]\s*Model changed to\s+([A-Za-z0-9][A-Za-z0-9._-]*)(?:\s+(minimal|low|medium|high|xhigh|max|ultra))?\b",
    re.I,
)
CODEX_MAX_BANNER_RE = re.compile(r"(?:^|\s)M\s+A\s+X(?:\s|$)")
CODEX_ULTRA_BANNER_RE = re.compile(r"(?:^|\s)U\s+L\s+T\s+R\s+A(?:\s|$)")
CODEX_DIM_RE = re.compile(r"\x1b\[(?:2|90|38;5;24[0-9])m")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def sanitize_session_id(raw: str) -> str:
    s = SAFE_SESSION_ID_RE.sub("_", (raw or "").strip()).strip("._-")
    return (s or "session")[:80]


def _parse_token_abbrev(tok: str) -> int:
    s = (tok or "").strip().upper()
    if not s:
        return 0
    mult = 1.0
    if s.endswith("K"):
        mult = 1_000.0
        s = s[:-1]
    elif s.endswith("M"):
        mult = 1_000_000.0
        s = s[:-1]
    elif s.endswith("B"):
        mult = 1_000_000_000.0
        s = s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return 0


def find_cli_binary(name: str, env_key: str, extra_candidates: tuple[Path, ...] = ()) -> Path | None:
    """Locate a CLI executable from env override, PATH, or common user bin dirs."""
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
        p = Path(env_val).expanduser()
        if p.is_file():
            return p
    found = shutil.which(name)
    if found:
        return Path(found)
    home = Path.home()
    for cand in (
        *extra_candidates,
        home / ".local" / "bin" / name,
        home / "bin" / name,
        Path("/usr/local/bin") / name,
    ):
        if cand.is_file():
            return cand
    return None


@dataclass(frozen=True)
class TmuxPaneInfo:
    session_name: str
    window_index: int
    pane_index: int
    target: str
    command: str
    pid: int
    cwd: str
    window_name: str


def list_all_tmux_panes(timeout: float = 2.0) -> list[TmuxPaneInfo]:
    """Enumerate all live tmux panes for the current Linux user (read-only)."""
    fmt = (
        "#{session_name}\t#{window_index}\t#{pane_index}\t"
        "#{pane_current_command}\t#{pane_pid}\t#{pane_current_path}\t#{window_name}"
    )
    try:
        proc = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", fmt],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []

    panes: list[TmuxPaneInfo] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        sess, win_s, pane_s, cmd, pid_s, cwd = parts[:6]
        wname = parts[6] if len(parts) >= 7 else ""
        try:
            win_i = int(win_s)
            pane_i = int(pane_s)
            pid_i = int(pid_s)
        except ValueError:
            continue
        panes.append(
            TmuxPaneInfo(
                session_name=sess.strip(),
                window_index=win_i,
                pane_index=pane_i,
                target=f"{sess.strip()}:{win_i}.{pane_i}",
                command=cmd.strip(),
                pid=pid_i,
                cwd=cwd.strip(),
                window_name=wname.strip(),
            )
        )
    return panes


def _find_child_pids(parent_pid: int) -> list[int]:
    if parent_pid <= 0:
        return []
    children: list[int] = []
    task_dir = Path(f"/proc/{parent_pid}/task")
    try:
        if task_dir.is_dir():
            for tid_entry in task_dir.iterdir():
                cfile = tid_entry / "children"
                try:
                    raw = cfile.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if raw:
                    for tok in raw.split():
                        if tok.isdigit():
                            children.append(int(tok))
            if children:
                return children
    except OSError:
        pass
    return children


def _read_proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    if not raw:
        return []
    return [seg.decode("utf-8", errors="replace") for seg in raw.split(b"\x00") if seg]


def _read_proc_comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_proc_cwd(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ""


def _read_proc_env_var(pid: int, key: str) -> str:
    """Read ONLY a single non-sensitive config env var (e.g. CLAUDE_CONFIG_DIR)."""
    prefix = (key + "=").encode("utf-8")
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return ""
    for entry in raw.split(b"\x00"):
        if entry.startswith(prefix):
            return entry[len(prefix) :].decode("utf-8", errors="replace").strip()
    return ""


def _read_proc_fd_targets(pid: int) -> list[str]:
    targets: list[str] = []
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        if fd_dir.is_dir():
            for entry in fd_dir.iterdir():
                try:
                    targets.append(os.readlink(entry))
                except OSError:
                    continue
    except OSError:
        pass
    return targets


def _find_descendant_by_comm(root_pid: int, target_comms: set[str], max_depth: int = 3) -> int | None:
    if root_pid <= 0:
        return None
    queue: list[tuple[int, int]] = [(root_pid, 0)]
    seen: set[int] = set()
    while queue:
        pid, depth = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        comm = _read_proc_comm(pid).lower()
        if comm in target_comms:
            return pid
        if depth < max_depth:
            for cpid in _find_child_pids(pid):
                if cpid not in seen:
                    queue.append((cpid, depth + 1))
    return None


def _find_descendant_by_cmdline(root_pid: int, predicate: Any, max_depth: int = 3) -> int | None:
    if root_pid <= 0:
        return None
    queue: list[tuple[int, int]] = [(root_pid, 0)]
    seen: set[int] = set()
    while queue:
        pid, depth = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        cl = _read_proc_cmdline(pid)
        if cl and predicate(cl):
            return pid
        if depth < max_depth:
            for cpid in _find_child_pids(pid):
                if cpid not in seen:
                    queue.append((cpid, depth + 1))
    return None


# ----------------------------- Agy TUI Parsers ---------------------------


def parse_agy_statusline(plain_lines: list[str]) -> dict[str, Any]:
    info: dict[str, Any] = {}
    tail = plain_lines[-12:] if len(plain_lines) > 12 else plain_lines
    for ln in reversed(tail):
        s = ln.strip()
        if not s:
            continue
        if "model_display" not in info:
            m = AGY_STATUS_MODEL_RE.match(s)
            if m:
                raw_name = m.group(1).strip()
                paren = (m.group(2) or "").strip()
                paren_low = paren.lower()
                used_tok = _parse_token_abbrev(m.group(3))
                win_tok = _parse_token_abbrev(m.group(4)) or 1_000_000
                pct = round(float(m.group(5)), 1)
                if paren_low in ("low", "medium", "high", "xhigh", "max"):
                    model_disp = raw_name
                    eff = paren_low
                elif paren:
                    model_disp = f"{raw_name} ({paren})"
                    eff = ""
                else:
                    model_disp = raw_name
                    eff = ""
                info["model_display"] = model_disp
                info["model_id"] = re.sub(r"[^a-z0-9]+", "-", model_disp.lower()).strip("-")
                info["effort"] = eff
                info["ctx_used_tokens"] = used_tok
                info["ctx_window_tokens"] = win_tok
                info["ctx_used_pct"] = pct
        if "five_hour" not in info:
            mq = AGY_QUOTA_RE.match(s)
            if mq:
                rem5 = round(float(mq.group(1)), 1)
                rst5 = mq.group(2).strip()
                rem7 = round(float(mq.group(3)), 1)
                rst7 = mq.group(4).strip()
                info["five_hour"] = {
                    "used_pct": round(max(0.0, 100.0 - rem5), 1),
                    "remaining_pct": rem5,
                    "resets_at": rst5,
                }
                info["seven_day"] = {
                    "used_pct": round(max(0.0, 100.0 - rem7), 1),
                    "remaining_pct": rem7,
                    "resets_at": rst7,
                }
    return info


def parse_agy_permission_prompt(plain_lines: list[str]) -> dict[str, Any] | None:
    non_empty = [(i, ln.rstrip()) for i, ln in enumerate(plain_lines) if ln.strip()]
    if not non_empty:
        return None
    tail = non_empty[-40:]

    footer_pos = -1
    footer_text = ""
    for k in range(len(tail) - 1, -1, -1):
        s = tail[k][1].strip()
        if "↑/↓" in s and ("Navigate" in s or "Confirm" in s or "Amend" in s or "Select" in s):
            joined_tail = "\n".join(x[1] for x in tail[:k])
            if "Select login method" in joined_tail or "currently not signed in" in joined_tail:
                return None
            footer_pos = k
            footer_text = s
            break
    if footer_pos == -1:
        return None

    numbered_re = re.compile(r"^\s*(?:([>❯›▸])\s*)?(\d+)\.\s+(.+)$")
    arrow_re = re.compile(r"^\s*([>❯›▸])\s+(.+)$")
    unnumbered_re = re.compile(r"^\s{2,}(.+)$")

    options: list[dict[str, Any]] = []
    first_opt_k = footer_pos
    selected_idx = 0

    pending_wraps: list[str] = []
    k = footer_pos - 1
    min_k = max(0, footer_pos - 22)
    while k >= min_k:
        raw_ln = tail[k][1]
        s = raw_ln.strip()
        if HRULE_RE.match(s):
            break
        m = numbered_re.match(raw_ln)
        if m:
            is_sel = bool(m.group(1))
            num = int(m.group(2))
            label = m.group(3).strip()
            if pending_wraps:
                label = (label + " " + " ".join(reversed(pending_wraps))).strip()
                pending_wraps.clear()
            options.append(
                {"index": 0, "num": num, "label": label, "selected": is_sel, "free_text": False}
            )
            first_opt_k = k
            if num == 1:
                break
            k -= 1
            continue
        if options and not s.endswith("?") and not s.startswith("Requesting permission"):
            pending_wraps.append(s)
            if len(pending_wraps) > 4:
                break
            k -= 1
            continue
        break

    if options:
        options.reverse()
        for idx, opt in enumerate(options):
            opt["index"] = idx
            if opt["selected"]:
                selected_idx = idx
    else:
        k = footer_pos - 1
        found_arrow = False
        while k >= 0 and (footer_pos - k) <= 6:
            raw_ln = tail[k][1]
            s = raw_ln.strip()
            if HRULE_RE.match(s) or s.endswith("?") or s.endswith(":"):
                break
            ma = arrow_re.match(raw_ln)
            if ma:
                found_arrow = True
                options.append(
                    {"index": 0, "num": 0, "label": ma.group(2).strip(), "selected": True, "free_text": False}
                )
                first_opt_k = k
                k -= 1
                continue
            mu = unnumbered_re.match(raw_ln)
            if mu and len(mu.group(1).strip()) <= 80:
                options.append(
                    {"index": 0, "num": 0, "label": mu.group(1).strip(), "selected": False, "free_text": False}
                )
                first_opt_k = k
                k -= 1
                continue
            break
        if not found_arrow or len(options) < 2:
            return None
        options.reverse()
        for idx, opt in enumerate(options):
            opt["index"] = idx
            opt["num"] = idx + 1
            if opt["selected"]:
                selected_idx = idx

    if len(options) < 2:
        return None

    ctx_lines: list[str] = []
    for j in range(max(0, first_opt_k - 14), first_opt_k):
        s = tail[j][1].strip()
        if HRULE_RE.match(s):
            ctx_lines = []
            continue
        ctx_lines.append(tail[j][1].rstrip())

    title = "Antigravity 权限确认"
    for ln in ctx_lines:
        st = ln.strip()
        if st:
            title = st[:100]
            break

    stable_ctx = [
        re.sub(r"\bin\s+\d+:\d{2}\b", "in <T>", ln)
        if ("automatically" in ln.lower() or "timeout" in ln.lower() or "remaining" in ln.lower())
        else ln
        for ln in ctx_lines[-6:]
    ]
    sig_src = "\n".join(stable_ctx) + "|" + "|".join(o["label"] for o in options)
    h = hashlib.sha1(sig_src.encode("utf-8", errors="ignore")).hexdigest()[:10]
    return {
        "hash": h,
        "title": title,
        "context": "\n".join(ctx_lines).strip(),
        "options": options,
        "selected_idx": selected_idx,
        "footer": footer_text,
    }


def parse_agy_prompt_box(ansi_output: str) -> dict[str, Any]:
    ansi_lines = ansi_output.splitlines()
    plain_lines = [strip_ansi(l) for l in ansi_lines]
    hrule_indices = [i for i, l in enumerate(plain_lines) if HRULE_RE.match(l.strip())]

    top_rule = -1
    bot_rule = -1
    prompt_line_idx = -1

    for idx_pos in range(len(hrule_indices) - 1, 0, -1):
        b = hrule_indices[idx_pos]
        t = hrule_indices[idx_pos - 1]
        below_non_empty = [l.strip() for l in plain_lines[b + 1 :] if l.strip()]
        if len(below_non_empty) > 5:
            break
        below_joined = "\n".join(below_non_empty)
        if (
            "Requesting permission" in below_joined
            or "Run this command?" in below_joined
            or "↑/↓" in below_joined
        ):
            break
        if 1 <= (b - t - 1) <= 14:
            inner = [plain_lines[r].lstrip() for r in range(t + 1, b) if plain_lines[r].strip()]
            if any(ln.startswith(("○ ", "● ", "▸ ")) for ln in inner):
                continue
            for row in range(t + 1, b):
                s = plain_lines[row].lstrip()
                if s == ">" or s.startswith("> "):
                    top_rule = t
                    bot_rule = b
                    prompt_line_idx = row
                    break
            if prompt_line_idx != -1:
                break

    if prompt_line_idx == -1:
        return {
            "found": False,
            "draft": "",
            "suggestion": "",
            "above_prompt": plain_lines,
            "below_prompt": [],
            "plain_lines": plain_lines,
            "status_info": parse_agy_statusline(plain_lines),
        }

    draft_lines: list[str] = []
    for row in range(prompt_line_idx, bot_rule):
        pl = plain_lines[row]
        if row == prompt_line_idx:
            after = pl.lstrip()[1:]
            if after.startswith(" "):
                after = after[1:]
            draft_lines.append(after.rstrip())
        else:
            draft_lines.append(pl.rstrip())

    while draft_lines and not draft_lines[-1].strip():
        draft_lines.pop()
    draft = "\n".join(draft_lines).strip()
    below = plain_lines[bot_rule + 1 :]
    return {
        "found": True,
        "draft": draft,
        "suggestion": "",
        "above_prompt": plain_lines[:top_rule],
        "below_prompt": below,
        "plain_lines": plain_lines,
        "status_info": parse_agy_statusline(below or plain_lines),
    }


def detect_agy_run_state(above_prompt: list[str], below_prompt: list[str]) -> tuple[str, str]:
    non_empty = [l.strip() for l in above_prompt if l.strip()]
    tail = non_empty[-8:]
    for ln in reversed(tail):
        if ln.startswith("└ Tip:") or ln.startswith("⎿") or HRULE_RE.match(ln):
            continue
        if AGY_BRAILLE_SPIN_RE.match(ln):
            return "busy", ln
        if AGY_RUNNING_TOOL_RE.match(ln):
            return "busy", ln
        if ln.startswith("> ") or ln.startswith("● "):
            break
    return "idle", "idle"


# ----------------------------- Codex TUI Parsers -------------------------


def parse_codex_statusline(
    plain_lines: list[str], all_plain_lines: list[str] | None = None
) -> dict[str, Any]:
    """Parse model & effort from Codex CLI bottom status line (and MAX/ULTRA banner fallback)."""
    info: dict[str, Any] = {}
    tail = plain_lines[-8:] if len(plain_lines) > 8 else plain_lines
    for ln in reversed(tail):
        s = ln.strip()
        if not s:
            continue
        if "effort" not in info:
            if CODEX_MAX_BANNER_RE.search(ln):
                info["effort"] = "max"
            elif CODEX_ULTRA_BANNER_RE.search(ln):
                info["effort"] = "ultra"
        m = CODEX_STATUS_RE.match(s)
        if m:
            model_disp = m.group(1).strip()
            eff = (m.group(2) or "").strip().lower()
            info["model_display"] = model_disp
            info["model_id"] = re.sub(r"\s+", "-", model_disp.lower())
            if eff:
                info["effort"] = eff
            break

    # When MAX/ULTRA banner replaces the bottom statusline, recover model_id from recent `• Model changed to ...`
    if ("model_id" not in info or "effort" not in info) and all_plain_lines:
        non_empty = [l.strip() for l in all_plain_lines if l.strip()]
        for s in reversed(non_empty[-22:]):
            mc = CODEX_MODEL_CHANGED_RE.match(s)
            if mc:
                slug = mc.group(1).strip().lower()
                eff2 = (mc.group(2) or "").strip().lower()
                if "model_id" not in info:
                    info["model_id"] = slug
                    info.setdefault("model_display", slug)
                if eff2 and "effort" not in info:
                    info["effort"] = eff2
                break
    return info


def parse_codex_permission_prompt(plain_lines: list[str]) -> dict[str, Any] | None:
    """Detect Codex CLI approval prompts (numbered `1. Yes ...` / `2. ...` near bottom)."""
    non_empty = [(i, ln.rstrip()) for i, ln in enumerate(plain_lines) if ln.strip()]
    if not non_empty:
        return None
    tail = non_empty[-34:]

    footer_pos = -1
    footer_text = ""
    for k in range(len(tail) - 1, -1, -1):
        s = tail[k][1].strip()
        low = s.lower()
        if (
            ("enter to confirm" in low or "esc to cancel" in low or "press enter" in low)
            and ("↑" in s or "↓" in s or "esc" in low)
        ):
            footer_pos = k
            footer_text = s
            break
    if footer_pos == -1:
        return None

    numbered_re = re.compile(r"^\s*(?:([›>❯▸])\s*)?(\d+)\.\s+(.+)$")
    options: list[dict[str, Any]] = []
    first_opt_k = footer_pos
    selected_idx = 0
    pending_wraps: list[str] = []

    k = footer_pos - 1
    min_k = max(0, footer_pos - 18)
    while k >= min_k:
        raw_ln = tail[k][1]
        s = raw_ln.strip()
        if HRULE_RE.match(s):
            break
        m = numbered_re.match(raw_ln)
        if m:
            is_sel = bool(m.group(1))
            num = int(m.group(2))
            label = m.group(3).strip()
            if pending_wraps:
                label = (label + " " + " ".join(reversed(pending_wraps))).strip()
                pending_wraps.clear()
            options.append(
                {"index": 0, "num": num, "label": label, "selected": is_sel, "free_text": False}
            )
            first_opt_k = k
            if num == 1:
                break
            k -= 1
            continue
        if options and not s.endswith("?"):
            pending_wraps.append(s)
            if len(pending_wraps) > 3:
                break
            k -= 1
            continue
        break

    if len(options) < 2:
        return None
    options.reverse()
    for idx, opt in enumerate(options):
        opt["index"] = idx
        if opt["selected"]:
            selected_idx = idx

    ctx_lines: list[str] = []
    for j in range(max(0, first_opt_k - 12), first_opt_k):
        s = tail[j][1].strip()
        if HRULE_RE.match(s):
            ctx_lines = []
            continue
        ctx_lines.append(tail[j][1].rstrip())

    title = "Codex 权限确认"
    for ln in ctx_lines:
        st = ln.strip()
        if st:
            title = st[:100]
            break

    sig_src = "\n".join(ctx_lines[-6:]) + "|" + "|".join(o["label"] for o in options)
    h = hashlib.sha1(sig_src.encode("utf-8", errors="ignore")).hexdigest()[:10]
    return {
        "hash": h,
        "title": title,
        "context": "\n".join(ctx_lines).strip(),
        "options": options,
        "selected_idx": selected_idx,
        "footer": footer_text,
    }


def parse_codex_prompt_box(ansi_output: str) -> dict[str, Any]:
    """Parse Codex CLI's `─── / › ... / ───` prompt box (distinguishing dim placeholder from draft)."""
    ansi_lines = ansi_output.splitlines()
    plain_lines = [strip_ansi(l) for l in ansi_lines]
    hrule_indices = [i for i, l in enumerate(plain_lines) if HRULE_RE.match(l.strip())]

    top_rule = -1
    bot_rule = -1
    prompt_line_idx = -1

    for idx_pos in range(len(hrule_indices) - 1, 0, -1):
        b = hrule_indices[idx_pos]
        t = hrule_indices[idx_pos - 1]
        below_non_empty = [l.strip() for l in plain_lines[b + 1 :] if l.strip()]
        if len(below_non_empty) > 5:
            break
        if 1 <= (b - t - 1) <= 14:
            for row in range(t + 1, b):
                s = plain_lines[row].lstrip()
                if s in ("›", "»") or s.startswith(("› ", "» ")):
                    top_rule = t
                    bot_rule = b
                    prompt_line_idx = row
                    break
            if prompt_line_idx != -1:
                break

    if prompt_line_idx == -1:
        return {
            "found": False,
            "draft": "",
            "suggestion": "",
            "above_prompt": plain_lines,
            "below_prompt": [],
            "plain_lines": plain_lines,
            "status_info": parse_codex_statusline(plain_lines),
        }

    # Check if the prompt line text is dim placeholder (e.g. `\x1b[2mAsk Codex to do anything`)
    raw_prompt_ansi = ansi_lines[prompt_line_idx] if prompt_line_idx < len(ansi_lines) else ""
    prompt_mark = "»" if ("»" in raw_prompt_ansi and "›" not in raw_prompt_ansi) else "›"
    after_marker_ansi = raw_prompt_ansi.split(prompt_mark, 1)[1] if prompt_mark in raw_prompt_ansi else ""
    is_dim_placeholder = bool(CODEX_DIM_RE.search(after_marker_ansi))

    draft_lines: list[str] = []
    if not is_dim_placeholder:
        for row in range(prompt_line_idx, bot_rule):
            pl = plain_lines[row]
            if row == prompt_line_idx:
                after = pl.lstrip()[1:]
                if after.startswith(" "):
                    after = after[1:]
                draft_lines.append(after.rstrip())
            else:
                draft_lines.append(pl.rstrip())

    while draft_lines and not draft_lines[-1].strip():
        draft_lines.pop()
    draft = "\n".join(draft_lines).strip()
    if draft.lower() in ("ask codex to do anything", "type a message..."):
        draft = ""

    below = plain_lines[bot_rule + 1 :]
    return {
        "found": True,
        "draft": draft,
        "suggestion": "",
        "above_prompt": plain_lines[:top_rule],
        "below_prompt": below,
        "plain_lines": plain_lines,
        "status_info": parse_codex_statusline(below or plain_lines, plain_lines),
    }


def detect_codex_run_state(
    above_prompt: list[str], below_prompt: list[str]
) -> tuple[str, str, bool]:
    """Return (state, summary, explicit_done) for Codex CLI."""
    non_empty = [l.strip() for l in above_prompt if l.strip()]
    tail = non_empty[-8:]
    for ln in reversed(tail):
        if HRULE_RE.match(ln):
            continue
        if CODEX_DONE_RE.match(ln):
            return "idle", "Idle", True
        if CODEX_BUSY_RE.match(ln) or "esc to interrupt" in ln.lower():
            return "busy", ln, False
        if ln.startswith(("› ", "» ")):
            break
    for ln in below_prompt[-4:]:
        if "esc to interrupt" in ln.lower():
            return "busy", "Working…", False
    return "idle", "Idle", False


# ----------------------------- Adapter Hierarchy -------------------------


def _shorten_home_path(p: Path | None) -> str:
    if not p:
        return ""
    s = str(p)
    h = str(Path.home())
    if s == h:
        return "~"
    if s.startswith(h + "/"):
        return "~" + s[len(h) :]
    return s


def _run_cli_probe(cmd: list[str], timeout: float = 3.5) -> tuple[int, str, str]:
    try:
        r = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception:
        return -1, "", ""


def _parse_version_str(raw: str) -> str:
    m = re.search(r"(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9.]+)?)", raw or "")
    return m.group(1) if m else (raw.splitlines()[0][:24].strip() if raw else "")


class BaseAgentAdapter(ABC):
    """Provider abstraction for plugging multiple CLI agents into AgentDeck."""

    provider: str = "generic"
    brand_name: str = "Agent"
    brand_icon: str = "✳"
    cli_name: str = ""
    expected_pane_cmds: tuple[str, ...] = ()

    @abstractmethod
    def capabilities(self) -> dict[str, Any]:
        """Return UI/backend feature capabilities for this provider."""

    @abstractmethod
    def binary_path(self) -> Path | None:
        """Return the resolved CLI executable path, or None if not installed."""

    def is_installed(self) -> bool:
        """Return True if the CLI binary is available on this machine."""
        return self.binary_path() is not None

    @abstractmethod
    def check_cli_status(self) -> dict[str, Any]:
        """Return installation & login status for this CLI (no secrets or PII)."""

    @abstractmethod
    def matches_pane(self, pane: TmuxPaneInfo) -> bool:
        """Return True if this tmux pane is running an instance of this agent."""

    @abstractmethod
    def resolve_jsonl(self, pane: TmuxPaneInfo, claimed: set[Path] | None = None) -> Path | None:
        """Locate the active JSONL transcript file for this tmux pane (read-only)."""


class ClaudeAdapter(BaseAgentAdapter):
    """Adapter for Claude Code CLI sessions running inside tmux."""

    provider = "claude"
    brand_name = "Claude"
    brand_icon = "✳"
    cli_name = "claude"
    expected_pane_cmds = ("claude",)

    def binary_path(self) -> Path | None:
        return find_cli_binary("claude", "CLAUDE_BIN")

    def check_cli_status(self) -> dict[str, Any]:
        bp = self.binary_path()
        base: dict[str, Any] = {
            "id": self.provider,
            "brand_name": self.brand_name,
            "brand_icon": self.brand_icon,
            "cli_name": self.cli_name,
            "installed": bp is not None,
            "version": "",
            "bin_path": _shorten_home_path(bp),
            "logged_in": False,
            "status": "not_installed",
            "auth_method": "",
            "hint": "服务器未安装 claude CLI",
        }
        if bp is None:
            return base

        rc_v, out_v, err_v = _run_cli_probe([str(bp), "--version"], timeout=3.0)
        if rc_v == 0:
            base["version"] = _parse_version_str(out_v or err_v)

        logged_in = False
        auth_method = ""

        # 1. Fast local file / env check first (zero subprocess overhead)
        if any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")):
            logged_in = True
            auth_method = "env"
        if not logged_in:
            cfg_dirs = []
            env_cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
            if env_cfg:
                cfg_dirs.append(Path(env_cfg).expanduser())
            cfg_dirs.append(Path.home() / ".claude")
            for cdir in cfg_dirs:
                cred = cdir / ".credentials.json"
                if cred.is_file() and cred.stat().st_size > 20:
                    try:
                        cd = json.loads(cred.read_text(encoding="utf-8", errors="replace"))
                        oa = cd.get("claudeAiOauth") if isinstance(cd, dict) else None
                        if isinstance(oa, dict) and (oa.get("accessToken") or oa.get("refreshToken")):
                            logged_in = True
                            auth_method = "oauth"
                            break
                    except Exception:
                        pass
                sett = cdir / "settings.json"
                if sett.is_file():
                    try:
                        sd = json.loads(sett.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(sd, dict):
                            senv = sd.get("env") if isinstance(sd.get("env"), dict) else {}
                            if sd.get("apiKeyHelper") or senv.get("ANTHROPIC_API_KEY") or senv.get("ANTHROPIC_AUTH_TOKEN"):
                                logged_in = True
                                auth_method = "api_key"
                                break
                    except Exception:
                        pass

        # 2. Official `claude auth status` JSON probe (checks system keyring / alternative stores)
        if not logged_in:
            rc_a, out_a, _err_a = _run_cli_probe([str(bp), "auth", "status"], timeout=4.0)
            if out_a:
                try:
                    st = json.loads(out_a)
                    if isinstance(st, dict) and st.get("loggedIn") is True:
                        logged_in = True
                        auth_method = str(st.get("authMethod") or "oauth")
                except Exception:
                    pass

        base["logged_in"] = logged_in
        base["auth_method"] = auth_method
        base["status"] = "ready" if logged_in else "not_logged_in"
        base["hint"] = "" if logged_in else "请在终端运行 claude 并执行 /login 完成登录"
        return base

    def capabilities(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "brand_name": self.brand_name,
            "brand_icon": self.brand_icon,
            "supports_composer": True,
            "supports_queue": True,
            "supports_send_now": True,
            "supports_effort": True,
            "effort_options": ["low", "medium", "high", "xhigh", "max"],
            "supports_model_switch": True,
            "model_options": [
                {"id": "opus", "label": "Opus 5.5", "efforts": ["low", "medium", "high", "xhigh", "max"], "default_effort": "xhigh"},
                {"id": "sonnet", "label": "Sonnet 5.5", "efforts": ["low", "medium", "high", "xhigh", "max"], "default_effort": "high"},
                {"id": "haiku", "label": "Haiku 4.5", "efforts": ["low", "medium", "high"], "default_effort": "medium"},
            ],
            "supports_permission": True,
            "supports_upload": True,
            "supports_subagents": True,
            "supports_send_user_file": True,
        }

    def matches_pane(self, pane: TmuxPaneInfo) -> bool:
        cmd = pane.command.lower()
        if cmd == "claude" or cmd.startswith("claude-"):
            return True
        if cmd in ("bash", "zsh", "sh", "node"):
            return _find_descendant_by_comm(pane.pid, {"claude"}, max_depth=2) is not None
        return False

    @staticmethod
    def _encode_project_dir(cwd: str) -> list[str]:
        cleaned = (cwd or "").rstrip("/")
        if not cleaned:
            return []
        cand1 = re.sub(r"[/_]", "-", cleaned)
        cand2 = cleaned.replace("/", "-")
        out = [cand1]
        if cand2 != cand1:
            out.append(cand2)
        return out

    @staticmethod
    def _extract_resume_id(cmdline: list[str]) -> str | None:
        for i, arg in enumerate(cmdline):
            if arg in ("--resume", "-r", "--session-id") and i + 1 < len(cmdline):
                val = cmdline[i + 1].strip()
                if UUID_RE.fullmatch(val):
                    return val
            for pref in ("--resume=", "--session-id="):
                if arg.startswith(pref):
                    val = arg.split("=", 1)[1].strip()
                    if UUID_RE.fullmatch(val):
                        return val
        return None

    def resolve_jsonl(self, pane: TmuxPaneInfo, claimed: set[Path] | None = None) -> Path | None:
        claimed_resolved = {p.resolve() for p in (claimed or set()) if p}
        claude_pid = _find_descendant_by_comm(pane.pid, {"claude"}, max_depth=3) or pane.pid

        cmdline = _read_proc_cmdline(claude_pid)
        resume_id = self._extract_resume_id(cmdline)
        proc_cwd = _read_proc_cwd(claude_pid) or pane.cwd
        cfg_env = _read_proc_env_var(claude_pid, "CLAUDE_CONFIG_DIR")

        home = Path.home()
        config_dirs: list[Path] = []
        for raw_dir in (cfg_env, str(home / ".claude")):
            if not raw_dir:
                continue
            p = Path(raw_dir).expanduser()
            if p.is_dir() and p not in config_dirs:
                config_dirs.append(p)

        encoded_names = self._encode_project_dir(proc_cwd)
        if pane.cwd and pane.cwd != proc_cwd:
            for nm in self._encode_project_dir(pane.cwd):
                if nm not in encoded_names:
                    encoded_names.append(nm)

        project_dirs: list[Path] = []
        for cdir in config_dirs:
            proj_root = cdir / "projects"
            if not proj_root.is_dir():
                continue
            for enc in encoded_names:
                pdir = proj_root / enc
                if pdir.is_dir() and pdir not in project_dirs:
                    project_dirs.append(pdir)

        if resume_id:
            for pdir in project_dirs:
                cand = pdir / f"{resume_id}.jsonl"
                if cand.is_file():
                    return cand.resolve()
            for cdir in config_dirs:
                proj_root = cdir / "projects"
                if not proj_root.is_dir():
                    continue
                try:
                    for sub in proj_root.iterdir():
                        if sub.is_dir():
                            cand = sub / f"{resume_id}.jsonl"
                            if cand.is_file():
                                return cand.resolve()
                except OSError:
                    pass

        candidates: list[tuple[float, Path]] = []
        for pdir in project_dirs:
            try:
                for entry in pdir.iterdir():
                    if entry.is_file() and entry.suffix == ".jsonl":
                        try:
                            mt = entry.stat().st_mtime
                            candidates.append((mt, entry.resolve()))
                        except OSError:
                            pass
            except OSError:
                pass

        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        for _mt, cand_path in candidates:
            if cand_path not in claimed_resolved:
                return cand_path
        return candidates[0][1]


class AgyAdapter(BaseAgentAdapter):
    """Adapter for Google Antigravity CLI (`agy`) sessions running inside tmux."""

    provider = "agy"
    brand_name = "Gemini"
    brand_icon = "✦"
    cli_name = "agy"
    expected_pane_cmds = ("agy",)

    def binary_path(self) -> Path | None:
        home = Path.home()
        return find_cli_binary(
            "agy",
            "AGY_BIN",
            (home / ".gemini" / "bin" / "agy", home / ".gemini" / "antigravity" / "bin" / "agy"),
        )

    def check_cli_status(self) -> dict[str, Any]:
        bp = self.binary_path()
        base: dict[str, Any] = {
            "id": self.provider,
            "brand_name": self.brand_name,
            "brand_icon": self.brand_icon,
            "cli_name": self.cli_name,
            "installed": bp is not None,
            "version": "",
            "bin_path": _shorten_home_path(bp),
            "logged_in": False,
            "status": "not_installed",
            "auth_method": "",
            "hint": "服务器未安装 agy CLI",
        }
        if bp is None:
            return base

        rc_v, out_v, err_v = _run_cli_probe([str(bp), "--version"], timeout=3.0)
        if rc_v == 0:
            base["version"] = _parse_version_str(out_v or err_v)

        home = Path.home()
        logged_in = False
        auth_method = ""
        token_candidates = (
            home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
            home / ".gemini" / "jetski-standalone-oauth-token",
            home / ".gemini" / "oauth_creds.json",
        )
        for tp in token_candidates:
            try:
                if tp.is_file() and tp.stat().st_size > 20:
                    logged_in = True
                    auth_method = "oauth"
                    break
            except OSError:
                continue
        if not logged_in and any(os.environ.get(k) for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY")):
            logged_in = True
            auth_method = "api_key"

        base["logged_in"] = logged_in
        base["auth_method"] = auth_method
        base["status"] = "ready" if logged_in else "not_logged_in"
        base["hint"] = "" if logged_in else "请在终端运行 agy 完成登录授权"
        return base

    def capabilities(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "brand_name": self.brand_name,
            "brand_icon": self.brand_icon,
            "supports_composer": True,
            "supports_queue": False,
            "supports_send_now": False,
            "supports_effort": True,
            "effort_options": ["low", "medium", "high", "xhigh"],
            "supports_model_switch": True,
            "model_options": [
                {"id": "gemini-4-neon", "label": "Gemini 4 Neon", "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "high"},
                {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon", "efforts": ["low", "medium", "high"], "default_effort": "medium"},
                {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "high"},
                {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)", "efforts": [], "default_effort": ""},
                {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)", "efforts": [], "default_effort": ""},
                {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "efforts": ["low", "medium", "high"], "default_effort": "high"},
                {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "efforts": ["low", "medium", "high"], "default_effort": "medium"},
            ],
            "supports_permission": True,
            "supports_upload": True,
            "supports_subagents": False,
            "supports_send_user_file": False,
        }

    def matches_pane(self, pane: TmuxPaneInfo) -> bool:
        cmd = pane.command.lower()
        if cmd == "agy" or cmd.startswith("agy-"):
            return True
        if cmd in ("bash", "zsh", "sh"):
            return _find_descendant_by_comm(pane.pid, {"agy"}, max_depth=2) is not None
        return False

    @staticmethod
    def _extract_conv_id_from_cmdline(cmdline: list[str]) -> str | None:
        for i, arg in enumerate(cmdline):
            if arg in ("--conversation", "--resume", "-r") and i + 1 < len(cmdline):
                val = cmdline[i + 1].strip()
                if UUID_RE.fullmatch(val):
                    return val
            for pref in ("--conversation=", "--resume="):
                if arg.startswith(pref):
                    val = arg.split("=", 1)[1].strip()
                    if UUID_RE.fullmatch(val):
                        return val
        return None

    @staticmethod
    def _extract_conv_id_from_fds(pid: int) -> str | None:
        conv_from_db: str | None = None
        for target in _read_proc_fd_targets(pid):
            if "/antigravity-cli/presence/" in target and target.endswith(".lock"):
                stem = Path(target).stem
                if UUID_RE.fullmatch(stem):
                    return stem
            if "/antigravity-cli/conversations/" in target and target.endswith(".db"):
                stem = Path(target).stem
                if UUID_RE.fullmatch(stem):
                    conv_from_db = stem
        return conv_from_db

    def resolve_jsonl(self, pane: TmuxPaneInfo, claimed: set[Path] | None = None) -> Path | None:
        agy_pid = _find_descendant_by_comm(pane.pid, {"agy"}, max_depth=3) or pane.pid
        conv_id = self._extract_conv_id_from_fds(agy_pid)
        if not conv_id:
            conv_id = self._extract_conv_id_from_cmdline(_read_proc_cmdline(agy_pid))
        if not conv_id:
            return None

        cli_root = Path.home() / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs"
        for fname in ("transcript_full.jsonl", "transcript.jsonl"):
            cand = cli_root / fname
            if cand.is_file():
                return cand.resolve()
        return None


class CodexAdapter(BaseAgentAdapter):
    """Adapter for OpenAI Codex CLI (`codex`) sessions running inside tmux."""

    provider = "codex"
    brand_name = "Codex"
    brand_icon = "◈"
    cli_name = "codex"
    expected_pane_cmds = ("codex", "node")

    def binary_path(self) -> Path | None:
        return find_cli_binary("codex", "CODEX_BIN")

    def check_cli_status(self) -> dict[str, Any]:
        bp = self.binary_path()
        base: dict[str, Any] = {
            "id": self.provider,
            "brand_name": self.brand_name,
            "brand_icon": self.brand_icon,
            "cli_name": self.cli_name,
            "installed": bp is not None,
            "version": "",
            "bin_path": _shorten_home_path(bp),
            "logged_in": False,
            "status": "not_installed",
            "auth_method": "",
            "hint": "服务器未安装 codex CLI",
        }
        if bp is None:
            return base

        rc_v, out_v, err_v = _run_cli_probe([str(bp), "--version"], timeout=3.0)
        if rc_v == 0:
            base["version"] = _parse_version_str(out_v or err_v)

        logged_in = False
        auth_method = ""

        # 1. Fast local check: ~/.codex/auth.json or OPENAI_API_KEY (zero subprocess threads)
        if os.environ.get("OPENAI_API_KEY"):
            logged_in = True
            auth_method = "API Key"
        else:
            auth_p = Path.home() / ".codex" / "auth.json"
            if auth_p.is_file() and auth_p.stat().st_size > 20:
                try:
                    ad = json.loads(auth_p.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(ad, dict):
                        toks = ad.get("tokens") if isinstance(ad.get("tokens"), dict) else {}
                        if toks.get("access_token") or toks.get("refresh_token"):
                            logged_in = True
                            am = str(ad.get("auth_mode") or "oauth")
                            auth_method = "ChatGPT" if am.lower() == "chatgpt" else am
                        elif ad.get("OPENAI_API_KEY"):
                            logged_in = True
                            auth_method = "API Key"
                except Exception:
                    pass

        # 2. Fallback: official `codex login status` probe (e.g. keyring auth)
        if not logged_in:
            rc_a, out_a, err_a = _run_cli_probe([str(bp), "login", "status"], timeout=4.0)
            combined = f"{out_a} {err_a}".lower()
            if rc_a == 0 and "logged in" in combined:
                logged_in = True
                auth_method = "ChatGPT" if "chatgpt" in combined else ("API Key" if "api" in combined else "oauth")

        base["logged_in"] = logged_in
        base["auth_method"] = auth_method
        base["status"] = "ready" if logged_in else "not_logged_in"
        base["hint"] = "" if logged_in else "请在终端运行 codex login 完成登录"
        return base

    def capabilities(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "brand_name": self.brand_name,
            "brand_icon": self.brand_icon,
            "supports_composer": True,
            "supports_queue": False,
            "supports_send_now": False,
            "supports_effort": True,
            "effort_options": ["low", "medium", "high", "xhigh", "max", "ultra"],
            "supports_model_switch": True,
            "model_options": [
                {"id": "gpt-6.3-astra", "label": "GPT-6.3-Astra", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "default_effort": "xhigh"},
                {"id": "gpt-6.2-astra", "label": "GPT-6.2-Astra", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "default_effort": "high"},
                {"id": "gpt-6.2-sol", "label": "GPT-6.2-Sol", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "default_effort": "medium"},
                {"id": "gpt-6.1-terra", "label": "GPT-6.1 Terra", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "default_effort": "medium"},
                {"id": "gpt-6.1-sol", "label": "GPT-6.1-Sol", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "default_effort": "medium"},
                {"id": "gpt-6-astra", "label": "GPT-6-Astra", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "default_effort": "high"},
                {"id": "gpt-6-sol", "label": "GPT-6-Sol", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "default_effort": "medium"},
                {"id": "gpt-6-luna", "label": "GPT-6-Luna", "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "low"},
                {"id": "gpt-5.6-sol", "label": "GPT-5.6-Sol", "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "medium"},
                {"id": "gpt-5.6-terra", "label": "GPT-5.6-Terra", "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "medium"},
                {"id": "gpt-5.6-luna", "label": "GPT-5.6-Luna", "efforts": ["low", "medium", "high"], "default_effort": "low"},
            ],
            "supports_permission": True,
            "supports_upload": True,
            "supports_subagents": False,
            "supports_send_user_file": False,
        }

    @staticmethod
    def _is_codex_cmdline(cmdline: list[str]) -> bool:
        for arg in cmdline[:3]:
            base = os.path.basename(arg).lower()
            if base == "codex" or base.startswith("codex-"):
                return True
        return False

    def matches_pane(self, pane: TmuxPaneInfo) -> bool:
        cmd = pane.command.lower()
        if cmd == "codex" or cmd.startswith("codex-"):
            return True
        if cmd in ("node", "bash", "zsh", "sh"):
            if _find_descendant_by_comm(pane.pid, {"codex"}, max_depth=3) is not None:
                return True
            return _find_descendant_by_cmdline(pane.pid, self._is_codex_cmdline, max_depth=2) is not None
        return False

    @staticmethod
    def _extract_resume_id(cmdline: list[str]) -> str | None:
        for arg in cmdline:
            if UUID_RE.fullmatch(arg.strip()):
                return arg.strip()
        return None

    def resolve_jsonl(self, pane: TmuxPaneInfo, claimed: set[Path] | None = None) -> Path | None:
        claimed_resolved = {p.resolve() for p in (claimed or set()) if p}
        codex_pid = (
            _find_descendant_by_comm(pane.pid, {"codex"}, max_depth=3)
            or _find_descendant_by_cmdline(pane.pid, self._is_codex_cmdline, max_depth=2)
            or pane.pid
        )
        cmdline = _read_proc_cmdline(codex_pid)
        resume_id = self._extract_resume_id(cmdline)
        proc_cwd = _read_proc_cwd(codex_pid) or pane.cwd

        codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
        if not codex_home.is_dir():
            return None

        # 1. Fast read-only SQLite lookup from ~/.codex/state_*.sqlite
        state_dbs = sorted(codex_home.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
        for db in state_dbs[:2]:
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.5)
                try:
                    if resume_id:
                        row = conn.execute(
                            "SELECT rollout_path FROM threads WHERE id = ? LIMIT 1", (resume_id,)
                        ).fetchone()
                        if row and row[0]:
                            rp = Path(row[0])
                            if rp.is_file():
                                return rp.resolve()
                    rows = conn.execute(
                        "SELECT rollout_path FROM threads WHERE cwd = ? ORDER BY updated_at DESC LIMIT 8",
                        (proc_cwd,),
                    ).fetchall()
                    fallback_hit: Path | None = None
                    for (rpath,) in rows:
                        if not rpath:
                            continue
                        rp = Path(rpath)
                        if not rp.is_file():
                            continue
                        rr = rp.resolve()
                        if fallback_hit is None:
                            fallback_hit = rr
                        if rr not in claimed_resolved:
                            return rr
                    if fallback_hit is not None:
                        return fallback_hit
                finally:
                    conn.close()
            except Exception:
                continue

        # 2. Fallback: scan recent rollout-*.jsonl files under ~/.codex/sessions/
        sess_dir = codex_home / "sessions"
        if not sess_dir.is_dir():
            return None
        try:
            rollouts = sorted(sess_dir.rglob("rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:15]
            if resume_id:
                for rp in rollouts:
                    if resume_id in rp.name:
                        return rp.resolve()
            for rp in rollouts:
                rr = rp.resolve()
                if rr not in claimed_resolved:
                    return rr
            return rollouts[0].resolve() if rollouts else None
        except OSError:
            return None


def build_default_adapters() -> list[BaseAgentAdapter]:
    """Return enabled adapters in priority order."""
    return [ClaudeAdapter(), AgyAdapter(), CodexAdapter()]
