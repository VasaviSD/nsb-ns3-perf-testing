#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

NSB_NS3_BASE_DIR="${NSB_NS3_BASE_DIR:-}"
DAEMON_DIR="${DAEMON_DIR:-${NSB_NS3_BASE_DIR:+${NSB_NS3_BASE_DIR}/nsb}}"
NS3_DIR="${NS3_DIR:-${NSB_NS3_BASE_DIR:+${NSB_NS3_BASE_DIR}/ns-3-dev}}"
VENV_DIR="${VENV_DIR:-${PROJECT_ROOT}/.venv}"
DAEMON_CMD="${DAEMON_CMD:-./build/nsb_daemon config.yaml}"
NS3_CMD="${NS3_CMD:-./ns3 run scratch/nsb-testing-tcp.cc}"
PYTHON_CMD_BASE="${PYTHON_CMD_BASE:-}"
SAMPLE_INTERVAL="${SAMPLE_INTERVAL:-1}"
STARTUP_SLEEP="${STARTUP_SLEEP:-3}"
OUTPUT_ROOT="${OUTPUT_ROOT:-${PROJECT_ROOT}/results}"

RUN_TAG=""
PY_ARGS=()

usage() {
  cat <<'EOF'
Usage:
  run_nsb_perf_capture.sh [options] -- [python_test_args]

Options:
  --base-dir PATH          Base dir containing nsb/ and ns-3-dev/ (or set NSB_NS3_BASE_DIR)
  --daemon-dir PATH        Path to NSB repo (overrides --base-dir default)
  --ns3-dir PATH           Path to ns-3 repo (overrides --base-dir default)
  --venv-dir PATH          Python virtualenv dir (default: <project>/.venv)
  --daemon-cmd "CMD"       Daemon command run inside --daemon-dir
  --ns3-cmd "CMD"          ns-3 command run inside --ns3-dir
  --python-cmd "CMD"       Python test base command run inside --daemon-dir
  --sample-interval SEC    CPU/memory sampling interval (default: 1)
  --startup-sleep SEC      Sleep after daemon and ns-3 startup (default: 3)
  --output-root PATH       Root directory for artifacts
  --tag NAME               Optional run tag suffix in output directory name
  -h, --help               Show help

Examples:
  ./scripts/run_nsb_perf_capture.sh -- --rate 50 --duration 10 --nodes 50
  ./scripts/run_nsb_perf_capture.sh --sample-interval 0.5 --tag rate100 -- --rate 100 --duration 20 --nodes 100
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --base-dir) NSB_NS3_BASE_DIR="$2"; shift 2 ;;
    --daemon-dir) DAEMON_DIR="$2"; shift 2 ;;
    --ns3-dir) NS3_DIR="$2"; shift 2 ;;
    --venv-dir) VENV_DIR="$2"; shift 2 ;;
    --daemon-cmd) DAEMON_CMD="$2"; shift 2 ;;
    --ns3-cmd) NS3_CMD="$2"; shift 2 ;;
    --python-cmd) PYTHON_CMD_BASE="$2"; shift 2 ;;
    --sample-interval) SAMPLE_INTERVAL="$2"; shift 2 ;;
    --startup-sleep) STARTUP_SLEEP="$2"; shift 2 ;;
    --output-root) OUTPUT_ROOT="$2"; shift 2 ;;
    --tag) RUN_TAG="$2"; shift 2 ;;
    --) shift; PY_ARGS=("$@"); break ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

