#!/bin/sh
# Update a provisioned user installation. Never restart CLIProxy or enroll accounts.
set -eu
host=${1:?usage: ./deploy.sh SSH_HOST}
cd "$(dirname "$0")"
uv lock --check
rsync -a --exclude=__pycache__ src pyproject.toml uv.lock systemd "$host:.local/share/cliproxy-priority/"
ssh "$host" 'set -eu
cd "$HOME/.local/share/cliproxy-priority"
uv sync --locked --no-dev --no-editable --reinstall-package cliproxy-priority
systemd-analyze --user verify systemd/*.service systemd/*.timer
install -d "$HOME/.config/systemd/user"
install -m 644 systemd/*.service systemd/*.timer "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
.venv/bin/cliproxy-priority plan'
