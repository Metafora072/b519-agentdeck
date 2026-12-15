# ✳ AgentDeck (`b519-agentdeck`)

> 面向 **B519 实验室** 及任意 **Linux GPU 服务器** 的多引擎终端 Coding Agent 实时 Web 控制台。
> 支持 **Claude Code (`claude`)**、**Antigravity / Gemini CLI (`agy`)**、**OpenAI Codex CLI (`codex`)** —— 零侵入、纯 Python 标准库零依赖、移动端原生交互、支持一键热更新。

---

## 核心特性

- **三引擎原生接入**：自动发现本机运行中的 `tmux` 会话，一套统一 Web UI 同时管理：
  - `✳ Claude Code`（对话流、工具/思考折叠、模型 & 思考强度热切换、5h/7d 额度、权限弹窗审批、图片/文件上传、子代理监控）
  - `✦ Gemini / Antigravity (agy)`（自动识别全量会话日志、模型/强度切换、额度 & 重置时间、权限弹窗、图片上传）
  - `◈ OpenAI Codex`（只读解析 `~/.codex` SQLite + Rollout JSONL、上下文占比、5h/7d 额度、工具/推理折叠、实时状态与权限审批）
- **零侵入 & 零第三方依赖**：
  - 纯 **Python 3.10+ 标准库** + 离线内置前端资源（无 `pip install`，无外部 CDN，断网局域网也能秒开）。
  - 对 Agent 原始日志严格只读，SQLite 仅存轻量索引；每个用户实例内存硬上限 `MemoryMax=1G`（常态仅 40–80 MB）。
- **多用户完全隔离（跨服务器 & 同机多账号均适用）**：
  - 代码目录（`~/.local/share/agentdeck`）、配置与口令（`~/.config/agentdeck`）、索引缓存（`~/.cache/agentdeck`）、附件目录（`/tmp/agentdeck-uploads-<uid>`）按 Linux 用户完全隔离。
  - 安装脚本自动从 `3718` 起寻找空闲端口，同一台服务器多名同学各自安装互不冲突。
- **移动端深度优化**：
  - 适配 Android / iOS 浏览器软键盘不遮挡输入框、后台切屏回来自动补齐回复、单行紧凑顶栏、日夜主题与排版字号调节。
- **GitHub 推送感知 & 一键热更新**：
  - 网页端自动检测仓库新版本并在右上角提示，点 **「立即热更新」**（或终端执行 `agentdeck update`）自动 `git pull --ff-only` + 语法自检（失败自动回滚）+ 平滑重启服务（约 1 秒），**完全不打断运行中的 tmux 会话**。

---

## 环境要求

任意 Linux 服务器（Ubuntu / Debian / CentOS / Rocky / Arch，x86_64 或 arm64）：

- `python3 >= 3.10`
- `tmux`
- `git`
- 已安装至少一个你常用的终端 Agent CLI：`claude` / `agy` / `codex`（没有也可以先装 AgentDeck，后续装好 CLI 即自动发现）
- **无需 root / sudo 权限**（全部安装在用户 `$HOME` 目录下）

---

## 一键傻瓜式安装

在目标 Linux 服务器上登录你的账号，执行一行命令：

```bash
curl -fsSL https://raw.githubusercontent.com/Metafora072/b519-agentdeck/main/install.sh | bash
```

或者先克隆再运行：

```bash
git clone https://github.com/Metafora072/b519-agentdeck.git ~/.local/share/agentdeck
bash ~/.local/share/agentdeck/install.sh
```

安装脚本会自动完成：
1. 检查 `python3` / `tmux` / `git` 与已安装的 Agent CLI；
2. 自动挑选空闲本地端口（默认从 `3718` 起递增，同机多用户自动避让）；
3. 生成访问口令并保存到 `~/.config/agentdeck/passcode`（权限 `600`）；
4. 如本机装有 Claude Code 且未配置 `statusLine`，可选一键挂接（自动备份原 `settings.json`）；
5. 安装并启动 `systemd --user` 常驻服务（无 systemd 环境自动降级为后台守护进程）；
6. 输出访问地址、口令与下一步公网配置指令。

