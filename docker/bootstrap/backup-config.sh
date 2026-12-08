#!/usr/bin/env bash
# Nightly dated snapshot of everything that is not on the pool, to the 20TB.
#
# Covers the nvme: container config, the k8s volumes, host config, and the
# secrets that exist nowhere else (gitignored .secrets.env files, the
# sealed-secrets controller key). Each snapshot is hardlinked against the
# previous one, so a night costs only what changed, and a bad config change is
# not mirrored over the last good copy: you can go back KEEP days.
#
# Databases are copied consistently, not file-by-file. Every SQLite db (the
# *arr apps, Jellyfin, Vaultwarden, Pi-hole, Home Assistant, ...) goes through
# SQLite's online backup API, since a plain copy of a live WAL-mode db can tear.
# This replaces backup-vaultwarden.sh, which did that for one db. Immich's
# Postgres is dumped with pg_dumpall instead of copying its data dir, and
# Authentik's (a k8s local-path PVC) with pg_dump.
#
# Not covered here: the Nextcloud AIO docker volumes. Use AIO's own backup
# (README, Backups).
#
# Cron (root's crontab, nightly; the host runs UTC, so this is 01:30 MST):
#   30 8 * * * /opt/homelab/docker/bootstrap/backup-config.sh
#
# Restore: files keep their absolute path inside the snapshot, e.g.
#   /mnt/backup/config/latest/srv/phis4/config/radarr/
# Stop the container first, rsync -a the directory back. For Immich, see the
# README.
#
# Requires: rsync, sqlite3, docker, k3s. Same sentinel and Discord setup as
# backup-pool.sh. Log: /var/log/backup-config.log.
set -euo pipefail

BACKUP=/mnt/backup
ROOT="${BACKUP}/config"
KEEP=30
SNAP="${ROOT}/$(date +%F)"
SOURCES=(
    /srv/phis4/config               # docker app config (CONFIG_DIR)
    /srv/pihole                     # k8s Pi-hole PV
    /var/lib/rancher/k3s/storage    # k8s local-path PVCs (Home Assistant)
    /etc                            # fstab, snapraid.conf, smartd, docker drop-ins
    /var/spool/cron/crontabs        # these crons
    /opt/homelab                    # repo checkout, incl. the gitignored secrets
)

# shellcheck source=/dev/null
[[ -r /etc/default/discord-notify ]] && . /etc/default/discord-notify
exec >>/var/log/backup-config.log 2>&1
echo "======== $(date -Iseconds) start"

fail() {
    echo "ABORT: $*"
    [[ -n "${DSCD_URL:-}" ]] && curl -fsS -H 'Content-Type: application/json' \
        -d "{\"content\":\"phis4 backup-config: $*\"}" "${DSCD_URL}" >/dev/null || true
    exit 1
}
trap 'fail "line ${LINENO} exited $?"' ERR

exec 9>/run/backup-config.lock
flock -n 9 || fail "previous run still going"[[ -f "${BACKUP}/.disk-ok" ]] || fail "${BACKUP}/.disk-ok missing, the backup disk is not mounted"

# Secrets inside: root only. Built under .partial so a failed run never
# becomes "latest".
mkdir -p "${ROOT}"
chmod 700 "${ROOT}"
rm -rf "${ROOT}"/*.partial
WORK="${SNAP}.partial"
problems=()

# Everything except the databases, which are handled below. The immich db
# dir is a live Postgres cluster: a file copy of it would look like a backup
# and not restore.
rc=0
rsync -aR --link-dest="${ROOT}/latest" \
    --exclude='/srv/phis4/config/immich/db/'     --exclude='/var/lib/rancher/k3s/storage/*_authentik_*/' \
    --exclude='*.db' --exclude='*.db-*' --exclude='*.sqlite*' \
    "${SOURCES[@]}" "${WORK}/" || rc=$?
(( rc == 0 || rc == 24 )) || fail "rsync exited ${rc}"

# ponytail: matched by extension, not by sniffing headers. A .db that is not
# SQLite fails .backup and is plainly copied instead.
while IFS= read -r -d '' f; do
    dst="${WORK}${f}"
    mkdir -p "${dst%/*}"
    if sqlite3 "${f}" ".backup '${dst}'" 2>/dev/null; then
        chown --reference="${f}" "${dst}"
        chmod --reference="${f}" "${dst}"
    else
        cp -a "${f}" "${dst}" || problems+=("${f}")
    fi
done < <(find "${SOURCES[@]}" -path /srv/phis4/config/immich/db -prune -o \
    -type f \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' \) -print0)

# Restores into an empty cluster; see the README.
docker exec immich_postgres pg_dumpall -U postgres --clean --if-exists \
    | gzip >"${WORK}/immich-db.sql.gz" || problems+=("immich pg_dumpall")

# Authentik's Postgres (k8s, bundled chart). Its pg_hba wants a password even
# on localhost; it goes in on stdin so it never shows up in a process list.
k3s kubectl get secret -n authentik authentik-postgresql-auth -o jsonpath='{.data.password}' | base64 -d     | k3s kubectl exec -i -n authentik authentik-postgresql-0 -- sh -c         'read -r PGPASSWORD; export PGPASSWORD; pg_dump -h 127.0.0.1 -U authentik -d authentik --clean --if-exists'     | gzip >"${WORK}/authentik-db.sql.gz" || problems+=("authentik pg_dump")

# Without this key every SealedSecret in git is undecryptable after a rebuild,
# and each one has to be re-created from plaintext and re-sealed.
k3s kubectl get secret -n infra -l sealedsecrets.bitnami.com/sealed-secrets-key -o yaml \
    >"${WORK}/sealed-secrets-key.yaml" && grep -q 'kind: Secret' "${WORK}/sealed-secrets-key.yaml" \
    || problems+=("sealed-secrets key export")

rm -rf "${SNAP}"
mv "${WORK}" "${SNAP}"
ln -sfn "${SNAP##*/}" "${ROOT}/latest"
find "${ROOT}" -mindepth 1 -maxdepth 1 -type d -name '20??-??-??' | sort | head -n -"${KEEP}" | xargs -r rm -rf

# A partial snapshot is still the best one we have, so it is kept, but loudly.
(( ${#problems[@]} == 0 )) || fail "snapshot ${SNAP##*/} kept, but these failed: ${problems[*]}"
echo "======== $(date -Iseconds) done, $(du -sh "${SNAP}" | cut -f1) apparent"
