#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"
home="$(pwd -P)"
start_unit(){
  local name="$1"
  shift
  if systemctl -q is-active "$name"; then return; fi
  sudo -n systemd-run --quiet --collect --unit="$name" --uid="$(id -u)" --gid="$(id -g)" \
    --working-directory="$home" -p UMask=0077 -p NoNewPrivileges=true -p Restart=on-failure \
    -p RestartSec=4s --setenv="HOME=$HOME" "$@"
}
start_qbt(){
  .venv/bin/python prepare.py
  start_unit magnet-boost-qbt "$home/runtime/qbittorrent-nox" "--profile=$home/runtime/profile" --confirm-legal-notice --webui-port=18932
}
case "${1:-status}" in
  setup)
    python3 -m venv .venv
    .venv/bin/python -m pip install --only-binary=:all: -r requirements.txt
    .venv/bin/python prepare.py ;;
  qbt) start_qbt ;;
  mode|add)
    .venv/bin/python -B boost.py "$@" ;;
  start)
    shift
    case "${*:-}" in ""|--rcm|--local-only) ;; *) echo 'Expected --rcm or --local-only' >&2; exit 2 ;; esac
    start_qbt
    start_unit magnet-boost-worker "$home/.venv/bin/python" -Bu "$home/boost.py" run "$@" ;;
  stop)
    for n in magnet-boost-worker magnet-boost-qbt; do
      if systemctl is-active -q "$n"; then sudo -n systemctl stop "$n"; fi
    done ;;
  status)
    systemctl is-active magnet-boost-qbt magnet-boost-worker || true
    if systemctl -q is-active magnet-boost-qbt; then
      .venv/bin/python -B boost.py status
    fi ;;
  *) echo 'usage: bash dev.sh setup|qbt|start [--rcm|--local-only]|mode local|mode standard|add -|status|stop' >&2; exit 2 ;;
esac
