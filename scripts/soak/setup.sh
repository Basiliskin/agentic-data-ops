#!/usr/bin/env bash
# Turns a fresh Trial Machine (scripts/trial-ec2.sh up) into a running stage soak Server on the
# Postgres Warehouse: two scheduled Pipelines, a Source writer timer, an alert receiver and the
# resource sampler. Run it as the ubuntu user from an uploaded copy of the repo's scripts/ folder:
#   bash scripts/soak/setup.sh --wheel <path to adops-*.whl built from main>
# Safe to run again: every step skips what is already there.
set -euo pipefail

SOAK_HOME="${SOAK_HOME:-$HOME/soak}"
SERVER_DIR="$SOAK_HOME/server"
VENV="$SOAK_HOME/venv"
CHECKOUT="$SOAK_HOME/checkout"
BIN="$SOAK_HOME/bin"
STATE_DIR=/var/lib/adops-soak
MIN_FREE_GB="${SOAK_MIN_FREE_GB:-8}"
ALERT_PORT="${SOAK_ALERT_PORT:-8765}"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RELEASE_EXCLUDES=(--exclude=/releases --exclude=/current --exclude=/.env --exclude=/.adops --exclude=/.git)

die() {
  echo "soak-setup: $*" >&2
  exit 1
}

say() {
  echo "soak-setup: $*"
}

usage() {
  echo "usage: scripts/soak/setup.sh --wheel <adops-*.whl>" >&2
  echo "  SOAK_MIN_FREE_GB (default 8) is the free disk the setup needs before it changes anything" >&2
  exit 2
}

check_free_disk() {
  local free_gb
  free_gb=$(df -Pk "$HOME" | awk 'NR == 2 { print int($4 / 1024 / 1024) }')
  if (( free_gb < MIN_FREE_GB )); then
    die "free disk is ${free_gb} GB, below the ${MIN_FREE_GB} GB this setup needs; nothing was changed"
  fi
  say "free disk ${free_gb} GB"
}

save_first_boot() {
  sudo install -d -o "$USER" -g "$USER" "$STATE_DIR"
  if [[ ! -s "$STATE_DIR/first-boot" ]]; then
    uptime -s >"$STATE_DIR/first-boot"
  fi
  say "first boot $(cat "$STATE_DIR/first-boot")"
}

