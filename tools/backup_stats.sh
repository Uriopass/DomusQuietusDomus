#!/bin/bash
# Sends the site's statistics, which can't be computed again, to Google Drive: one file, replaced each day
# (Drive keeps its previous versions for 30 days). Run by cron on the server, with gdrive2 logged in.
# The live page warns when the last success, .drive-ok, is more than two days old.
set -euo pipefail
cd "$(dirname "$0")/.."
copies="${DOMUS_COPIES:-$HOME/domus-sauvegardes}"
file="$copies/domus_stats.bak.daily.tar.gz"
python3 -c 'import json, sys; [json.load(open(f)) for f in sys.argv[1:]]' daily.json views.json actions.json google.json
tar -czf "$file" daily.json views.json actions.json google.json
# A login that expired makes gdrive2 wait for ever
if [ -s "$copies/.drive-id" ]; then
    timeout 300 /usr/local/bin/gdrive2 files update "$(cat "$copies/.drive-id")" "$file"
else
    timeout 300 /usr/local/bin/gdrive2 files upload --print-only-id "$file" > "$copies/.drive-id.part"
    mv "$copies/.drive-id.part" "$copies/.drive-id"
fi
touch "$copies/.drive-ok"
