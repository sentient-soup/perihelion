#!/usr/bin/env bash
# Nightly pool maintenance: guarded snapraid sync, mirror to the 20TB, scrub.
#
# Replaces backup-tier.sh (the hot/cold mirrors, retired with the SnapRAID
# move). One script because both jobs need the same guard. A data disk that
# failed to mount (fstab nofail) leaves the mergerfs pool up but missing a
# disk's worth of files, and both jobs would commit that loss: sync drops the
# parity for those files, and the mirror deletes them from the only other copy.
# That is the 2026-09-04 failure mode, now with two ways to make it permanent.
#
# Cron (root's crontab, nightly; the host runs UTC, so this is 02:30 MST):
#   30 9 * * * /opt/homelab/docker/bootstrap/backup-pool.sh
#
# One-time setup on the host:
#   sudo touch /mnt/disk{1,2,3,4}/.disk-ok /mnt/backup/.disk-ok   # one per real filesystem
#   echo 'DSCD_URL=<webhook>' | sudo tee /etc/default/discord-notify && sudo chmod 600 /etc/default/discord-notify
#
# Requires: snapraid, rsync, curl. Log: /var/log/backup-pool.log. Failures
# ping Discord.
set -euo pipefail

BACKUP=/mnt/backup
DEST="${BACKUP}/pool"
# Deleted and overwritten files land here (one dir per night) instead of
# vanishing, so a mistake on the pool survives the next mirror for TRASH_DAYS.
TRASH="${BACKUP}/pool-deleted"
TRASH_DAYS=30
# Removals since the last sync before we refuse to proceed. Routine churn is
# *arr upgrades (an old file removed for a new one): tens a day, not hundreds.
MAX_REMOVED=500

# shellcheck source=/dev/null
[[ -r /etc/default/discord-notify ]] && . /etc/default/discord-notify
exec >>/var/log/backup-pool.log 2>&1
echo "======== $(date -Iseconds) start"

fail() {
    echo "ABORT: $*"
    [[ -n "${DSCD_URL:-}" ]] && curl -fsS -H 'Content-Type: application/json' \
        -d "{\"content\":\"phis4 backup-pool: $*\"}" "${DSCD_URL}" >/dev/null || true
    exit 1
}
trap 'fail "line ${LINENO} exited $?"' ERR

exec 9>/run/backup-pool.lock
flock -n 9 || fail "previous run still going"

# Every pool branch, by the same /mnt/disk* glob the fstab pool line uses, and
# not snapraid.conf's data list: a disk can be in the pool before it is in
# snapraid (disk4, 2026-12), and then snapraid diff cannot see its files
# vanish, so this check is the only thing guarding them.
# A sentinel and not mountpoint(1): an unmounted mountpoint is just an empty
# directory on the nvme, and a missing branch does not stop the pool mounting.
for d in /mnt/disk* "${BACKUP}"; do
    [[ -f "${d}/.disk-ok" ]] || fail "${d}/.disk-ok missing, ${d} is not mounted"
done

# diff exits 2 when a sync is needed (the usual case), 1 on error.
rc=0
out="$(snapraid diff)" || rc=$?
(( rc <= 2 )) || fail "snapraid diff exited ${rc}"
removed="$(awk '$2=="removed" && $1~/^[0-9]+$/{print $1}' <<<"${out}")"
[[ "${removed}" =~ ^[0-9]+$ ]] || fail "could not read the removed count from snapraid diff"
(( removed <= MAX_REMOVED )) || fail "${removed} files removed since last sync (limit ${MAX_REMOVED}). Nothing synced or mirrored. Check snapraid diff, then sync by hand"
echo "snapraid diff: ${removed} removed"
if (( rc == 2 )); then
    snapraid sync
fi

# Mirror exactly the set parity protects: snapraid.conf's excludes (download
# dirs, lost+found) carry over as-is, since an anchored /dir/ means the same to
# both. -H keeps *arr hardlinks single on the backup too.
# rc 24 (files vanished mid-run) is normal on a live pool. On a read error
# rsync exits 23 and skips all deletions, which is the behaviour we want.
rc=0
rsync -aH --delete --stats \
    --exclude='snapraid.content*' \
    --exclude-from=<(awk '$1=="exclude"{print $2}' /etc/snapraid.conf) \
    --backup --backup-dir="${TRASH}/$(date +%F)" \
    /mnt/pool/ "${DEST}/" || rc=$?
(( rc == 0 || rc == 24 )) || fail "rsync to ${DEST} exited ${rc}"
find "${TRASH}" -mindepth 1 -maxdepth 1 -type d -mtime +"${TRASH_DAYS}" -exec rm -rf {} + 2>/dev/null || true

# 8% of blocks a night, oldest first: every block is re-read about every 12
# days, which is what catches silent corruption before a disk failure needs it.
snapraid scrub -p 8 -o 10

echo "======== $(date -Iseconds) done"
