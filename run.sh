#!/bin/bash
# Start SAR Lab at http://localhost:8820 (and open it).
#   ./run.sh                       sample collection
#   ./run.sh bundle.tar.gz         a tarball of sar files from any number of hosts
#   ./run.sh /var/log/sa           this machine's sa directory
#   ./run.sh bundle.tar.gz --tz Asia/Kolkata     text captures that carry no timezone
cd "$(dirname "$0")"
URL=http://localhost:8820
SRC="${1:-data/collection.tar.gz}"; shift 2>/dev/null || true
opener=$(command -v open || command -v xdg-open || echo true)
if curl -s -m 2 -o /dev/null "$URL/api/status"; then echo "Already running: $URL"; "$opener" "$URL"; exit 0; fi
if [ ! -e "$SRC" ]; then
  echo "No such path: $SRC"
  echo "Build the sample collection with:  python3 make_tar.py"
  exit 1
fi
( sleep 2; "$opener" "$URL" ) >/dev/null 2>&1 &
exec python3 -u app.py "$SRC" "$@"
