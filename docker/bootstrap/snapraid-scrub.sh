#!/usr/bin/env bash
# Nightly partial SnapRAID scrub: re-reads the oldest-checked 4% of the array
# and verifies it against the stored hashes and parity. Reads through mergerfs
# verify nothing, so this is the only thing that finds silent corruption while
# parity can still repair it.
#
# 4% a night, skipping Mondays, is a full pass about monthly at roughly 20-30
# minutes a night. Mondays (UTC) are left out so it can never meet the monthly
# SMART long test (README, Backups, Disk schedule).
#
# Cron (root's crontab; the host runs UTC, so this is 03:00 MST):
#   0 10 * * 0,2-6 /opt/homelab/docker/bootstrap/snapraid-scrub.sh
#
# Requires: snapraid, curl. Log: /var/log/snapraid-scrub.log. Failures, and
# any error snapraid status reports afterwards, ping Discord.
set -uo pipefail

# shellcheck source=/dev/null
[[ -r /etc/default/discord-notify ]] && . /etc/default/discord-notify
exec >>/var/log/snapraid-scrub.log 2>&1
echo "======== $(date -Iseconds) start"

fail() {
    echo "ABORT: $*"
    [[ -n "${DSCD_URL:-}" ]] && curl -fsS -H 'Content-Type: application/json' \
        -d "{\"content\":\"phis4 snapraid-scrub: $*\"}" "${DSCD_URL}" >/dev/null || true
    exit 1
}

# Fails if backup-pool.sh's sync still holds snapraid's lock: that night is
# skipped and reported, the next one catches up.
snapraid scrub -p 4 -o 10 || fail "snapraid scrub exited $?"
# A clean exit does not by itself mean clean data; status is the verdict.
snapraid status | grep -q 'No error detected' || fail "snapraid status reports errors, run: snapraid status"

echo "======== $(date -Iseconds) done"
