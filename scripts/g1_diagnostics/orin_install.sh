#!/bin/bash
set -eu
umask 077
cd "$HOME/.local/share/g1-diagnostics"
python3 -m py_compile g1_recorder.py g1_rtc_archive.py orin_watch.py orin_sources.py
test -r /data/logs/hal.INFO || { echo "HAL log unavailable"; ls -ld /data/logs/hal* |tail; exit 1; }
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/g1-diagnostics.service" <<'UNIT'
[Unit]
Description=G1 read-only diagnostic capture
[Service]
Type=simple
WorkingDirectory=%h/.local/share/g1-diagnostics
ExecStart=/bin/bash %h/.local/share/g1-diagnostics/start.sh
UMask=0077
Nice=10
NoNewPrivileges=yes
LimitCORE=0
LimitFSIZE=64M
Restart=on-failure
RestartSec=60
[Install]
WantedBy=default.target
UNIT
cat > start.sh <<'START'
set -e
export PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python
for pkg in /home/agi/app/{lib,local/lib}/python3*/{site,dist}-packages /home/agi/app/bin/*/*/lib/python3*/site-packages; do
  if [[ -d "$pkg/cosine_bus" || -d "$pkg/genie_msgs_pb" || -d "$pkg/sensor_msgs_pb" ]]; then
    export PYTHONPATH="$pkg:${PYTHONPATH:-}"
  fi
done
export LD_LIBRARY_PATH="/home/agi/app/lib:${LD_LIBRARY_PATH:-}"
exec /usr/bin/python3 orin_watch.py
START
systemctl --user daemon-reload
systemctl --user enable g1-diagnostics.service
systemctl --user restart g1-diagnostics.service
sleep 7
systemctl --user is-active g1-diagnostics.service
folder=$(ls -td "$HOME"/.local/state/g1-diagnostics/run-* | head -1)
echo "$folder"
for f in hal.txt journal.txt processes.txt topics.txt dds-start.log; do
  echo "$f"
  tail -c 1200 "$folder/$f" 2>/dev/null || true
  echo
done
loginctl show-user "$USER" -p Linger || true
echo 'Diagnostics v3'
head -1 "$folder/interfaces.txt"
python3 - "$folder" <<'PY'
import json,sys
from pathlib import Path
from collections import Counter
d=Path(sys.argv[1])
for stream in ('hal','orin'):
 counts=Counter()
 for f in d.glob('g1-'+stream+'-*'):
  with f.open('rb') as data:
   for line in data:
    try: row=json.loads(line)
    except ValueError: continue
    counts[row['event']]+=1
    if row['event']=='health':health=(row['dropped'],row['error'])
 print(stream,dict(counts),'last health (drops,error)',health if counts['health'] else 'waiting')
PY
