import argparse
import hashlib
import json
import logging
import os
import random
import string
import sys
import time
from dataclasses import dataclass, field
from statistics import mean
from typing import Dict, List, Optional, Set

# Import NSB python client from explicit env/path locations.
nsb_python_dir = os.environ.get("NSB_PYTHON_DIR")
if not nsb_python_dir:
    candidate_paths = [
        os.path.abspath(os.path.join(os.path.dirname(__file__), '../../nsb/python')),
    ]
    for candidate in candidate_paths:
        if os.path.exists(os.path.join(candidate, 'nsb_client.py')):
            nsb_python_dir = candidate
            break
if nsb_python_dir:
    sys.path.append(nsb_python_dir)
from nsb_client import NSBAppClient

# Large payload mode intentionally disabled for performance test consistency.
LARGE_PAYLOAD = False
PRINT_PAYLOAD = False
DEFAULT_RATES = [10, 50, 100, 300]


def random_string(length: int = 24) -> str:
    return ''.join(random.choices(string.ascii_letters + string.digits, k=length))


def payload_hash(payload: str) -> str:
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def progress_line(sent: int, received: int, elapsed_s: float) -> str:
    width = 28
    ratio = (received / sent) if sent else 0.0
    ratio = max(0.0, min(1.0, ratio))
    filled = int(width * ratio)
    bar = "#" * filled + "-" * (width - filled)
    return f"[{bar}] recv={received}/{sent} ({ratio * 100.0:6.2f}%) elapsed={elapsed_s:6.2f}s"


@dataclass
class RateMetrics:
    rate: int
    duration_s: float
    sent: int = 0
    one_way_received: int = 0
    rtt_received: int = 0
    hash_failures: int = 0
    parse_failures: int = 0
    unexpected_messages: int = 0
    rtt_s: List[float] = field(default_factory=list)
    interrupted: bool = False

    def as_summary(self) -> Dict[str, float]:
        dropped = max(0, self.sent - self.rtt_received)
        drop_rate = (dropped / self.sent * 100.0) if self.sent else 0.0
        avg_rtt = mean(self.rtt_s) if self.rtt_s else 0.0
        return {
            'rate_msg_s': self.rate,
            'duration_s': self.duration_s,
            'sent': self.sent,
            'one_way_received': self.one_way_received,
            'rtt_received': self.rtt_received,
            'drop_count': dropped,
            'drop_rate_percent': drop_rate,
            'hash_failure_count': self.hash_failures,
            'parse_failures': self.parse_failures,
            'unexpected_messages': self.unexpected_messages,
            'rtt_avg_s': avg_rtt,
            'rtt_p50_s': percentile(self.rtt_s, 50),
            'rtt_p95_s': percentile(self.rtt_s, 95),
            'rtt_p99_s': percentile(self.rtt_s, 99),
            'rtt_min_s': min(self.rtt_s) if self.rtt_s else 0.0,
            'rtt_max_s': max(self.rtt_s) if self.rtt_s else 0.0,
        }


