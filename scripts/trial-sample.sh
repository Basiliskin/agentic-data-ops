#!/usr/bin/env bash
# Samples memory, CPU and disk on a trial Server and prints the peaks on stop.
# Runs on the Linux trial machine, not on a Mac.
set -euo pipefail

COLUMNS_HEADER="time,mem_used_mb,cpu_pct,disk_used_mb,adops_dir_mb,dlt_mb,compute_logs_mb,releases_mb"
COLUMNS_HEADER+=",warehouse_volume_mb,dagster_meta_volume_mb,shop_volume_mb,container_logs_mb"
DOCKER_VOLUMES_DIR=/var/lib/docker/volumes

usage() {
  echo "usage: scripts/trial-sample.sh run <log> <adops-dir> [--interval <seconds>]   (stop with Ctrl-C or kill)" >&2
  echo "       scripts/trial-sample.sh peaks <log>" >&2
  echo "       scripts/trial-sample.sh trend <log>" >&2
  echo "  <log> is CSV, one row per sample; docker stats lines go to <log>.docker" >&2
  exit 2
}

peaks() {
  awk -F, 'NR == 1 { for (i = 2; i <= NF; i++) name[i] = $i; next }
           { for (i = 2; i <= NF; i++) if ($i != "" && (!(i in max) || $i + 0 > max[i] + 0)) max[i] = $i }
           END { for (i in max) printf "peak %s %s\n", name[i], max[i] }' "$1" | sort
}

trend() {
  python3 - "$1" <<'PY'
import csv
import sys
from datetime import datetime


def hours(stamp):
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").timestamp() / 3600


def slope(points):
    if len(points) < 2:
        return 0.0
    mean_x = sum(x for x, _ in points) / len(points)
    mean_y = sum(y for _, y in points) / len(points)
    spread = sum((x - mean_x) ** 2 for x, _ in points)
    if spread == 0:
        return 0.0
    return sum((x - mean_x) * (y - mean_y) for x, y in points) / spread


with open(sys.argv[1], newline="") as log:
    rows = list(csv.DictReader(log))
columns = [name for name in (rows[0].keys() if rows else []) if name != "time"]
print(f"{'column':<24} {'first':>10} {'last':>10} {'peak':>10} {'per_hour':>10}")
for column in columns:
    points = [(hours(row["time"]), float(row[column])) for row in rows if row[column]]
    if not points:
        print(f"{column:<24} {'-':>10} {'-':>10} {'-':>10} {'-':>10}")
        continue
    values = [value for _, value in points]
    print(
        f"{column:<24} {values[0]:>10.0f} {values[-1]:>10.0f} {max(values):>10.0f}"
        f" {slope(points):>10.1f}"
    )
PY
}

prev_busy=0
prev_total=0
cpu=0

# Sets cpu to the CPU use since the previous call, from the first line of /proc/stat.
measure_cpu() {
  local busy total
  read -r busy total < <(awk '/^cpu / { idle = $5 + $6; for (i = 2; i <= NF; i++) t += $i; print t - idle, t }' /proc/stat)
  cpu=0
  if (( total > prev_total )); then
    cpu=$(( 100 * (busy - prev_busy) / (total - prev_total) ))
  fi
  prev_busy=$busy
  prev_total=$total
}

# Prints the size of each path in MB, or nothing when none of them exists.
size_mb() {
  local present=()
  local path
  for path in "$@"; do
    if sudo test -e "$path"; then
      present+=("$path")
    fi
  done
  (( ${#present[@]} )) || return 0
  sudo du -cm "${present[@]}" 2>/dev/null | awk 'END { print $1 }' || true
}

# Compose names volumes <project>_<volume>, the project being the folder name in lower case
# with anything but letters, digits, - and _ dropped.
compose_project() {
  basename "$1" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-'
}

sample() {
  local log="$1" dir="$2" server project now mem disk container_logs
  server=$(dirname "$dir")
  project=$(compose_project "$server")
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  measure_cpu
  mem=$(free -m | awk '/^Mem:/ { print $2 - $7 }')
  disk=$(df -BM --output=used / | awk 'NR == 2 { sub("M", "", $1); print $1 }')
  container_logs=$(sudo sh -c 'ls /var/lib/docker/containers/*/*-json.log 2>/dev/null' \
    | { mapfile -t logs; (( ${#logs[@]} )) && size_mb "${logs[@]}" || true; })
  printf '%s\n' "$now,$mem,$cpu,$disk,$(size_mb "$dir"),$(size_mb "$dir/dlt"),$(size_mb "$dir/dagster/compute_logs"),$(size_mb "$server/releases"),$(size_mb "$DOCKER_VOLUMES_DIR/${project}_warehouse_data"),$(size_mb "$DOCKER_VOLUMES_DIR/${project}_dagster_meta_data"),$(size_mb "$DOCKER_VOLUMES_DIR/${project}_shop_data"),$container_logs" >>"$log"
  # docker stats takes about 2 s, so it runs in the background to keep the sampling cadence.
  { docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' 2>/dev/null || true; } \
    | awk -v t="$now" '{ print t, "docker", $0 }' >>"$log.docker" &
}

# Microseconds since the epoch, from bash's own clock.
now_us() {
  local now="${EPOCHREALTIME/[.,]/}"
  echo "$now"
}

run() {
  local log="$1" dir="$2" interval="$3" stopping=0 next wait_us
  [[ -s "$log" ]] || echo "$COLUMNS_HEADER" >"$log"
  # The trap only sets a flag, so the peaks are printed to the terminal, never into the log.
  trap 'stopping=1' INT TERM
  measure_cpu
  next=$(( $(now_us) + interval * 1000000 ))
  while (( ! stopping )); do
    wait_us=$(( next - $(now_us) ))
    if (( wait_us > 0 )); then
      sleep "$(printf '%d.%06d' $(( wait_us / 1000000 )) $(( wait_us % 1000000 )))" & wait $! || true
    fi
    (( stopping )) && break
    sample "$log" "$dir"
    next=$(( next + interval * 1000000 ))
    (( next > $(now_us) )) || next=$(now_us)
  done
  jobs -p | xargs -r kill 2>/dev/null || true
  wait
  peaks "$log"
}

case "${1:-}" in
  run)
    if [[ $# -eq 3 ]]; then
      run "$2" "$3" 2
    elif [[ $# -eq 5 && "$4" == --interval && "$5" =~ ^[1-9][0-9]*$ ]]; then
      run "$2" "$3" "$5"
    else
      usage
    fi
    ;;
  peaks) [[ $# -eq 2 ]] || usage; peaks "$2" ;;
  trend) [[ $# -eq 2 ]] || usage; trend "$2" ;;
  *) usage ;;
esac
