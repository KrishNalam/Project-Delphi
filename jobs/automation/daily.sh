#!/usr/bin/env bash
# Run by apply.timer at 8:00: wait for the 8:00 search to add today's jobs, then apply (jobs.py apply).
set -u
cd "$(dirname "$(readlink -f "$0")")/../.." || exit 1
export PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
LOG=jobs/automation/runs/cron.log
mkdir -p jobs/automation/runs

# The search (delphi.service) starts at the same minute; give it up to 30 min to finish. While a oneshot service works
# it's "activating", which `systemctl is-active` counts as not active.
sleep "${DELPHI_WAIT:-60}"
for _ in $(seq 360); do
  [ "$(systemctl --user show -p ActiveState --value delphi.service)" = activating ] || break
  sleep 5
done

echo "=== $(date '+%F %T') apply run start" >>"$LOG"
.venv/bin/python jobs.py apply >>"$LOG" 2>&1
code=$?
echo "=== $(date '+%F %T') apply run end (exit $code)" >>"$LOG"
exit "$code"
