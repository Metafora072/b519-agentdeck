#!/usr/bin/env python3
"""
Optional Claude Code statusLine helper for AgentDeck:
1. Passively persists Claude's live status JSON (model, context_window, cost,
   rate_limits) to AgentDeck's cache dir (zero extra API calls).
2. Prints a compact single-line status summary for Claude Code's terminal UI.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

STATE_DIR = Path(
    os.environ.get(
        "AGENTDECK_STATE_DIR",
        str(Path.home() / ".cache" / "agentdeck" / "statusline"),
    )
)
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


def _extract_pct(obj: object) -> float | None:
    if not isinstance(obj, dict):
        return None
    for k in ("used_percentage", "usedPercentage", "percent_used"):
        v = obj.get(k)
        if isinstance(v, (int, float)):
            return round(float(v), 1)
    for k in ("utilization", "ratio"):
        v = obj.get(k)
        if isinstance(v, (int, float)):
            fv = float(v)
            return round(fv * 100.0 if fv <= 1.0 else fv, 1)
    for k in ("remaining_percentage", "remainingPercentage"):
        v = obj.get(k)
        if isinstance(v, (int, float)):
            return round(max(0.0, 100.0 - float(v)), 1)
    return None


def _atomic_write_json(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def main() -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        return
    try:
        data = json.loads(raw)
    except Exception:
        return
    if not isinstance(data, dict):
        return

    payload = dict(data)
    payload["_updated_at"] = time.time()
    payload["_updated_str"] = time.strftime("%H:%M:%S")

    sid = str(data.get("session_id") or data.get("sessionId") or "").strip()
    if sid and SAFE_ID_RE.match(sid):
        _atomic_write_json(STATE_DIR / f"statusline_{sid}.json", payload)
    _atomic_write_json(STATE_DIR / "statusline_latest.json", payload)

    parts: list[str] = []
    model = data.get("model")
    if isinstance(model, dict):
        m_lbl = str(model.get("display_name") or model.get("id") or "")
    else:
        m_lbl = str(model or "")
    if m_lbl:
        parts.append(m_lbl)

    cw = data.get("context_window") or {}
    if isinstance(cw, dict):
        used_pct = cw.get("used_percentage")
        if isinstance(used_pct, (int, float)):
            parts.append(f"ctx {used_pct:.0f}%")

    rl = data.get("rate_limits") or data.get("rateLimits") or {}
    if isinstance(rl, dict):
        q_parts: list[str] = []
        p5 = _extract_pct(rl.get("five_hour") or rl.get("fiveHour") or rl.get("5h"))
        p7 = _extract_pct(rl.get("seven_day") or rl.get("sevenDay") or rl.get("7d"))
        if p5 is not None:
            q_parts.append(f"5h {p5:.0f}%")
        if p7 is not None:
            q_parts.append(f"7d {p7:.0f}%")
        if q_parts:
            parts.append(" · ".join(q_parts))

    if parts:
        print(" | ".join(parts), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
