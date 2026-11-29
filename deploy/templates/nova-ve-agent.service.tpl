[Unit]
Description=nova-ve compute agent
After=network-online.target docker.service
Wants=network-online.target
ConditionPathExists=/var/lib/nova-ve/agent/config.json

[Service]
Type=simple
User=__APP_OWNER__
Group=__APP_GROUP__
WorkingDirectory=__APP_ROOT__/backend
EnvironmentFile=/etc/nova-ve/agent.env
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=__APP_ROOT__/backend/.venv/bin/python -m app.cluster_agent run
Restart=on-failure
RestartSec=3
# Lab workloads outlive agent restarts and are re-adopted on startup.
KillMode=process

[Install]
WantedBy=multi-user.target