def percentile(values: List[float], p: int) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = (len(ordered) - 1) * (p / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def make_data_message(msg_id: str, src: str, dest: str, payload: str) -> bytes:
    envelope = {
        'type': 'data',
        'msg_id': msg_id,
        'src': src,
        'dest': dest,
        'ts_ms': now_ms(),
        'payload': payload,
        'payload_hash': payload_hash(payload),
    }
    return json.dumps(envelope, separators=(',', ':')).encode('utf-8')


def decode_envelope(raw_payload) -> Optional[dict]:
    try:
        if isinstance(raw_payload, bytes):
            text = raw_payload.decode('utf-8')
        else:
            text = str(raw_payload)
        return json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def poll_receivers(
    apps,
    sent_tracker: Dict[str, Dict[str, object]],
    received_ids: Set[str],
    metrics: RateMetrics,
) -> None:
    for _client_name, host_id, client in apps:
        while True:
            received = client.receive(timeout=0)
            if not received:
                break

            envelope = decode_envelope(received.payload)
            if envelope is None:
                metrics.parse_failures += 1
                continue

            msg_type = envelope.get('type')
            msg_id = envelope.get('msg_id')
            if not msg_id:
                metrics.parse_failures += 1
                continue

            if msg_type != 'data':
                metrics.unexpected_messages += 1
                continue

            if msg_id not in sent_tracker:
                metrics.unexpected_messages += 1
                continue

            if msg_id in received_ids:
                continue

            # Ensure the message arrived at its intended destination.
            if envelope.get('dest') != host_id:
                metrics.unexpected_messages += 1
                continue

            payload = envelope.get('payload', '')
            expected_hash = envelope.get('payload_hash', '')
            actual_hash = payload_hash(payload)
            if actual_hash != expected_hash:
                metrics.hash_failures += 1
                continue

            sent_info = sent_tracker[msg_id]
            if expected_hash != sent_info['payload_hash']:
                metrics.hash_failures += 1
                continue

            receive_ts = time.perf_counter()
            send_ts = sent_info['send_ts']
            rtt_s = receive_ts - send_ts
            received_ids.add(msg_id)
            sent_info['acked'] = True
            metrics.one_way_received += 1
            metrics.rtt_received += 1
            metrics.rtt_s.append(rtt_s)


def run_rate_scenario(
    apps,
    rate: int,
    duration_s: float,
    warmup_s: float,
) -> RateMetrics:
    metrics = RateMetrics(rate=rate, duration_s=duration_s)
    interval_s = 1.0 / rate

    sent_tracker: Dict[str, Dict[str, object]] = {}
    received_ids: Set[str] = set()

    try:
        if warmup_s > 0:
            warmup_end = time.perf_counter() + warmup_s
            while time.perf_counter() < warmup_end:
                poll_receivers(apps, sent_tracker, received_ids, metrics)
                time.sleep(0.001)

        start = time.perf_counter()
        end = start + duration_s
        last_progress = 0.0
        next_send = start
        sequence = 0
        num_apps = len(apps)

        while time.perf_counter() < end:
            now = time.perf_counter()

            while now >= next_send:
                src_index = random.randint(0, num_apps - 1)
                dst_index = random.randint(0, num_apps - 1)
                while dst_index == src_index:
                    dst_index = random.randint(0, num_apps - 1)

                sender_name, sender_host, sender_client = apps[src_index]
                receiver_name, receiver_host, _receiver_client = apps[dst_index]

                payload = f"Hi from {sender_name} to {receiver_name}: {random_string(12)}"
                if LARGE_PAYLOAD:
                    raise RuntimeError('LARGE_PAYLOAD is disabled for this test suite.')

                msg_id = f"{rate}-{sequence}-{sender_host}-{receiver_host}-{now_ms()}"
                encoded = make_data_message(
                    msg_id=msg_id,
                    src=sender_host,
                    dest=receiver_host,
                    payload=payload,
                )
                expected_hash = payload_hash(payload)
                sender_client.send(receiver_host, encoded)
                sent_tracker[msg_id] = {
                    'send_ts': time.perf_counter(),
                    'payload_hash': expected_hash,
                    'acked': False,
                }
                metrics.sent += 1
                sequence += 1
                next_send += interval_s

                if now < next_send:
                    break

            poll_receivers(apps, sent_tracker, received_ids, metrics)
            if now - last_progress >= 0.2:
                print(f"\r{progress_line(metrics.sent, metrics.rtt_received, now - start)}", end="", flush=True)
                last_progress = now
            time.sleep(0.0005)

        while metrics.rtt_received < metrics.sent:
            poll_receivers(apps, sent_tracker, received_ids, metrics)
            now = time.perf_counter()
            if now - last_progress >= 0.2:
                print(f"\r{progress_line(metrics.sent, metrics.rtt_received, now - start)}", end="", flush=True)
                last_progress = now
            time.sleep(0.001)
        print(f"\r{progress_line(metrics.sent, metrics.rtt_received, time.perf_counter() - start)}")
    except KeyboardInterrupt:
        metrics.interrupted = True
        if 'start' in locals():
            print(f"\r{progress_line(metrics.sent, metrics.rtt_received, time.perf_counter() - start)}")
        else:
            print()

    return metrics


def print_rate_summary(metrics: RateMetrics) -> None:
    s = metrics.as_summary()
    print('\n==== RATE SUMMARY ====')
    print(f"rate: {s['rate_msg_s']} msg/s | duration: {s['duration_s']} s")
    print(
        f"sent={s['sent']} one_way_received={s['one_way_received']} "
        f"rtt_received={s['rtt_received']}"
    )
    print(
        f"drop_count={s['drop_count']} "
        f"drop_rate={s['drop_rate_percent']:.2f}% "
        f"hash_failure_count={s['hash_failure_count']} parse_failures={s['parse_failures']} "
        f"unexpected_messages={s['unexpected_messages']}"
    )
    print(
        f"rtt_s avg={s['rtt_avg_s']:.3f} p50={s['rtt_p50_s']:.3f} "
        f"p95={s['rtt_p95_s']:.3f} p99={s['rtt_p99_s']:.3f} "
        f"min={s['rtt_min_s']:.3f} max={s['rtt_max_s']:.3f}"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='NSB multi-host performance test suite')
    parser.add_argument('--nodes', type=int, default=10, help='Number of NSB hosts/clients')
    parser.add_argument('--rate', type=int, default=10, help='Message rate (msg/s) for this experiment')
    parser.add_argument('--duration', type=float, default=10.0, help='Duration per rate in seconds')
    parser.add_argument('--warmup', type=float, default=1.0, help='Warm-up time per rate in seconds')
    parser.add_argument('--server-host', default='127.0.0.1', help='NSB daemon host')
    parser.add_argument('--server-port', type=int, default=65432, help='NSB daemon port')
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    logging.getLogger().setLevel(logging.WARNING)

    if LARGE_PAYLOAD:
        raise RuntimeError('LARGE_PAYLOAD must remain False for this suite.')

    apps = []
    for i in range(args.nodes):
        host_id = f'host{i}'
        client_id = f'app{i + 1}'
        client = NSBAppClient(host_id, args.server_host, args.server_port)
        apps.append((client_id, host_id, client))
    print(f"Initialized {args.nodes} clients")

    print(f"\n[RUN] rate={args.rate} msg/s, duration={args.duration}s, warmup={args.warmup}s")
    metrics = run_rate_scenario(
        apps=apps,
        rate=args.rate,
        duration_s=args.duration,
        warmup_s=args.warmup,
    )
    if metrics.interrupted:
        print("\n[INTERRUPTED] Ctrl-C received. Printing partial summary...")
    print_rate_summary(metrics)
    s = metrics.as_summary()
    print('\n==== FINAL SUMMARY ====')
    print(
        f"rate={s['rate_msg_s']} msg/s | sent={s['sent']} rtt_received={s['rtt_received']} "
        f"drop_rate={s['drop_rate_percent']:.2f}% | avg_rtt={s['rtt_avg_s']:.3f}s "
        f"p95={s['rtt_p95_s']:.3f}s"
    )


if __name__ == '__main__':
    main()