# If python args include --nodes, mirror it to ns-3 as --numHosts.
NODES_ARG_VALUE=""
for ((i=0; i<${#PY_ARGS[@]}; i++)); do
  arg="${PY_ARGS[$i]}"
  if [[ "$arg" == "--nodes" ]]; then
    if (( i + 1 < ${#PY_ARGS[@]} )); then
      NODES_ARG_VALUE="${PY_ARGS[$((i+1))]}"
    fi
    break
  elif [[ "$arg" == --nodes=* ]]; then
    NODES_ARG_VALUE="${arg#--nodes=}"
    break
  fi
done
if [[ -n "$NODES_ARG_VALUE" ]]; then
  NS3_CMD="${NS3_CMD} -- --numHosts=${NODES_ARG_VALUE}"
fi

if [[ -z "${DAEMON_DIR:-}" && -n "${NSB_NS3_BASE_DIR:-}" ]]; then
  DAEMON_DIR="${NSB_NS3_BASE_DIR}/nsb"
fi
if [[ -z "${NS3_DIR:-}" && -n "${NSB_NS3_BASE_DIR:-}" ]]; then
  NS3_DIR="${NSB_NS3_BASE_DIR}/ns-3-dev"
fi

if [[ -z "${DAEMON_DIR:-}" || -z "${NS3_DIR:-}" ]]; then
  echo "Missing directories. Set NSB_NS3_BASE_DIR or pass --base-dir/--daemon-dir/--ns3-dir." >&2
  exit 1
fi

if [[ -z "${PYTHON_CMD_BASE:-}" ]]; then
  PYTHON_CMD_BASE="${VENV_DIR}/bin/python ${PROJECT_ROOT}/scripts/nsb_ns3_perf_test_client.py"
fi

REQUIREMENTS_FILE="${REQUIREMENTS_FILE:-${DAEMON_DIR}/python/requirements.txt}"
if [[ ! -f "$REQUIREMENTS_FILE" ]]; then
  echo "Missing requirements file: $REQUIREMENTS_FILE" >&2
  exit 1
fi

setup_python_venv() {
  echo "Setting up python venv at: $VENV_DIR"
  if [[ ! -d "$VENV_DIR" ]]; then
    python3 -m venv "$VENV_DIR"
  fi
  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    echo "Venv python not found at: $VENV_DIR/bin/python" >&2
    exit 1
  fi
  "$VENV_DIR/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 || true
  "$VENV_DIR/bin/python" -m pip install --upgrade pip
  "$VENV_DIR/bin/python" -m pip install -r "$REQUIREMENTS_FILE"
}

setup_python_venv

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
if [[ -n "$RUN_TAG" ]]; then
  RUN_DIR="$OUTPUT_ROOT/${TIMESTAMP}_${RUN_TAG}"
else
  RUN_DIR="$OUTPUT_ROOT/$TIMESTAMP"
fi
mkdir -p "$RUN_DIR"

DAEMON_LOG="$RUN_DIR/daemon.log"
NS3_LOG="$RUN_DIR/ns3.log"
PYTHON_LOG="$RUN_DIR/python_test.log"
SAMPLES_CSV="$RUN_DIR/daemon_resource_samples.csv"
RESOURCE_STATS="$RUN_DIR/daemon_resource_stats.txt"
RUN_CONFIG="$RUN_DIR/run_config.txt"
PARSED_METRICS="$RUN_DIR/parsed_test_metrics.txt"

DAEMON_PID=""
NS3_PID=""
MONITOR_PID=""

cleanup() {
  set +e

  if [[ -n "$MONITOR_PID" ]] && kill -0 "$MONITOR_PID" 2>/dev/null; then
    kill -TERM "$MONITOR_PID" 2>/dev/null
    wait "$MONITOR_PID" 2>/dev/null
  fi

  if [[ -n "$NS3_PID" ]] && kill -0 "$NS3_PID" 2>/dev/null; then
    kill -INT "$NS3_PID" 2>/dev/null
    sleep 1
    kill -TERM "$NS3_PID" 2>/dev/null
    sleep 1
    kill -KILL "$NS3_PID" 2>/dev/null
  fi

  if [[ -n "$DAEMON_PID" ]] && kill -0 "$DAEMON_PID" 2>/dev/null; then
    kill -INT "$DAEMON_PID" 2>/dev/null
    sleep 1
    kill -TERM "$DAEMON_PID" 2>/dev/null
    sleep 1
    kill -KILL "$DAEMON_PID" 2>/dev/null
  fi
}

trap cleanup EXIT

capture_git_state() {
  local dir="$1"
  local label="$2"
  {
    echo "[$label] dir: $dir"
    if command -v git >/dev/null 2>&1 && git -C "$dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      echo "[$label] git_commit: $(git -C "$dir" rev-parse HEAD)"
      echo "[$label] git_branch: $(git -C "$dir" rev-parse --abbrev-ref HEAD)"
      echo "[$label] git_dirty: $(git -C "$dir" status --porcelain | wc -l | tr -d ' ') files changed"
    else
      echo "[$label] git: unavailable"
    fi
  } >> "$RUN_CONFIG"
}

{
  echo "run_timestamp: $TIMESTAMP"
  echo "run_dir: $RUN_DIR"
  echo "nsb_ns3_base_dir: ${NSB_NS3_BASE_DIR:-<unset>}"
  echo "daemon_dir: $DAEMON_DIR"
  echo "ns3_dir: $NS3_DIR"
  echo "venv_dir: $VENV_DIR"
  echo "requirements_file: $REQUIREMENTS_FILE"
  echo "daemon_cmd: $DAEMON_CMD"
  echo "ns3_cmd: $NS3_CMD"
  echo "python_cmd_base: $PYTHON_CMD_BASE"
  echo "python_args: ${PY_ARGS[*]:-<none>}"
  echo "sample_interval_s: $SAMPLE_INTERVAL"
  echo "startup_sleep_s: $STARTUP_SLEEP"
  echo "nodes_arg_value: ${NODES_ARG_VALUE:-<unset>}"
  echo "host: $(hostname)"
  echo "uname: $(uname -a)"
} > "$RUN_CONFIG"

capture_git_state "$DAEMON_DIR" "daemon_repo"
capture_git_state "$NS3_DIR" "ns3_repo"

if [[ -f "$DAEMON_DIR/config.yaml" ]]; then
  cp "$DAEMON_DIR/config.yaml" "$RUN_DIR/config.yaml"
fi

printf "timestamp_utc,epoch_s,cpu_percent,rss_kb,rss_mb\n" > "$SAMPLES_CSV"

monitor_daemon_resources() {
  local pid="$1"
  while kill -0 "$pid" 2>/dev/null; do
    local ts epoch ps_out cpu rss rss_mb
    ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    epoch="$(date +%s)"
    ps_out="$(ps -p "$pid" -o %cpu= -o rss= 2>/dev/null | awk '{print $1" "$2}')"
    if [[ -n "$ps_out" ]]; then
      cpu="$(awk '{print $1}' <<< "$ps_out")"
      rss="$(awk '{print $2}' <<< "$ps_out")"
      rss_mb="$(awk -v kb="$rss" 'BEGIN{printf "%.3f", kb/1024.0}')"
      printf "%s,%s,%s,%s,%s\n" "$ts" "$epoch" "$cpu" "$rss" "$rss_mb" >> "$SAMPLES_CSV"
    fi
    sleep "$SAMPLE_INTERVAL"
  done
}

run_cmd_in_dir_bg() {
  local dir="$1"
  local cmd="$2"
  local log="$3"
  (
    cd "$dir"
    bash -lc "$cmd"
  ) > "$log" 2>&1 &
  echo $!
}

echo "[1/3] Starting NSB daemon..."
DAEMON_PID="$(run_cmd_in_dir_bg "$DAEMON_DIR" "$DAEMON_CMD" "$DAEMON_LOG")"
sleep "$STARTUP_SLEEP"
if ! kill -0 "$DAEMON_PID" 2>/dev/null; then
  echo "Daemon failed to start. See $DAEMON_LOG" >&2
  exit 1
fi

echo "[2/3] Starting ns-3..."
NS3_PID="$(run_cmd_in_dir_bg "$NS3_DIR" "$NS3_CMD" "$NS3_LOG")"
sleep "$STARTUP_SLEEP"
if ! kill -0 "$NS3_PID" 2>/dev/null; then
  echo "ns-3 failed to start. See $NS3_LOG" >&2
  exit 1
fi

echo "Starting daemon resource monitor..."
monitor_daemon_resources "$DAEMON_PID" &
MONITOR_PID=$!

echo "[3/3] Running python performance test..."
PY_CMD_FULL="$PYTHON_CMD_BASE"
if [[ ${#PY_ARGS[@]} -gt 0 ]]; then
  for arg in "${PY_ARGS[@]}"; do
    PY_CMD_FULL+=" $(printf '%q' "$arg")"
  done
fi

set +e
(
  cd "$DAEMON_DIR"
  NSB_PYTHON_DIR="$DAEMON_DIR/python" \
  PYTHONPATH="$DAEMON_DIR/python/proto:$DAEMON_DIR/python:${PYTHONPATH:-}" \
  bash -lc "$PY_CMD_FULL"
) | tee "$PYTHON_LOG"
PY_EXIT=${PIPESTATUS[0]}
set -e

if [[ -n "$MONITOR_PID" ]] && kill -0 "$MONITOR_PID" 2>/dev/null; then
  kill -TERM "$MONITOR_PID" 2>/dev/null
  wait "$MONITOR_PID" 2>/dev/null || true
fi

awk -F',' '
  NR==2 {cpu_min=$3; cpu_max=$3; cpu_sum=$3; mem_min=$5; mem_max=$5; mem_sum=$5; n=1; next}
  NR>2  {if($3<cpu_min)cpu_min=$3; if($3>cpu_max)cpu_max=$3; cpu_sum+=$3;
         if($5<mem_min)mem_min=$5; if($5>mem_max)mem_max=$5; mem_sum+=$5; n++}
  END {
    if (n>0) {
      printf "samples=%d\n", n;
      printf "cpu_percent_min=%.3f\n", cpu_min;
      printf "cpu_percent_avg=%.3f\n", cpu_sum/n;
      printf "cpu_percent_max=%.3f\n", cpu_max;
      printf "rss_mb_min=%.3f\n", mem_min;
      printf "rss_mb_avg=%.3f\n", mem_sum/n;
      printf "rss_mb_max=%.3f\n", mem_max;
    } else {
      print "samples=0";
      print "cpu_percent_min=NA";
      print "cpu_percent_avg=NA";
      print "cpu_percent_max=NA";
      print "rss_mb_min=NA";
      print "rss_mb_avg=NA";
      print "rss_mb_max=NA";
    }
  }
' "$SAMPLES_CSV" > "$RESOURCE_STATS"

{
  echo "==== RATE SUMMARY ===="
  grep -A3 -E "^==== RATE SUMMARY ====" "$PYTHON_LOG" || true
  echo
  echo "==== FINAL SUMMARY ===="
  grep -E "^==== FINAL SUMMARY ====$|^rate=" "$PYTHON_LOG" || true
} > "$PARSED_METRICS"

{
  echo "python_exit_code: $PY_EXIT"
  echo "daemon_pid: $DAEMON_PID"
  echo "ns3_pid: $NS3_PID"
} >> "$RUN_CONFIG"

echo "Run artifacts saved to: $RUN_DIR"
echo "- Config:         $RUN_CONFIG"
echo "- Daemon log:     $DAEMON_LOG"
echo "- ns-3 log:       $NS3_LOG"
echo "- Python log:     $PYTHON_LOG"
echo "- Samples CSV:    $SAMPLES_CSV"
echo "- Resource stats: $RESOURCE_STATS"
echo "- Parsed metrics: $PARSED_METRICS"

exit "$PY_EXIT"
