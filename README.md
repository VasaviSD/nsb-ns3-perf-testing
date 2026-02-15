# NSB-NS3 Perf Testing

This directory is a standalone project workspace for NSB + ns-3 integration performance testing.

## Prerequisites

1. Install NSB  
   https://github.com/nsb-ucsc/nsb?tab=readme-ov-file#installation
2. Install ns-3  
   https://www.nsnam.org/docs/installation/html/
3. Set base path env variable:
   - `export NSB_NS3_BASE_DIR=/home/<USER>`

## Directory Layout

```text
nsb-ns3-perf-testing/
├── README.md
├── config/
│   └── run.env.example
├── results/
│   └── .gitkeep
└── scripts/
    ├── run_perf_sweep.sh
    ├── plot_perf_metrics.py
    ├── run_nsb_perf_capture.sh
    └── nsb_ns3_perf_test_client.py
```

## What Each Script Does

- `scripts/run_nsb_perf_capture.sh`
  - starts NSB daemon: `./build/nsb_daemon config.yaml`
  - starts ns-3: `./ns3 run scratch/nsb-testing-tcp.cc`
  - creates/uses local virtualenv at `.venv/`
  - installs dependencies from `nsb/python/requirements.txt`
  - runs Python perf client
  - captures daemon CPU/memory samples during test
  - writes run artifacts into `results/<timestamp>[_tag]/`

- `scripts/nsb_ns3_perf_test_client.py`
  - sends test traffic at configured rate
  - validates payload hashes
  - computes latency/RTT summary and drop metrics

- `scripts/run_perf_sweep.sh`
  - runs a full matrix sweep across node counts and message rates
  - default nodes: `5,15,25,50,100,200`
  - default rates: `10,30,50,100,300,500,1000`
  - writes aggregate CSV with:
    - `avg_rtt_s`
    - `avg_cpu_percent`
    - `peak_memory_mb`

- `scripts/plot_perf_metrics.py`
  - reads the aggregate CSV and generates 3 plots:
    - average RTT vs rate
    - average CPU vs rate
    - peak memory vs rate

## Quick Start

From this directory:

```bash
cd nsb-ns3-perf-testing
export NSB_NS3_BASE_DIR=/home/<USER>
./scripts/run_nsb_perf_capture.sh -- --rate 50 --duration 10 --nodes 10
```

## Optional Environment-Based Setup

```bash
cd nsb-ns3-perf-testing
source config/run.env.example
./scripts/run_nsb_perf_capture.sh -- --rate 100 --duration 10 --nodes 10
```

## Common Options

```bash
./scripts/run_nsb_perf_capture.sh \
  --base-dir /home/<USER> \
  --venv-dir ./.venv \
  --sample-interval 0.5 \
  --startup-sleep 3 \
  --output-root ./results \
  --tag rate100 \
  -- --rate 100 --duration 10 --nodes 10
```

- Arguments before `--`: runner options.
- Arguments after `--`: passed to `scripts/nsb_ns3_perf_test_client.py`.
- You can also override repo paths explicitly with `--daemon-dir` and `--ns3-dir`.

## Sweep: Nodes x Rates

Run the requested full matrix:

```bash
cd nsb-ns3-perf-testing
export NSB_NS3_BASE_DIR=/home/<USER>
./scripts/run_perf_sweep.sh --duration 10 --warmup 1
```

This runs:
- nodes: `5,15,25,50,100,200`
- rates: `10,30,50,100,300,500,1000`

and writes:
- `results/perf_summary.csv`

CSV columns include:
- `nodes`
- `rate`
- `avg_rtt_s`
- `avg_cpu_percent`
- `peak_memory_mb`
- `run_dir`
- `exit_code`

## Plot 3 Graphs

```bash
cd nsb-ns3-perf-testing
./.venv/bin/python ./scripts/plot_perf_metrics.py --csv ./results/perf_summary.csv --out-dir ./results/plots
```

Generated:
- `results/plots/avg_rtt_vs_rate.png`
- `results/plots/avg_cpu_vs_rate.png`
- `results/plots/peak_memory_vs_rate.png`

## Captured Artifacts Per Run

Output path:

- `results/<timestamp>[_tag]/`

Generated files:

- `run_config.txt`  
  run metadata, commands, host info, git state (when available)
- `config.yaml`  
  copied from NSB repo (if found)
- `daemon.log`  
  NSB daemon output
- `ns3.log`  
  ns-3 output
- `python_test.log`  
  perf client output
- `daemon_resource_samples.csv`  
  timestamped CPU/RSS samples for daemon process
- `daemon_resource_stats.txt`  
  daemon CPU/RSS min, avg, max
- `parsed_test_metrics.txt`  
  extracted rate/final summary from perf client output

## Notes

- The runner exits with the Python perf client exit code.
- On completion (or failure), it attempts to stop ns-3 and daemon processes started by the runner.
- The runner automatically sets:
  - `NSB_PYTHON_DIR=<DAEMON_DIR>/python`
  - `PYTHONPATH=<DAEMON_DIR>/python/proto:<DAEMON_DIR>/python:$PYTHONPATH`
  so `nsb_client` and `proto.nsb_pb2` imports resolve correctly.
- The runner also bootstraps Python runtime:
  - venv path via `VENV_DIR` (default: `nsb-ns3-perf-testing/.venv`)
  - requirements via `REQUIREMENTS_FILE` (default: `<DAEMON_DIR>/python/requirements.txt`)
