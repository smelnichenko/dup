#!/bin/sh
# The whole pass: scan, hash, signatures, report.
#   dup.sh              rescan every folder already in the index
#   dup.sh FOLDER...    scan these folders, adding new ones
# Run it with sudo to include what only root can read. MIN_SIZE (default 1G) is the report's limit.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dup=dup
[ -x "$here/.venv/bin/dup" ] && dup="$here/.venv/bin/dup"

if [ "$#" -eq 0 ]; then
    "$dup" scan --all
else
    "$dup" scan "$@"
fi
"$dup" hash --all
"$dup" dirsig
"$dup" report --min-size "${MIN_SIZE:-1G}"
