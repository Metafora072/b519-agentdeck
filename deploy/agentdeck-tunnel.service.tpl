[Unit]
Description=AgentDeck Cloudflare Tunnel (cloudflared)
After=network-online.target agentdeck.service
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=__CONFIG_DIR__/tunnel.env
ExecStart=__CLOUDFLARED__ tunnel --no-autoupdate run
Restart=always
RestartSec=5
MemoryMax=256M
TasksMax=128
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
