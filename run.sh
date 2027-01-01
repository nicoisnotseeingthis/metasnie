#!/bin/sh
cd "$(dirname "$0")" || exit 1
export RUNS_ON="${RUNS_ON:-VPS}" REPORT_NOW=1

own() { .venv/bin/python -m pip --version >/dev/null 2>&1; }
mkdir -p state
own || python3 -m venv .venv >/dev/null 2>&1
if own; then py=.venv/bin/python stamp=.venv/installed; else py=python3 stamp=state/installed; fi

stop() { [ -n "$pid" ] && kill -TERM "$pid" 2>/dev/null && wait "$pid"; exit 0; }
trap stop INT TERM

me=$(cksum run.sh)
pause=2
while true; do
  git add -A lists    # so a list that was made here and is on GitHub by now doesn't stop the update
  git pull -q --rebase --autostash || echo "could not update, running the version that is here"
  [ -z "$(git ls-files -u)" ] || git reset -q --hard    # changes made here that don't fit any more stay in git stash
  [ "$(cksum run.sh)" = "$me" ] || exec sh run.sh
  needs=$(cksum requirements.txt)
  if [ "$needs" != "$(cat "$stamp" 2>/dev/null)" ]; then
    "$py" -m pip install -q -r requirements.txt && echo "$needs" > "$stamp"
  fi
  began=$(date +%s)
  "$py" headless.py &
  pid=$!
  wait "$pid"
  pid= REPORT_NOW=
  if [ $(($(date +%s) - began)) -gt 300 ]; then pause=2; fi
  sleep "$pause"
  pause=$((pause * 2))
  if [ "$pause" -gt 60 ]; then pause=60; fi
done
