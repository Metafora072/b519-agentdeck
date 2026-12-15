#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${AGENTDECK_REPO_URL:-https://github.com/Metafora072/b519-agentdeck.git}"
INSTALL_DIR="${AGENTDECK_INSTALL_DIR:-$HOME/.local/share/agentdeck}"
CONFIG_DIR="${AGENTDECK_CONFIG_DIR:-$HOME/.config/agentdeck}"
DATA_DIR="${AGENTDECK_DATA_DIR:-$HOME/.cache/agentdeck}"
BIN_DIR="$HOME/.local/bin"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
SERVICE_NAME="agentdeck.service"

NON_INTERACTIVE=0
NO_STATUSLINE=0
REQ_PORT=""
REQ_PASSCODE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --non-interactive|-y) NON_INTERACTIVE=1; shift ;;
    --no-statusline) NO_STATUSLINE=1; shift ;;
    --port) REQ_PORT="${2:-}"; shift 2 ;;
    --passcode) REQ_PASSCODE="${2:-}"; shift 2 ;;
    --dir) INSTALL_DIR="${2:-$INSTALL_DIR}"; shift 2 ;;
    -h|--help)
      cat <<EOF
AgentDeck 一键安装脚本

用法: bash install.sh [选项]
  -y, --non-interactive   非交互模式（自动生成口令与空闲端口）
  --port <PORT>           指定本地监听端口（默认从 3718 自动递增寻找空闲端口）
  --passcode <CODE>       指定访问口令
  --dir <PATH>            安装目录（默认 ~/.local/share/agentdeck）
  --no-statusline         跳过配置 Claude Code statusLine 挂钩
EOF
      exit 0
      ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done

c_green() { printf '\033[32m%s\033[0m' "$*"; }
c_yellow() { printf '\033[33m%s\033[0m' "$*"; }
c_red() { printf '\033[31m%s\033[0m' "$*"; }
c_bold() { printf '\033[1m%s\033[0m' "$*"; }

echo ""
echo "$(c_bold '================================================')"
echo "$(c_bold '  ✳ AgentDeck — 多引擎终端 Agent Web 控制台安装')"
echo "$(c_bold '================================================')"
echo ""

# 1. Dependency checks
missing=()
for dep in python3 tmux git; do
  if ! command -v "$dep" >/dev/null 2>&1; then
    missing+=("$dep")
  fi
