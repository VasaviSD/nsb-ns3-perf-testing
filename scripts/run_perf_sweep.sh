#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CAPTURE_SCRIPT="${PROJECT_ROOT}/scripts/run_nsb_perf_capture.sh"
OUTPUT_ROOT="${OUTPUT_ROOT:-${PROJECT_ROOT}/results}"
SUMMARY_CSV="${SUMMARY_CSV:-${PROJECT_ROOT}/results/perf_summary.csv}"

# Default sweep values requested.
NODES_LIST=(5 15 25 50 100 200)
RATES_LIST=(10 30 50 100 300 500 1000)

DURATION="${DURATION:-10}"
WARMUP="${WARMUP:-1}"
EXTRA_CAPTURE_ARGS=()

usage() {
  cat <<'EOF'
Usage:
  run_perf_sweep.sh [options]

Options:
  --nodes "5,15,25"       Comma-separated node counts
  --rates "10,30,50"      Comma-separated rates (msg/s)
  --duration SEC           Python test duration per run (default: 10)
  --warmup SEC             Python warmup per run (default: 1)
  --summary-csv PATH       Output aggregate CSV (default: results/perf_summary.csv)
  --capture-arg "ARG"      Extra arg forwarded to run_nsb_perf_capture.sh (repeatable)
  -h, --help               Show help

Example:
  ./scripts/run_perf_sweep.sh --duration 20 --capture-arg "--sample-interval" --capture-arg "0.5"
EOF
}

parse_csv_to_array() {
  local csv="$1"
  local -n out_arr=$2
  IFS=',' read -r -a out_arr <<< "$csv"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --nodes)
      parse_csv_to_array "$2" NODES_LIST
      shift 2
      ;;
    --rates)
      parse_csv_to_array "$2" RATES_LIST
      shift 2
      ;;
    --duration)
      DURATION="$2"
      shift 2
      ;;
    --warmup)
      WARMUP="$2"
      shift 2
      ;;
    --summary-csv)
      SUMMARY_CSV="$2"
      shift 2
      ;;
    --capture-arg)
      EXTRA_CAPTURE_ARGS+=("$2")
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 1
      ;;
  esac
done

mkdir -p "$(dirname "$SUMMARY_CSV")"

echo "nodes,rate,avg_rtt_s,avg_cpu_percent,peak_memory_mb,run_dir,exit_code" > "$SUMMARY_CSV"

extract_metric() {
  local file="$1"
  local key="$2"
  awk -F'=' -v k="$key" '$1==k {print $2}' "$file" | tail -n1
}

extract_avg_rtt() {
  local metrics_file="$1"
  # expected line: rate=.. | ... | avg_rtt=1.234s p95=...
  awk '
    /^rate=/ {
      if (match($0, /avg_rtt=([0-9.]+)s/, m)) {
        print m[1]
      }
    }
  ' "$metrics_file" | tail -n1
}

for nodes in "${NODES_LIST[@]}"; do
  for rate in "${RATES_LIST[@]}"; do
    tag="n${nodes}_r${rate}"
    echo "\n=== Sweep run: nodes=${nodes}, rate=${rate} ==="

    set +e
    "$CAPTURE_SCRIPT" \
      --output-root "$OUTPUT_ROOT" \
      --tag "$tag" \
      "${EXTRA_CAPTURE_ARGS[@]}" \
      -- --rate "$rate" --duration "$DURATION" --warmup "$WARMUP" --nodes "$nodes"
    run_exit=$?
    set -e

    run_dir="$(ls -dt "$OUTPUT_ROOT"/*_"$tag" 2>/dev/null | head -n1 || true)"
    if [[ -z "$run_dir" || ! -d "$run_dir" ]]; then
      echo "[WARN] Could not find run directory for tag: $tag"
      echo "${nodes},${rate},NA,NA,NA,NA,${run_exit}" >> "$SUMMARY_CSV"
      continue
    fi

    resource_stats_file="$run_dir/daemon_resource_stats.txt"
    parsed_metrics_file="$run_dir/parsed_test_metrics.txt"

    avg_cpu="NA"
    peak_mem="NA"
    avg_rtt="NA"

    if [[ -f "$resource_stats_file" ]]; then
      avg_cpu="$(extract_metric "$resource_stats_file" "cpu_percent_avg")"
      peak_mem="$(extract_metric "$resource_stats_file" "rss_mb_max")"
      [[ -z "$avg_cpu" ]] && avg_cpu="NA"
      [[ -z "$peak_mem" ]] && peak_mem="NA"
    fi

    if [[ -f "$parsed_metrics_file" ]]; then
      avg_rtt="$(extract_avg_rtt "$parsed_metrics_file")"
      [[ -z "$avg_rtt" ]] && avg_rtt="NA"
    fi

    echo "${nodes},${rate},${avg_rtt},${avg_cpu},${peak_mem},${run_dir},${run_exit}" >> "$SUMMARY_CSV"
  done
done

echo "\nSweep complete. Summary CSV: $SUMMARY_CSV"
echo "Next: python3 ${PROJECT_ROOT}/scripts/plot_perf_metrics.py --csv $SUMMARY_CSV --out-dir ${PROJECT_ROOT}/results/plots"
