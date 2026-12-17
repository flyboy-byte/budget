#!/usr/bin/env bash
# Deploy latest code to VPS and restart the budget service.
# Run from local machine: ./deploy.sh
set -euo pipefail

# VPS host lives in .env (VPS_HOST=user@host), which is gitignored and never committed.
VPS=$(grep -E '^VPS_HOST=' .env | cut -d= -f2-)
[ -n "$VPS" ] || { echo "VPS_HOST not set in .env"; exit 1; }

echo "=== Pre-deploy checks ==="

# 1. Warn on uncommitted changes
if ! git diff-index --quiet HEAD --; then
    echo "WARNING: uncommitted local changes (not deployed — only what's pushed to GitHub)."
fi

# 2. Tests must pass before deploying
.venv/bin/python -m pytest tests/ -q || { echo "Tests failed — aborting deploy."; exit 1; }

# 3. Push to GitHub
echo "--- git push ---"
git push origin master

echo ""
echo "=== Deploying to $VPS ==="

# Production layout: code is rsynced from the ~/budget git clone into /opt/budget (read-only to the
# service); state lives in /var/lib/budget and secrets in /etc/budget/env. The service runs as the
# unprivileged `budget` user, so the steps below need passwordless sudo on the VPS.
ssh "$VPS" bash <<'REMOTE'
set -euo pipefail

sudo -n true 2>/dev/null || { echo "sudo needs a password on the VPS -- stopping before any change."; exit 1; }

echo "--- git pull ---"
cd ~/budget && git pull

echo "--- syntax check ---"
python3 -m compileall -q app/ scripts/

echo "--- backup before migrating ---"
sudo systemctl start budget-backup.service

echo "--- sync code to /opt/budget ---"
sudo rsync -a --delete --exclude __pycache__ ~/budget/app ~/budget/scripts ~/budget/migrations /opt/budget/
sudo cp ~/budget/requirements.txt /opt/budget/requirements.txt
sudo chown -R ubuntu:budget /opt/budget
sudo chmod -R u=rwX,g=rX,o= /opt/budget

echo "--- venv sync ---"
# python -m pip: the bin/pip launcher still points at the old ~/budget venv
/opt/budget/.venv/bin/python -m pip install -q --disable-pip-version-check -r /opt/budget/requirements.txt </dev/null

echo "--- migrations (as the budget user, same sandbox as the service) ---"
sudo systemd-run --pipe --wait --quiet -p User=budget -p WorkingDirectory=/opt/budget \
  -p EnvironmentFile=/etc/budget/env -p Environment=HOME=/var/lib/budget -p Environment=PYTHONDONTWRITEBYTECODE=1 \
  -p ProtectSystem=strict -p ProtectHome=yes -p ReadWritePaths=/var/lib/budget -p PrivateTmp=yes -p NoNewPrivileges=yes \
  /opt/budget/.venv/bin/python -m migrations.runner </dev/null  # else it could eat the rest of this script

echo "--- restarting service ---"
sudo systemctl restart budget
sleep 3
systemctl is-active budget
curl -fsS -o /dev/null -w "GET /health -> %{http_code}\n" http://127.0.0.1:5758/health
echo "remote steps finished"
REMOTE

echo ""
echo "Deploy complete."
