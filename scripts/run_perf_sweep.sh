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
EXTRA_CAPTURE_ARGS=()

usage() {
  cat <<'EOF'
Usage:
  run_perf_sweep.sh [options]

Options:
  --nodes "5,15,25"       Comma-separated node counts
  --rates "10,30,50"      Comma-separated rates (msg/s)
  --duration SEC           Python test duration per run (default: 10)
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

echo "nodes,rate,sent,received,dropped,drop_rate_percent,avg_rtt_s,p50_rtt_s,p95_rtt_s,p99_rtt_s,min_rtt_s,max_rtt_s,avg_cpu_percent,peak_memory_mb,run_dir,exit_code" > "$SUMMARY_CSV"

extract_resource_metric() {
  local file="$1"
  local key="$2"
  awk -F'=' -v k="$key" '$1==k {print $2}' "$file" | tail -n1
}

extract_rtt_field() {
  local metrics_file="$1"
  local field="$2"
  awk -v f="$field" '
    match($0, f "=([0-9.]+)s", m) { print m[1] }
  ' "$metrics_file" | tail -n1
}

extract_summary_field() {
  local metrics_file="$1"
  local label="$2"
  awk -v lbl="$label" '
    $0 ~ "^[[:space:]]*" lbl ":" {
      sub(/^[[:space:]]*[a-z_]+:[[:space:]]*/, "")
      sub(/[[:space:]].*/, "")
      print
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
      -- --rate "$rate" --duration "$DURATION" --nodes "$nodes"
    run_exit=$?
    set -e

    run_dir="$(ls -dt "$OUTPUT_ROOT"/*_"$tag" 2>/dev/null | head -n1 || true)"
    if [[ -z "$run_dir" || ! -d "$run_dir" ]]; then
      echo "[WARN] Could not find run directory for tag: $tag"
      echo "${nodes},${rate},NA,NA,NA,NA,NA,NA,NA,NA,NA,NA,NA,NA,NA,${run_exit}" >> "$SUMMARY_CSV"
      continue
    fi

    resource_stats_file="$run_dir/daemon_resource_stats.txt"
    parsed_metrics_file="$run_dir/parsed_test_metrics.txt"

    avg_cpu="NA"; peak_mem="NA"
    sent="NA"; recvd="NA"; dropped="NA"; drop_rate="NA"
    avg_rtt="NA"; p50_rtt="NA"; p95_rtt="NA"; p99_rtt="NA"
    min_rtt="NA"; max_rtt="NA"

    if [[ -f "$resource_stats_file" ]]; then
      avg_cpu="$(extract_resource_metric "$resource_stats_file" "cpu_percent_avg")"
      peak_mem="$(extract_resource_metric "$resource_stats_file" "rss_mb_max")"
      [[ -z "$avg_cpu" ]] && avg_cpu="NA"
      [[ -z "$peak_mem" ]] && peak_mem="NA"
    fi

    if [[ -f "$parsed_metrics_file" && -s "$parsed_metrics_file" ]]; then
      sent="$(extract_summary_field "$parsed_metrics_file" "sent")"
      recvd="$(extract_summary_field "$parsed_metrics_file" "received")"
      dropped="$(extract_summary_field "$parsed_metrics_file" "dropped")"
      drop_rate="$(awk '/^[[:space:]]*dropped:/ { if (match($0, /\(([0-9.]+)%\)/, m)) print m[1] }' "$parsed_metrics_file" | tail -n1)"

      avg_rtt="$(extract_rtt_field "$parsed_metrics_file" "avg")"
      p50_rtt="$(extract_rtt_field "$parsed_metrics_file" "p50")"
      p95_rtt="$(extract_rtt_field "$parsed_metrics_file" "p95")"
      p99_rtt="$(extract_rtt_field "$parsed_metrics_file" "p99")"
      min_rtt="$(extract_rtt_field "$parsed_metrics_file" "min")"
      max_rtt="$(extract_rtt_field "$parsed_metrics_file" "max")"

      for var in sent recvd dropped drop_rate avg_rtt p50_rtt p95_rtt p99_rtt min_rtt max_rtt; do
        [[ -z "${!var}" ]] && eval "$var=NA"
      done
    fi

    echo "${nodes},${rate},${sent},${recvd},${dropped},${drop_rate},${avg_rtt},${p50_rtt},${p95_rtt},${p99_rtt},${min_rtt},${max_rtt},${avg_cpu},${peak_mem},${run_dir},${run_exit}" >> "$SUMMARY_CSV"
  done
done

echo "\nSweep complete. Summary CSV: $SUMMARY_CSV"
echo "Next: python3 ${PROJECT_ROOT}/scripts/plot_perf_metrics.py --csv $SUMMARY_CSV --out-dir ${PROJECT_ROOT}/results/plots"