---

## 跨服务器与公网访问指南

AgentDeck 默认仅监听 `127.0.0.1:<PORT>`，**不直接暴露公网端口**。根据你的使用场景，任选以下 4 种访问方式之一：

### 方式 1：SSH 端口转发（最简单，无需域名和 Cloudflare）

在自己电脑终端执行 `agentdeck url` 给出的转发命令：

```bash
ssh -N -L 3718:127.0.0.1:3718 <你的用户名>@<服务器IP>
```

然后本地浏览器打开 `http://127.0.0.1:3718`，输入口令即可使用。

---

### 方式 2：零账号临时公网 HTTPS（手机随时应急用）

无需注册任何账号、无需买域名，直接执行：

```bash
agentdeck share
```

- 若服务器未安装 `cloudflared`，**脚本会自动下载官方二进制到 `~/.local/bin/cloudflared`（无需 sudo）**；
- 几秒后会生成一个 `https://xxx.trycloudflare.com` 临时链接，手机扫码/粘贴打开后输入你的 AgentDeck 口令即可使用；
- 按 `Ctrl+C` 随时关闭。

---

### 方式 3：自有 Cloudflare Tunnel + Access（跨任意服务器长期公网用，推荐）

如果你想在自己名下的任意服务器上拥有**固定 HTTPS 域名**（手机/电脑随时直连，且不需要服务器有公网 IP）：

