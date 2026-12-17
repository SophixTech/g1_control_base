#!/bin/bash
# Only transfer diagnostics code and recordings. Password is read by SSH from the terminal.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
mkdir -p logs/orin
remote=(ssh -T -o ConnectTimeout=8 agi@10.42.0.101)
case "${1:-status}" in
  install)
    tar -cf - -C "$PWD/client/core" g1_recorder.py g1_rtc_archive.py -C "$PWD/scripts/g1_diagnostics" orin_watch.py orin_sources.py orin_install.sh |
      "${remote[@]}" 'set -e; umask 077; mkdir -p ~/.local/share/g1-diagnostics; cd ~/.local/share/g1-diagnostics; tar -xf -; bash orin_install.sh' 2>&1 |tee logs/orin/install.log ;;
  status)
    "${remote[@]}" python3 - < scripts/g1_diagnostics/orin_status.py |tee logs/orin/status.log ;;
  collect)
    out="logs/orin/$(date +%Y%m%d_%H%M%S).tar"
    "${remote[@]}" 'cd ~/.local/state/g1-diagnostics && tar -cf - --exclude="*.part" run-*' > "$out"
    tar -tf "$out" |tail -8; echo "$out" ;;
  stop) "${remote[@]}" 'systemctl --user disable --now g1-diagnostics.service' ;;
  *) echo "Usage: $0 install|status|collect|stop"; exit 2 ;;
esac
