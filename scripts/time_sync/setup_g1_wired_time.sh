#!/usr/bin/env bash
# Run as the desktop user: bash scripts/time_sync/setup_g1_wired_time.sh
# Use --g1-only to keep the existing desktop Chrony configuration.
# Stop robot control before running: initial clock correction can step time.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
case "$*" in
    "") configure_host=yes ;;
    --g1-only) configure_host=no ;;
    *) echo "Usage: $0 [--g1-only]" >&2; exit 2 ;;
esac
KEY="${ORIN_KEY:-$ROOT/.local/robot/orin_g1_ed25519}"
SSH=(env -u LD_LIBRARY_PATH -u LD_PRELOAD /usr/bin/ssh -i "$KEY"
     -o BatchMode=yes -o ConnectTimeout=8 agi@10.42.0.101)

# Use the same source address as the G1 SDK, even with two NICs on this subnet.
route_json="$(ip -j -4 route get 10.42.0.101)"
route="$(python3 -c '
import ipaddress, json, sys
r, = json.load(sys.stdin)
src = ipaddress.IPv4Address(r["prefsrc"])
if src not in ipaddress.IPv4Network("10.42.0.0/24").hosts() or str(src) == "10.42.0.101" or r.get("gateway"):
    sys.exit("Expected a direct G1 link on 10.42.0.0/24")
print(src, r["dev"])
' <<< "$route_json")"
read -r host_ip host_dev <<< "$route"
echo "G1 time source: $host_ip via $host_dev"
check_stopped() {
python3 - <<'PY'
import json, urllib.request
from urllib.error import URLError
try:
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:9002/api/client/status', timeout=4) as r:
        s = json.load(r)['data']
except URLError as e:
    raise SystemExit('Cannot verify client status; start the client UI with control stopped, then retry: '+str(e))
if s.get('control_running') is not False or s.get('inference_running') is not False or s.get('control_requested'):
    raise SystemExit('Stop Control and Infer in the UI before configuring time sync.')
PY
}
check_stopped
"${SSH[@]}" 'sudo -n /usr/bin/bash -c "true"'
if [[ "$configure_host" == yes ]]; then
sudo -v
sudo /usr/bin/bash -s -- "$host_ip" "$host_dev" <<'HOST'
set -euo pipefail
backup="/var/backups/g1-wired-time-$(date +%Y%m%d_%H%M%S)"
mkdir -p "$backup"
cp -a /etc/systemd/timesyncd.conf "$backup/"
if [[ -d /etc/chrony ]]; then cp -a /etc/chrony "$backup/"; fi
if ! command -v chronyd >/dev/null; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y chrony
fi
cat > /etc/chrony/chrony.conf <<'CONF'
# Desktop is the time authority for the directly connected G1.
pool ntp.ubuntu.com iburst maxsources 4 maxpoll 8
driftfile /var/lib/chrony/chrony.drift
rtcsync
makestep 1.0 3
# Serve the desktop clock even when no Internet source is available.
local stratum 10
allow 10.42.0.101/32
logdir /var/log/chrony
CONF
chronyd -p -f /etc/chrony/chrony.conf >/dev/null
systemctl disable --now systemd-timesyncd.service 2>/dev/null || true
if command -v ufw >/dev/null && LC_ALL=C ufw status | grep -q '^Status: active'; then
    ufw allow in on "$2" from 10.42.0.101 to "$1" port 123 proto udp
fi
systemctl enable chrony.service
systemctl restart chrony.service
systemctl is-active --quiet chrony.service
echo "Host configuration backup: $backup"
chronyc tracking
HOST
fi

# Verify NTP over the actual robot-to-PC cable BEFORE changing its time source.
"${SSH[@]}" python3 - "$host_ip" <<'PY'
import socket, struct, sys, time
host_ip = sys.argv[1]
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(4)
s.connect((host_ip, 123))
packet = bytearray(48); packet[0] = 0x23
now = time.time() + 2208988800
struct.pack_into('!II', packet, 40, int(now), int((now % 1)*2**32))
s.send(packet); data = s.recv(512)
if len(data) < 48 or data[0] >> 6 == 3 or not 1 <= data[1] <= 15 or data[24:32] != packet[40:48]:
    raise SystemExit('Host NTP is not ready; robot configuration was NOT changed. Retry shortly.')
print(f'Robot received valid NTP response from {host_ip}, stratum {data[1]}')
PY
check_stopped
"${SSH[@]}" sudo -n /usr/bin/bash -s -- "$host_ip" <<'ROBOT'
set -euo pipefail
backup="/var/backups/g1-wired-time-$(date +%Y%m%d_%H%M%S)"
mkdir -p "$backup" /etc/systemd/timesyncd.conf.d
cp -a /etc/systemd/timesyncd.conf "$backup/"
cp -a /etc/systemd/timesyncd.conf.d "$backup/"
cat > /etc/systemd/timesyncd.conf.d/zz-g1-wired-host.conf <<CONF
[Time]
NTP=
NTP=$1
FallbackNTP=
PollIntervalMinSec=16
PollIntervalMaxSec=32
CONF
systemctl enable systemd-timesyncd.service
systemctl restart systemd-timesyncd.service
echo "Robot configuration backup: $backup"
ROBOT
for attempt in {1..12}; do
    state="$("${SSH[@]}" 'timedatectl show-timesync --all; timedatectl show -p NTPSynchronized')"
    if grep -Fxq "ServerAddress=$host_ip" <<< "$state" && grep -Fxq 'NTPSynchronized=yes' <<< "$state"; then
        "${SSH[@]}" 'timedatectl timesync-status'
        echo 'Wired time source selected. Restart the Open-RAIL client to discard old timestamped data.'
        exit 0
    fi
    echo "Waiting for robot synchronization ($attempt/12)..."
    sleep 5
done
echo 'Configuration installed, but synchronization was not confirmed. Check robot timedatectl timesync-status.' >&2
exit 1
