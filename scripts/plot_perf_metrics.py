#!/usr/bin/env python3
import argparse
import csv
import os
import sys
from collections import defaultdict


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Plot NSB+ns-3 perf sweep metrics")
    p.add_argument("--csv", required=True, help="Input summary CSV from run_perf_sweep.sh")
    p.add_argument("--out-dir", default="results/plots", help="Output directory for PNG plots")
    return p.parse_args()


def to_float(value: str):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_rows(csv_path: str):
    rows = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for r in reader:
            nodes = to_float(r.get("nodes"))
            rate = to_float(r.get("rate"))
            avg_rtt = to_float(r.get("avg_rtt_s"))
            avg_cpu = to_float(r.get("avg_cpu_percent"))
            peak_mem = to_float(r.get("peak_memory_mb"))
            if nodes is None or rate is None:
                continue
            rows.append(
                {
                    "nodes": int(nodes),
                    "rate": int(rate),
                    "avg_rtt_s": avg_rtt,
                    "avg_cpu_percent": avg_cpu,
                    "peak_memory_mb": peak_mem,
                }
            )
    return rows


def plot_metric(rows, metric_key, y_label, title, out_path):
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        print(
            "matplotlib is required for plotting. Install with: .venv/bin/python -m pip install matplotlib",
            file=sys.stderr,
        )
        sys.exit(1)

    series = defaultdict(list)
    for r in rows:
        if r[metric_key] is None:
            continue
        series[r["nodes"]].append((r["rate"], r[metric_key]))

    if not series:
        print(f"No valid data for {metric_key}; skipping {out_path}", file=sys.stderr)
        return

    plt.figure(figsize=(10, 6))
    for nodes, points in sorted(series.items()):
        points.sort(key=lambda x: x[0])
        x = [p[0] for p in points]
        y = [p[1] for p in points]
        plt.plot(x, y, marker="o", label=f"nodes={nodes}")

    plt.xlabel("Message Rate (msg/s)")
    plt.ylabel(y_label)
    plt.title(title)
    plt.grid(True, linestyle="--", alpha=0.4)
    plt.legend(title="Node count")
    plt.tight_layout()
    plt.savefig(out_path, dpi=160)
    plt.close()


def main() -> None:
    args = parse_args()
    rows = load_rows(args.csv)
    if not rows:
        print("No rows found in CSV.", file=sys.stderr)
        sys.exit(1)

    os.makedirs(args.out_dir, exist_ok=True)

    plot_metric(
        rows,
        metric_key="avg_rtt_s",
        y_label="Average RTT (s)",
        title="Average RTT vs Message Rate",
        out_path=os.path.join(args.out_dir, "avg_rtt_vs_rate.png"),
    )
    plot_metric(
        rows,
        metric_key="avg_cpu_percent",
        y_label="Average CPU (%)",
        title="Average NSB Daemon CPU vs Message Rate",
        out_path=os.path.join(args.out_dir, "avg_cpu_vs_rate.png"),
    )
    plot_metric(
        rows,
        metric_key="peak_memory_mb",
        y_label="Peak Memory (MB)",
        title="Peak NSB Daemon Memory vs Message Rate",
        out_path=os.path.join(args.out_dir, "peak_memory_vs_rate.png"),
    )

    print(f"Plots written to: {args.out_dir}")


if __name__ == "__main__":
    main()