1. **准备 Cloudflare 域名与 Tunnel Token**：
   - 登录 [Cloudflare Zero Trust Dashboard](https://one.dash.cloudflare.com/)（免费套餐即可）；
   - 进入 **Networks → Tunnels → Create a tunnel → Cloudflared**；
   - 给 Tunnel 起个名字（如 `lab-gpu-server`），复制页面给出的 **Tunnel Token**（以 `eyJ...` 开头）。
2. **在服务器上配置并常驻运行 Tunnel**（自动安装 `cloudflared`，无需 root）：
   ```bash
   agentdeck tunnel --token <你的_CLOUDFLARE_TUNNEL_TOKEN>
   ```
   > 如你的服务器无法直连 GitHub 下载 `cloudflared`，可手动从 Cloudflare 官方发布页下载 `cloudflared-linux-amd64`（或 `arm64`）放到 `~/.local/bin/cloudflared` 并 `chmod +x ~/.local/bin/cloudflared`，再重新执行上述命令。
3. **绑定公网子域名**：
   - 回到 Cloudflare Tunnel 页面 → **Public Hostname → Add a public hostname**；
   - 填入子域名（如 `agent.yourdomain.com`），Service 选择 `HTTP`，URL 填 `127.0.0.1:<你的端口>`（可用 `agentdeck status` 查看端口）。
4. **强烈建议：开启 Cloudflare Access 邮箱白名单**：
   - 进入 **Access → Applications → Add an application → Self-hosted**；
   - 绑定刚才的域名 `agent.yourdomain.com`，Policy 选择 Allow → Emails 填入你自己的邮箱；
   - 这样外网必须先通过邮箱 OTP 验证 + 再通过 AgentDeck 口令，双重防护。

---

### 方式 4：B519 实验室同机共享 Tunnel（实验室同学免折腾域名）

如果多人共用同一台已部署 Cloudflare Tunnel 的实验室服务器：

1. 同学在自己的 Linux 账号下执行一键安装脚本，记下分配的端口号（例如 `3719`）；
2. （推荐）编辑 `~/.config/agentdeck/config.env`，取消注释并填入自己的 Cloudflare Access 登录邮箱，实现严格账号隔离：
   ```bash
   AGENTDECK_ALLOWED_EMAILS=yourname@example.com
   ```
   修改后执行 `agentdeck restart`；
3. 将端口号发给 Tunnel 管理员，在 Cloudflare Zero Trust 中添加一条子域名路由（如 `alice-deck.<lab-domain> -> http://127.0.0.1:3719`）即可开箱使用。

---

## 常用 CLI 命令

| 命令 | 说明 |
|---|---|
| `agentdeck status` | 查看版本、服务状态、监听端口、已检测 Agent CLI、Tunnel 状态 |
| `agentdeck update` | 从 GitHub 拉取最新版本并一键热重启（零打断 tmux 会话） |
| `agentdeck url` | 查看本机地址与 SSH 端口转发命令 |
| `agentdeck passcode [新口令]` | 查看或修改访问口令（即时生效，无需重启） |
| `agentdeck share` | 启动零账号临时 HTTPS 公网预览（自动安装 `cloudflared`） |
| `agentdeck tunnel --token <TOKEN>` | 配置并常驻运行自有 Cloudflare Tunnel |
| `agentdeck tunnel --status \| --stop` | 查看或停止 Cloudflare Tunnel |
| `agentdeck start \| stop \| restart` | 启动 / 停止 / 平滑重启服务 |
| `agentdeck logs [-f]` | 查看或实时跟踪服务日志 |
| `agentdeck uninstall` | 卸载服务与缓存（绝不删除你的 tmux 会话和对话历史） |

---

## 日常使用与热更新

- **直接新建会话**：网页左上角点会话下拉框 → **`+ 新建`**，可选择 `Claude` / `Gemini` / `Codex`、服务器目录（支持前缀自动补全）与权限模式（`默认确认` / `auto`）。点列表项右侧 `×` 仅关闭对应 `tmux` 进程，对话历史完整保留在本地。
- **感知仓库更新 & 一键热更新**：
  - 当仓库 `main` 分支有新推送时，打开网页会自动在顶栏显示 **`↑ 有更新`** 提示（也可随时在「资源」面板点 **检查更新**）；
  - 点击 **「立即热更新」** 或在终端运行 `agentdeck update`，会自动拉取代码、执行 Python 语法校验（若异常自动回滚）并平滑重启 AgentDeck 进程（~1 秒），**正在跑任务的 Claude / Gemini / Codex tmux 进程完全不受影响**。

---

## 配置文件说明

配置文件位于 `~/.config/agentdeck/config.env`，常用环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `VIEWER_PORT` | `3718`（自动递增） | 本地监听端口 |
| `VIEWER_HOST` | `127.0.0.1` | 绑定网卡（安全起见建议保持 `127.0.0.1`） |
| `MAX_SESSIONS` | `6` | 网页允许同时创建的活跃 tmux 会话上限 |
| `VIEWER_MEM_LIMIT_MB` | `1024` | 资源面板显示的内存配额上限 |
| `AGENTDECK_ALLOWED_EMAILS` | 空 | 逗号分隔邮箱白名单；配置后经 Cloudflare 访问必须匹配邮箱 |
| `AGENTDECK_REQUIRE_CF_ACCESS` | `0` | 设为 `1` 时强制所有经 Cloudflare 访问必须带 Access 登录态 |
| `AGENTDECK_PRESET_DIRS` | `~:/tmp` | 「新建会话」弹窗里的快捷工作目录（冒号分隔） |
| `CLAUDE_BIN` / `AGY_BIN` / `CODEX_BIN` | 自动发现 | 如 CLI 不在默认 PATH，可手动指定绝对路径 |

---

## 安全与隐私设计

- 本仓库不包含任何个人域名、邮箱、Token、API Key 或本地路径；
- 所有运行态数据（口令、Tunnel Token、SQLite 索引、上传附件）均保存在用户各自目录并设为 `600`/`700` 权限；
- 网页端关闭会话仅对非固定 tmux 生效，绝不删除本地 `.jsonl` / `.sqlite` 会话历史；
- 附件上传目录按 Linux UID 隔离（`/tmp/agentdeck-uploads-<uid>`），自动限额并 24h 清理。

## License

MIT
