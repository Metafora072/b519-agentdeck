# ✳ AgentDeck (`b519-agentdeck`)

在电脑或手机浏览器中实时查看与控制服务器上的终端 Coding Agent 会话，支持 **Claude Code (`claude`)**、**Gemini / Antigravity (`agy`)** 与 **OpenAI Codex (`codex`)**。

---

## 1. 一键安装

登录你在 Linux 服务器上的个人账号，执行：

```bash
curl -fsSL https://raw.githubusercontent.com/Metafora072/b519-agentdeck/main/install.sh | bash
```

> 若网络不方便直连，也可以先克隆再运行：
> ```bash
> git clone https://github.com/Metafora072/b519-agentdeck.git ~/.local/share/agentdeck
> bash ~/.local/share/agentdeck/install.sh
> ```

安装过程全自动完成（无需 root 权限，自动分配空闲端口并生成访问口令）。完成后终端会输出你的**本地端口号**与**访问口令**。

---

## 2. 访问方式

### 方式 A：本地 / SSH 端口转发（安装完即可使用）

在自己电脑终端执行安装结束时提示的命令（或运行 `agentdeck url` 查看）：

```bash
ssh -N -L <端口号>:127.0.0.1:<端口号> <你的用户名>@<服务器地址>
```

然后在浏览器打开 `http://127.0.0.1:<端口号>`，输入访问口令即可进入。

### 方式 B：公网域名访问（手机 / 外网直连）

如需固定公网地址方便手机随时访问，直接**联系开发者**并提供以下信息，由开发者为你部署好公网入口：

1. **个人邮箱**（用于开通访问权限）
2. **期望的服务名**（例如你的名字或缩写，用于生成专属访问地址）
3. **所在服务器与本地端口号**（在服务器执行 `agentdeck status` 即可看到端口号）

---

## 3. 使用指引

- **Agent 环境自动检测**：进入网页后，可在欢迎页、**「+ 新建」** 弹窗或顶栏 **「资源」** 面板查看当前服务器上 `claude`、`agy`、`codex` 的**安装与登录状态**（绿色 = 已安装且已登录，橙色 = 已安装未登录，灰色 = 未安装），随时点击 **「重新检测」** 刷新。
- **接管或新建会话**：
  - 服务器中已在 `tmux` 运行的 `claude` / `agy` / `codex` 会话会自动出现在左上角会话列表；
  - 点击左上角会话下拉框 → **`+ 新建`**，选择 Agent 类型、工作目录（支持路径前缀补全）与权限模式即可直接新建独立 `tmux` 会话；
  - 点击列表右侧 `×` 仅关闭对应 `tmux` 进程，对话历史保留在本地。

---

## 4. 一键热更新

当仓库发布新版本时，网页右上角会出现 **`↑ 有更新`** 提示：

- **网页端**：点击 **`↑ 有更新`** → **「立即热更新」**；
- **终端**：执行 `agentdeck update`。

服务会在约 1 秒内完成拉取与平滑重启，正在运行中的 `tmux` 会话不受影响。

---

## 5. 常用命令

| 命令 | 说明 |
|---|---|
| `agentdeck status` | 查看服务状态、版本号与本地监听端口 |
| `agentdeck url` | 查看本机地址与 SSH 端口转发命令 |
| `agentdeck passcode [新口令]` | 查看或修改网页访问口令（即时生效） |
| `agentdeck update` | 拉取仓库更新并平滑热重启 |
| `agentdeck start \| stop \| restart` | 启动 / 停止 / 重启服务 |
| `agentdeck logs [-f]` | 查看服务运行日志 |
| `agentdeck uninstall` | 卸载服务（不影响已有 `tmux` 与对话历史） |

---

## License

MIT
