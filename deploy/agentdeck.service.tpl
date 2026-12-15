[Unit]
Description=AgentDeck - Real-time Web UI for CLI Coding Agents (Claude / Gemini / Codex)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=__INSTALL_DIR__
Environment=PYTHONUNBUFFERED=1
Environment=PATH=__USER_PATH__
EnvironmentFile=-__CONFIG_DIR__/config.env
ExecStart=__PYTHON__ __INSTALL_DIR__/server.py
Restart=on-failure
RestartSec=2
KillMode=process
MemoryMax=1G
TasksMax=256
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
