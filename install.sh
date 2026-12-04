#!/usr/bin/env bash
# Install / update tidal-guard on Ubuntu (run on the server from this folder: sudo bash install.sh)
# Safe to re-run: keeps existing config, secrets and state.
set -euo pipefail
cd "$(dirname "$0")"
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }

id tidalguard &>/dev/null || useradd --system --home-dir /var/lib/tidal-guard --shell /usr/sbin/nologin tidalguard
apt-get install -y -qq python3-venv >/dev/null

install -d -m 755 /opt/tidal-guard
install -m 644 tidal_guard.py official_api.py /opt/tidal-guard/
[[ -d /opt/tidal-guard/venv ]] || python3 -m venv /opt/tidal-guard/venv
/opt/tidal-guard/venv/bin/pip install -q --upgrade pip tidalapi==0.8.11

install -d -m 750 -g tidalguard /etc/tidal-guard
[[ -f /etc/tidal-guard/config.toml ]] || install -m 640 -g tidalguard config.example.toml /etc/tidal-guard/config.toml
[[ -f /etc/tidal-guard/secrets.env ]] || install -m 640 -g tidalguard secrets.example.env /etc/tidal-guard/secrets.env
install -d -m 700 -o tidalguard -g tidalguard /var/lib/tidal-guard

# helper: sudo /opt/tidal-guard/run <login|scan|status|test-discord>
cat > /opt/tidal-guard/run <<'EOF'
#!/usr/bin/env bash
set -a; source /etc/tidal-guard/secrets.env; set +a
exec sudo -E -u tidalguard TIDAL_GUARD_CONFIG=/etc/tidal-guard/config.toml \
  /opt/tidal-guard/venv/bin/python /opt/tidal-guard/tidal_guard.py "$@"
EOF
chmod 750 /opt/tidal-guard/run

install -m 644 tidal-guard.service tidal-guard.timer /etc/systemd/system/
systemctl daemon-reload
echo
echo "Installed. Next:"
echo "  1. sudo nano /etc/tidal-guard/config.toml      (mode, Discord channel id)"
echo "  2. sudo nano /etc/tidal-guard/secrets.env      (bot token / webhook)"
echo "  3. sudo /opt/tidal-guard/run test-discord"
echo "  4. sudo /opt/tidal-guard/run login             (account owner opens the link and approves)"
echo "  5. sudo /opt/tidal-guard/run scan              (first snapshot)"
echo "  6. sudo systemctl enable --now tidal-guard.timer"