done
if [[ ${#missing[@]} -gt 0 ]]; then
  echo "$(c_red '缺少必要依赖:') ${missing[*]}"
  echo "请先安装（例如 Ubuntu/Debian: sudo apt update && sudo apt install -y ${missing[*]}）"
  exit 1
fi

PYTHON_BIN="$(command -v python3)"
if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "$(c_red '需要 Python >= 3.10')，当前版本: $("$PYTHON_BIN" --version)"
  exit 1
fi
echo "$(c_green '✓') 环境检查通过: $("$PYTHON_BIN" --version), $(tmux -V)"

# 2. Fetch or locate repository
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/server.py" && -f "$SCRIPT_DIR/adapters.py" ]]; then
  # Running from an existing checkout
  if [[ "$(readlink -f "$SCRIPT_DIR")" != "$(readlink -f "$INSTALL_DIR" 2>/dev/null || echo "$INSTALL_DIR")" ]]; then
    if [[ -d "$INSTALL_DIR/.git" ]]; then
      echo "检测到已安装目录 $INSTALL_DIR，正在拉取最新代码..."
      GIT_TERMINAL_PROMPT=0 git -C "$INSTALL_DIR" pull --ff-only || true
    elif [[ ! -e "$INSTALL_DIR" ]]; then
      mkdir -p "$(dirname "$INSTALL_DIR")"
      if [[ -d "$SCRIPT_DIR/.git" ]]; then
        git clone "$SCRIPT_DIR" "$INSTALL_DIR"
        # Preserve upstream origin URL if present
        ORIG_URL="$(git -C "$SCRIPT_DIR" remote get-url origin 2>/dev/null || true)"
        if [[ -n "$ORIG_URL" ]]; then
          git -C "$INSTALL_DIR" remote set-url origin "$ORIG_URL"
        fi
      else
        cp -a "$SCRIPT_DIR" "$INSTALL_DIR"
      fi
    else
      INSTALL_DIR="$SCRIPT_DIR"
    fi
  else
    INSTALL_DIR="$SCRIPT_DIR"
  fi
else
  # Piped install (curl ... | bash)
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    echo "检测到已有安装 $INSTALL_DIR，正在更新..."
    GIT_TERMINAL_PROMPT=0 git -C "$INSTALL_DIR" pull --ff-only
  else
    mkdir -p "$(dirname "$INSTALL_DIR")"
    echo "正在克隆仓库到 $INSTALL_DIR ..."
    git clone "$REPO_URL" "$INSTALL_DIR"
  fi
fi

chmod +x "$INSTALL_DIR/server.py" "$INSTALL_DIR/statusline.py" "$INSTALL_DIR/bin/agentdeck" "$INSTALL_DIR/install.sh" 2>/dev/null || true
VERSION="$(cat "$INSTALL_DIR/VERSION" 2>/dev/null || echo '1.0.0')"
echo "$(c_green '✓') 代码就绪: $INSTALL_DIR (v$VERSION)"

# 3. Link CLI
mkdir -p "$BIN_DIR" "$CONFIG_DIR" "$DATA_DIR"
ln -sf "$INSTALL_DIR/bin/agentdeck" "$BIN_DIR/agentdeck"
echo "$(c_green '✓') CLI 已链接: $BIN_DIR/agentdeck"

# 4. Detect installed coding agent CLIs
found_clis=()
for cli in claude agy codex; do
  if command -v "$cli" >/dev/null 2>&1 || [[ -x "$HOME/.local/bin/$cli" ]]; then
    found_clis+=("$cli")
  fi
done
if [[ ${#found_clis[@]} -gt 0 ]]; then
  echo "$(c_green '✓') 检测到本机 Agent CLI: ${found_clis[*]}"
else
  echo "$(c_yellow '!') 暂未检测到 claude / agy / codex CLI（后续安装后重启或直接在终端启动即可自动发现）"
fi

# 5. Choose localhost port (preserve existing config if present)
CONFIG_FILE="$CONFIG_DIR/config.env"
EXISTING_PORT=""
if [[ -f "$CONFIG_FILE" ]]; then
  EXISTING_PORT="$(grep -E '^VIEWER_PORT=' "$CONFIG_FILE" | tail -n1 | cut -d= -f2 | tr -d '[:space:]' || true)"
fi

pick_free_port() {
  "$PYTHON_BIN" - "$1" <<'PY'
import socket, sys
start = int(sys.argv[1])
for p in range(start, start + 200):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", p))
            print(p)
            raise SystemExit(0)
        except OSError:
            continue
raise SystemExit(1)
PY
}

if [[ -n "$REQ_PORT" ]]; then
  PORT="$REQ_PORT"
elif [[ -n "$EXISTING_PORT" ]]; then
  PORT="$EXISTING_PORT"
else
  PORT="$(pick_free_port 3718)"
fi
echo "$(c_green '✓') 监听端口: 127.0.0.1:$PORT"

# 6. Passcode setup (0600, never overwrite existing unless requested)
PASSCODE_FILE="$CONFIG_DIR/passcode"
if [[ -n "$REQ_PASSCODE" ]]; then
  printf '%s\n' "$REQ_PASSCODE" >"$PASSCODE_FILE"
  chmod 600 "$PASSCODE_FILE"
  PASSCODE="$REQ_PASSCODE"
elif [[ -f "$PASSCODE_FILE" && -s "$PASSCODE_FILE" ]]; then
  PASSCODE="$(cat "$PASSCODE_FILE")"
  echo "$(c_green '✓') 保留已有访问口令 ($PASSCODE_FILE)"
else
  AUTO_CODE="$("$PYTHON_BIN" -c 'import secrets, string; alpha = string.ascii_lowercase + string.digits; print("".join(secrets.choice(alpha) for _ in range(10)))')"
  if [[ "$NON_INTERACTIVE" -eq 0 && -r /dev/tty ]]; then
    read -r -p "请设置网页访问口令（直接回车使用随机口令 $AUTO_CODE）: " INPUT_CODE </dev/tty || INPUT_CODE=""
    PASSCODE="${INPUT_CODE:-$AUTO_CODE}"
  else
    PASSCODE="$AUTO_CODE"
  fi
  printf '%s\n' "$PASSCODE" >"$PASSCODE_FILE"
  chmod 600 "$PASSCODE_FILE"
fi

# 7. Write config.env (only create if absent, or update VIEWER_PORT if explicitly requested)
if [[ ! -f "$CONFIG_FILE" ]]; then
  cat >"$CONFIG_FILE" <<EOF
# AgentDeck user configuration (generated by install.sh)
VIEWER_HOST=127.0.0.1
VIEWER_PORT=$PORT
AGENTDECK_CONFIG_DIR=$CONFIG_DIR
AGENTDECK_DATA_DIR=$DATA_DIR
AGENTDECK_STATE_DIR=$DATA_DIR/statusline
MAX_SESSIONS=6
VIEWER_MEM_LIMIT_MB=1024
# 可选：若共用实验室 Cloudflare Access Tunnel，填你自己的登录邮箱做二次隔离（逗号分隔）
# AGENTDECK_ALLOWED_EMAILS=you@example.com
# 可选：网页「新建会话」快捷目录（冒号分隔）
# AGENTDECK_PRESET_DIRS=$HOME/projects:/tmp
EOF
  chmod 600 "$CONFIG_FILE"
elif [[ -n "$REQ_PORT" ]]; then
  if grep -q '^VIEWER_PORT=' "$CONFIG_FILE"; then
    sed -i "s/^VIEWER_PORT=.*/VIEWER_PORT=$PORT/" "$CONFIG_FILE"
  else
    printf '\nVIEWER_PORT=%s\n' "$PORT" >>"$CONFIG_FILE"
  fi
fi

# 8. Optional Claude Code statusLine integration (for 5h/7d quota & context %)
if [[ "$NO_STATUSLINE" -eq 0 ]] && (command -v claude >/dev/null 2>&1 || [[ -d "$HOME/.claude" ]]); then
  CLAUDE_SETTINGS="$HOME/.claude/settings.json"
  if [[ -f "$CLAUDE_SETTINGS" ]]; then
    HAS_SL="$("$PYTHON_BIN" -c 'import json, sys; d=json.load(open(sys.argv[1])); print("1" if d.get("statusLine") else "0")' "$CLAUDE_SETTINGS" 2>/dev/null || echo "0")"
    if [[ "$HAS_SL" == "0" ]]; then
      DO_SL="y"
      if [[ "$NON_INTERACTIVE" -eq 0 && -r /dev/tty ]]; then
        read -r -p "是否为 Claude Code 挂接轻量 statusLine（用于在网页显示 5h/7d 额度与上下文占比）? [Y/n] " DO_SL </dev/tty || DO_SL="y"
      fi
      if [[ -z "$DO_SL" || "$DO_SL" =~ ^[Yy]$ ]]; then
        cp "$CLAUDE_SETTINGS" "$CLAUDE_SETTINGS.bak.$(date +%Y%m%d_%H%M%S)"
        "$PYTHON_BIN" - "$CLAUDE_SETTINGS" "$INSTALL_DIR/statusline.py" "$DATA_DIR/statusline" <<'PY'
import json, sys
cfg_p, sl_p, st_dir = sys.argv[1], sys.argv[2], sys.argv[3]
with open(cfg_p, "r", encoding="utf-8") as f:
    data = json.load(f)
data["statusLine"] = {
    "type": "command",
    "command": f"AGENTDECK_STATE_DIR={st_dir} {sl_p}",
}
with open(cfg_p, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY
        echo "$(c_green '✓') 已为 Claude Code 配置 statusLine（原文件已自动备份）"
      fi
    fi
  fi
fi

# 9. Install systemd --user service (or daemon fallback)
if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  mkdir -p "$SYSTEMD_USER_DIR"
  USER_PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
  sed \
    -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
    -e "s|__CONFIG_DIR__|$CONFIG_DIR|g" \
    -e "s|__DATA_DIR__|$DATA_DIR|g" \
    -e "s|__PYTHON__|$PYTHON_BIN|g" \
    -e "s|__USER_PATH__|$USER_PATH|g" \
    "$INSTALL_DIR/deploy/agentdeck.service.tpl" >"$SYSTEMD_USER_DIR/$SERVICE_NAME"
  systemctl --user daemon-reload
  systemctl --user enable --now "$SERVICE_NAME"
  systemctl --user restart "$SERVICE_NAME"
  # Try enabling linger so service survives SSH logout (ignore error if polkit denies)
  loginctl enable-linger "$(whoami)" >/dev/null 2>&1 || true
  echo "$(c_green '✓') systemd 用户服务已安装并启动 ($SERVICE_NAME, MemoryMax=1G)"
else
  echo "$(c_yellow '!') 当前环境未启用 systemd --user，改用后台守护进程启动..."
  "$BIN_DIR/agentdeck" restart
fi

# 10. Health check
READY=0
for _ in 1 2 3 4 5 6; do
  if curl -fsS --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 0.5
done

HOST_HINT="$(hostname -f 2>/dev/null || hostname 2>/dev/null || echo 'your-server')"
echo ""
echo "$(c_bold '================================================')"
if [[ "$READY" -eq 1 ]]; then
  echo "  $(c_green '🎉 AgentDeck v'"$VERSION"' 部署成功并已就绪！')"
else
  echo "  $(c_yellow '⚠ 服务已启动但健康检查暂未响应，请执行: agentdeck logs')"
fi
echo "$(c_bold '================================================')"
echo ""
echo "  本机地址:     http://127.0.0.1:$PORT"
echo "  访问口令:     $PASSCODE  （保存在 $PASSCODE_FILE）"
echo "  SSH 转发访问: ssh -N -L $PORT:127.0.0.1:$PORT $(whoami)@$HOST_HINT"
echo ""
echo "  公网访问（三选一）:"
echo "    1) 零账号临时 HTTPS:  agentdeck share"
echo "    2) 自有域名常驻通道:  agentdeck tunnel --token <CLOUDFLARE_TUNNEL_TOKEN>"
echo "    3) B519 同机共享通道: 将端口号 $PORT 报给管理员添加子域名路由即可"
echo ""
echo "  常用命令: agentdeck status | update | url | passcode | logs | uninstall"
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo ""
  echo "  $(c_yellow '提示:') ~/.local/bin 尚未加入 PATH，请执行一次:"
  echo "    echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.bashrc && source ~/.bashrc"
fi
echo ""