install_host_tools() {
  if ! dpkg -s python3-venv postgresql-client rsync >/dev/null 2>&1; then
    sudo DEBIAN_FRONTEND=noninteractive apt-get update -q
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-venv postgresql-client rsync
  fi
  [[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q "$WHEEL"
  install -d "$BIN"
  install -m 0755 "$SCRIPTS/source_writer.sh" "$SCRIPTS/alert_receiver.py" "$SCRIPTS/../trial-sample.sh" "$BIN/"
}

make_server_folder() {
  if [[ ! -d "$SERVER_DIR" ]]; then
    "$VENV/bin/adops" init "$SERVER_DIR" --demo --no-git
    cp "$SERVER_DIR/.env.example" "$SERVER_DIR/.env"
  fi
  rsync -a "$SCRIPTS/project/" "$SERVER_DIR/"
  grep -A2 '^  stage:$' "$SERVER_DIR/adops.yaml" | grep -q 'type: postgres' \
    || die "stage in $SERVER_DIR/adops.yaml is not on the Postgres Warehouse"
  if [[ ! -e "$SERVER_DIR/current" ]]; then
    mkdir -p "$SERVER_DIR/.adops" "$SERVER_DIR/releases/local"
    rsync -a "${RELEASE_EXCLUDES[@]}" "$SERVER_DIR/" "$SERVER_DIR/releases/local/"
    ln -s ../../.env "$SERVER_DIR/releases/local/.env"
    ln -s ../../.adops "$SERVER_DIR/releases/local/.adops"
    ln -s releases/local "$SERVER_DIR/current"
  fi
}

# The URL is written with tracing off, so `bash -x setup.sh` never prints it.
set_alert_webhook() {
  local tracing=0
  [[ $- == *x* ]] && tracing=1
  { set +x; } 2>/dev/null
  local url="http://127.0.0.1:${ALERT_PORT}/"
  sed -i "s|^ALERT_WEBHOOK_URL=.*|ALERT_WEBHOOK_URL=${url}|" "$SERVER_DIR/.env"
  (( tracing )) && set -x
  say "ALERT_WEBHOOK_URL set in $SERVER_DIR/.env"
}

make_checkout() {
  [[ -d "$CHECKOUT/.git" ]] && return 0
  mkdir -p "$CHECKOUT"
  rsync -a "${RELEASE_EXCLUDES[@]}" "$SERVER_DIR/" "$CHECKOUT/"
  git -C "$CHECKOUT" init -q -b main
  git -C "$CHECKOUT" add -A
  git -C "$CHECKOUT" -c user.name=soak -c user.email=soak@localhost commit -q -m "Soak Project"
  say "deploy checkout at $CHECKOUT"
}

write_unit() {
  local name="$1" body="$2"
  if ! cmp -s <(echo "$body") "/etc/systemd/system/$name" 2>/dev/null; then
    echo "$body" | sudo tee "/etc/systemd/system/$name" >/dev/null
  fi
}

install_units() {
  write_unit adops-soak-alerts.service "[Unit]
Description=adops soak alert receiver
Before=docker.service

[Service]
User=$USER
ExecStart=/usr/bin/python3 $BIN/alert_receiver.py --port $ALERT_PORT --out $STATE_DIR/alerts.jsonl
Restart=always

[Install]
WantedBy=multi-user.target"

  write_unit adops-soak-writer.service "[Unit]
Description=adops soak Source writer tick
After=docker.service

[Service]
Type=oneshot
User=$USER
Environment=SOAK_SERVER_DIR=$SERVER_DIR SOAK_STATE_DIR=$STATE_DIR
ExecStart=/bin/bash $BIN/source_writer.sh"

  write_unit adops-soak-writer.timer "[Unit]
Description=adops soak Source writer every 30 s

[Timer]
OnBootSec=60
OnUnitActiveSec=30
AccuracySec=1

[Install]
WantedBy=timers.target"

  write_unit adops-soak-sampler.service "[Unit]
Description=adops soak resource sampler
After=docker.service

[Service]
ExecStart=/bin/bash $BIN/trial-sample.sh run $STATE_DIR/sample.csv $SERVER_DIR/.adops --interval 60
Restart=always

[Install]
WantedBy=multi-user.target"

  sudo systemctl daemon-reload
  sudo systemctl enable -q adops-soak-alerts.service adops-soak-sampler.service
  # restart, not start, so a rerun picks up updated scripts in $BIN.
  sudo systemctl restart adops-soak-alerts.service adops-soak-sampler.service
}

compose() {
  (cd "$SERVER_DIR" && docker compose "$@")
}

start_databases() {
  compose up -d --wait
  compose exec -T shop psql -v ON_ERROR_STOP=1 -q -U shop -d shop <"$SCRIPTS/project/seed/04_events.sql"
}

build_server_image() {
  local wheel_name
  wheel_name=$(basename "$WHEEL")
  cp "$WHEEL" "$SERVER_DIR/$wheel_name"
  compose --profile server build -q --build-arg "ADOPS_PACKAGE=/build/$wheel_name"
}

adops_in_server() {
  compose --profile server run --rm --no-deps -T dagster_daemon adops "$@" --project /project/current
}

# Both Transform Steps build every model of the shared dbt project, so neither passes until both
# Syncs have loaded once. The first events_sync loads raw_shop.events, then fails its Transform.
load_both_once() {
  local query loaded
  query="SELECT to_regclass('analytics.events') IS NOT NULL"
  query+=" AND to_regclass('analytics.customer_stats') IS NOT NULL"
  loaded=$(compose exec -T warehouse psql -tA -U warehouse -d warehouse_stage -c "$query")
  [[ "$loaded" == t ]] && return 0
  adops_in_server run events_sync --env stage || say "first events_sync Transform failed as expected"
  adops_in_server run shop_sync --env stage
  adops_in_server run events_sync --env stage
}

start_server() {
  (cd "$SERVER_DIR/current" && "$VENV/bin/adops" validate)
  compose --profile server up -d --wait --no-build
  sudo systemctl enable -q --now adops-soak-writer.timer
}

[[ $# -eq 2 && "$1" == --wheel ]] || usage
[[ -f "$2" ]] || die "wheel $2 not found"
WHEEL="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"

check_free_disk
save_first_boot
install_host_tools
make_server_folder
set_alert_webhook
make_checkout
install_units
start_databases
build_server_image
load_both_once
start_server
say "soak Server running in $SERVER_DIR (stage, Postgres Warehouse)"
