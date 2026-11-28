#!/usr/bin/env bash
# Samples memory, CPU and disk on a trial Server every 2 seconds and prints the peaks on stop.
# Runs on the Linux trial machine, not on a Mac.
set -euo pipefail

usage() {
  echo "usage: scripts/trial-sample.sh run <log> <adops-dir>   (stop with Ctrl-C or kill)" >&2
  echo "       scripts/trial-sample.sh peaks <log>" >&2
  exit 2
}

peaks() {
  awk '$2 ~ /^(mem_used_mb|cpu_pct|disk_used_mb|adops_dir_mb)$/ {
         if (!($2 in max) || $3 > max[$2]) max[$2] = $3
       }
       END { for (k in max) printf "peak %s %s\n", k, max[k] }' "$1" | sort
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

sample() {
  local log="$1" dir="$2" now
  now=$(date -u +%H:%M:%S)
  measure_cpu
  {
    free -m | awk -v t="$now" '/^Mem:/ { print t, "mem_used_mb", $2 - $7 }'
    echo "$now cpu_pct $cpu"
    df -BM --output=used / | awk -v t="$now" 'NR == 2 { sub("M", "", $1); print t, "disk_used_mb", $1 }'
    { sudo du -sm "$dir" 2>/dev/null || true; } | awk -v t="$now" '{ print t, "adops_dir_mb", $1 }'
    { docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' 2>/dev/null || true; } \
      | awk -v t="$now" '{ print t, "docker", $0 }'
  } >>"$log"
}

run() {
  local log="$1" dir="$2" stopping=0
  # The trap only sets a flag, so the peaks are printed to the terminal, never into the log.
  trap 'stopping=1' INT TERM
  measure_cpu
  while (( ! stopping )); do
    sleep 2 || true
    sample "$log" "$dir"
  done
  peaks "$log"
}

case "${1:-}" in
  run) [[ $# -eq 3 ]] || usage; run "$2" "$3" ;;
  peaks) [[ $# -eq 2 ]] || usage; peaks "$2" ;;
  *) usage ;;
esac
