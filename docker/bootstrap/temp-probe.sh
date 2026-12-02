#!/usr/bin/env bash
# Pushes every temperature the host can read to VictoriaMetrics.
#
# Temporary instrumentation while the new enclosure's airflow is unproven.
# Two sources, together covering everything readable:
#   - kernel hwmon (sysfs): CPU package/cores, NVMe, chipset, ACPI zones,
#     whatever drivers are loaded. No lm-sensors needed.
#   - smartctl: each spinning disk, including the ones behind the DAS's
#     USB-SATA bridge, which hwmon cannot see.
#
# Cron (every minute, ROOT's crontab, since smartctl needs raw disk access):
#   sudo crontab -e
#   * * * * * /opt/homelab/docker/bootstrap/temp-probe.sh
#
# Requires: smartmontools, curl. Pushes to the import endpoint by IP, same as
# wifi-probe.sh, so no scrape job is needed.
#
# Not "set -e": one unreadable sensor or disk must not drop the rest.
set -u

export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

VM_URL="${VM_URL:-http://192.168.1.215:8428/api/v1/import/prometheus}"
HOST="$(hostname)"

{
    # The hwmon index is in the labels only to keep two same-named chips (two
    # NVMe drives) apart; it can renumber across reboots, chip+sensor cannot.
    for f in /sys/class/hwmon/hwmon*/temp*_input; do
        v="$(cat "${f}" 2>/dev/null)" || continue
        d="${f%/*}"
        s="${f##*/}"; s="${s%_input}"
        label="$(cat "${d}/${s}_label" 2>/dev/null || echo "${s}")"
        printf '%s %s %s %s\n' "${d##*/}" "$(cat "${d}/name")" "${label// /_}" "${v}"
    done | awk -v h="${HOST}" '
        { printf "hwmon_temp_celsius{host=\"%s\",hwmon=\"%s\",chip=\"%s\",sensor=\"%s\"} %.1f\n", h, $1, $2, $3, $4 / 1000 }'

    # --scan supplies the -d type each disk needs (sat for the USB bridge).
    # -n standby skips a spun-down disk instead of waking it every minute; it
    # just has no sample until it spins up again. Labelled by serial because
    # sdX letters reshuffle across reboots and USB reconnects.
    smartctl --scan | while read -r dev _ type _; do
        smartctl -n standby -i -A -d "${type}" "${dev}" | awk -v h="${HOST}" -v d="${dev##*/}" '
            tolower($1 " " $2) == "serial number:"  { s = $3 }
            $2 == "Airflow_Temperature_Cel"         { t = $10 }   # 190, fallback
            $2 == "Temperature_Celsius"             { t = $10 }   # 194, wins (printed after 190)
            $1 == "Temperature:"                    { t = $2 }    # NVMe
            /^Current Drive Temperature:/           { t = $4 }    # SAS
            END { if (t != "") printf "smart_temp_celsius{host=\"%s\",device=\"%s\",serial=\"%s\"} %s\n", h, d, s, t }'
    done
} | curl -sf --max-time 10 --data-binary @- "${VM_URL}" || {
    echo "$(date -Iseconds) ERROR: metrics push to ${VM_URL} failed" >&2
    exit 1
}
