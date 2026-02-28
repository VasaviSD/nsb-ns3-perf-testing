#!/usr/bin/env python3
"""
nsb_ns3_perf_test_client.py

NSB NS-3 Performance Test Client.

Architecture:

  ┌──────────────────────────────────┐     ┌─────────────────────────┐
  │  Main Thread (Receive Loop)      │     │  Sender Thread          │
  │                                  │     │                         │
  │  for host in hosts:              │     │  send(dest, payload)    │
  │    poll receive(timeout=0)  ◄────│─ Q ─│  put(msg_id, ts, hash) │
  │    validate + track              │     │  ...                    │
  │                                  │     │  put('done', count)     │
  │  quit: all received | 5s idle    │     │  return                 │
  └──────────────────────────────────┘     └─────────────────────────┘

  Both threads share the SAME NSBAppClient instances.
  send() uses Channel::SEND, receive() uses Channel::RECV — different
  sockets, so concurrent access is safe.

  1. Main thread creates all app clients.
  2. A sender thread is started — it sends messages using the existing
     clients and reports each send via a thread-safe queue.
  3. The main thread runs the receive event loop (system-wide polling).
  4. The sender thread finishes when its duration expires.
  5. The main thread keeps receiving until all messages arrive or
     no messages for --idle-timeout seconds (default 5).
"""

import argparse
import hashlib
import json
import logging
import os
import queue
import random
import string
import sys
import threading
import time
from dataclasses import dataclass, field
from statistics import mean
from typing import Dict, List, Set

# ---------------------------------------------------------------------------
#  NSB import
# ---------------------------------------------------------------------------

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

from nsb_client import NSBAppClient  # noqa: E402

# ---------------------------------------------------------------------------
#  Helpers
# ---------------------------------------------------------------------------


def random_string(length: int = 24) -> str:
    return ''.join(random.choices(string.ascii_letters + string.digits, k=length))


def payload_hash(payload: str) -> str:
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def now_ms() -> int:
    return time.time_ns() // 1_000_000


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


def decode_envelope(raw_payload) -> dict | None:
    try:
        text = raw_payload.decode('utf-8') if isinstance(raw_payload, bytes) else str(raw_payload)
        return json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def percentile(values: List[float], p: int) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = (len(ordered) - 1) * (p / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def progress_line(sent: int, received: int, elapsed_s: float) -> str:
    width = 30
    ratio = (received / sent) if sent else 0.0
    ratio = max(0.0, min(1.0, ratio))
    filled = int(width * ratio)
    bar = "#" * filled + "-" * (width - filled)
    return (f"[{bar}] recv={received}/{sent} "
            f"({ratio * 100.0:6.2f}%) elapsed={elapsed_s:6.1f}s")


# ---------------------------------------------------------------------------
#  Metrics
# ---------------------------------------------------------------------------

@dataclass
class Metrics:
    rate: int
    duration_s: float
    sent: int = 0
    received: int = 0
    hash_failures: int = 0
    parse_failures: int = 0
    unexpected_msgs: int = 0
    rtt_s: List[float] = field(default_factory=list)

    def as_summary(self) -> dict:
        dropped = max(0, self.sent - self.received)
        drop_rate = (dropped / self.sent * 100.0) if self.sent else 0.0
        avg_rtt = mean(self.rtt_s) if self.rtt_s else 0.0
        return {
            'rate_msg_s': self.rate,
            'duration_s': self.duration_s,
            'sent': self.sent,
            'received': self.received,
            'drop_count': dropped,
            'drop_rate_percent': drop_rate,
            'hash_failures': self.hash_failures,
            'parse_failures': self.parse_failures,
            'unexpected_msgs': self.unexpected_msgs,
            'rtt_avg_s': avg_rtt,
            'rtt_p50_s': percentile(self.rtt_s, 50),
            'rtt_p95_s': percentile(self.rtt_s, 95),
            'rtt_p99_s': percentile(self.rtt_s, 99),
            'rtt_min_s': min(self.rtt_s) if self.rtt_s else 0.0,
            'rtt_max_s': max(self.rtt_s) if self.rtt_s else 0.0,
        }


# ---------------------------------------------------------------------------
#  Sender Thread
# ---------------------------------------------------------------------------

def sender_worker(
    apps: list,
    send_queue: queue.Queue,
    rate: int,
    duration_s: float,
) -> None:
    """
    Sender thread: uses the shared NSBAppClient instances to send messages
    at the configured rate and reports each send via *send_queue*.

    Protocol over send_queue:
        ('msg', msg_id, send_ts, payload_hash)   -- per message
        ('done', total_sent)                      -- when finished
    """
    num_apps = len(apps)
    interval_s = 1.0 / rate
    start = time.perf_counter()
    end = start + duration_s
    next_send = start
    sequence = 0
    sent = 0
    last_src_idx = -1

    while time.perf_counter() < end:
        now = time.perf_counter()

        while now >= next_send and time.perf_counter() < end:
            src_idx = random.randint(0, num_apps - 1)
            # Avoid consecutive sends on the same SEND socket.  The daemon
            # reads all available bytes from a socket in one recv() pass and
            # parses the whole buffer as a single protobuf message.  Two
            # messages on the same socket in one pass = silent data loss.
            if num_apps > 1:
                while src_idx == last_src_idx:
                    src_idx = random.randint(0, num_apps - 1)

            dst_idx = random.randint(0, num_apps - 1)
            while dst_idx == src_idx and num_apps > 1:
                dst_idx = random.randint(0, num_apps - 1)

            sender_host, sender_client = apps[src_idx]
            receiver_host, _ = apps[dst_idx]
            last_src_idx = src_idx

            payload_text = f"perf-{sequence}-{sender_host}-{random_string(12)}"
            msg_id = f"{rate}-{sequence}-{sender_host}-{receiver_host}-{now_ms()}"
            encoded = make_data_message(msg_id, sender_host, receiver_host, payload_text)
            p_hash = payload_hash(payload_text)

            send_ts = time.perf_counter()
            sender_client.send(receiver_host, encoded)
            # Brief yield so the daemon's recv() picks up each message
            # individually.  Without this, back-to-back TCP writes coalesce
            # and the daemon (which lacks length-prefix framing) parses the
            # combined buffer as one protobuf message, silently losing all
            # but the last.
            time.sleep(0.0001)

            send_queue.put(('msg', msg_id, send_ts, p_hash))
            sent += 1
            sequence += 1
            next_send += interval_s

            if now < next_send:
                break

        remaining = next_send - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)

    send_queue.put(('done', sent))
    elapsed = time.perf_counter() - start
    print(f"\n[SENDER] Done: {sent} messages in {elapsed:.2f}s "
          f"({sent / elapsed:.1f} msg/s actual)")


# ---------------------------------------------------------------------------
#  Main — Receive Event Loop
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description='NSB NS-3 Performance Test Client')
    parser.add_argument('--nodes', type=int, default=10,
                        help='Number of NSB host clients')
    parser.add_argument('--rate', type=int, default=10,
                        help='Send rate in messages/second')
    parser.add_argument('--duration', type=float, default=10.0,
                        help='How long the sender runs (seconds)')
    parser.add_argument('--idle-timeout', type=float, default=50.0,
                        help='Stop after N seconds with no received messages')
    parser.add_argument('--server-host', default='127.0.0.1',
                        help='NSB daemon address')
    parser.add_argument('--server-port', type=int, default=65432,
                        help='NSB daemon port')
    args = parser.parse_args()

    logging.getLogger().setLevel(logging.WARNING)

    # ---- 1. Create app clients (shared by sender thread + receive loop) ----
    print(f"Initializing {args.nodes} app clients...")
    apps = []
    for i in range(args.nodes):
        host_id = f'host{i}'
        client = NSBAppClient(host_id, args.server_host, args.server_port)
        apps.append((host_id, client))
    print(f"App clients ready ({args.nodes} hosts).")

    # ---- 2. Prepare shared state ----
    send_queue: queue.Queue = queue.Queue()
    metrics = Metrics(rate=args.rate, duration_s=args.duration)
    sent_tracker: Dict[str, dict] = {}
    received_ids: Set[str] = set()

    # ---- 3. Start sender thread ----
    print(f"\n[RUN] rate={args.rate} msg/s | duration={args.duration}s | "
          f"idle_timeout={args.idle_timeout}s | nodes={args.nodes}")

    sender_thread = threading.Thread(
        target=sender_worker,
        args=(apps, send_queue, args.rate, args.duration),
        daemon=True,
    )
    sender_thread.start()

    # ---- 4. Receive event loop (main thread) ----
    sender_done = False
    last_activity = time.perf_counter()
    loop_start = time.perf_counter()
    last_progress = 0.0
    last_recv_poll = 0.0
    # Throttle receive polling so the daemon isn't overwhelmed.
    # Each receive(timeout=0) sends a RECEIVE request to the daemon;
    # with 200 clients × 1000 loop/s that would be 200k req/s.  At
    # 200 ms intervals the load drops to ~1000 req/s.
    RECV_POLL_INTERVAL = 0.2  # seconds between full receive sweeps

    try:
        while True:
            # -- 4a. Drain the send_queue for tracking info from sender --
            while True:
                try:
                    item = send_queue.get_nowait()
                except queue.Empty:
                    break
                if item[0] == 'msg':
                    _, msg_id, send_ts, p_hash = item
                    sent_tracker[msg_id] = {
                        'send_ts': send_ts,
                        'payload_hash': p_hash,
                    }
                    metrics.sent += 1
                elif item[0] == 'done':
                    sender_done = True

            # -- 4b. Poll all host clients for received messages --
            # Throttled to avoid flooding the daemon with RECEIVE requests.
            now = time.perf_counter()
            got_msg = False
            if now - last_recv_poll >= RECV_POLL_INTERVAL:
                last_recv_poll = now
                for host_id, client in apps:
                    while True:
                        received = client.receive(timeout=2)
                        if not received:
                            break

                        envelope = decode_envelope(received.payload)
                        if envelope is None:
                            metrics.parse_failures += 1
                            continue

                        msg_id = envelope.get('msg_id')
                        if not msg_id or envelope.get('type') != 'data':
                            metrics.unexpected_msgs += 1
                            continue

                        if msg_id not in sent_tracker:
                            metrics.unexpected_msgs += 1
                            continue

                        if msg_id in received_ids:
                            continue

                        if envelope.get('dest') != host_id:
                            metrics.unexpected_msgs += 1
                            continue

                        # Validate payload integrity.
                        payload_text = envelope.get('payload', '')
                        expected_hash = envelope.get('payload_hash', '')
                        if payload_hash(payload_text) != expected_hash:
                            metrics.hash_failures += 1
                            continue
                        if expected_hash != sent_tracker[msg_id]['payload_hash']:
                            metrics.hash_failures += 1
                            continue

                        # Record successful delivery.
                        rtt = time.perf_counter() - sent_tracker[msg_id]['send_ts']
                        received_ids.add(msg_id)
                        metrics.received += 1
                        metrics.rtt_s.append(rtt)
                        got_msg = True

            if got_msg:
                last_activity = time.perf_counter()

            # -- 4c. Progress display --
            now = time.perf_counter()
            if now - last_progress >= 0.2:
                elapsed = now - loop_start
                print(f"\r{progress_line(metrics.sent, metrics.received, elapsed)}",
                      end="", flush=True)
                last_progress = now

            # -- 4d. Termination conditions --
            # All messages received.
            if sender_done and metrics.sent > 0 and metrics.received >= metrics.sent:
                break

            # Idle timeout: no messages received for N continuous seconds.
            idle_s = now - last_activity
            if metrics.received > 0 and idle_s >= args.idle_timeout:
                print(f"\n[TIMEOUT] No messages for {idle_s:.1f}s "
                      f"(received {metrics.received}/{metrics.sent}). Stopping.")
                break

            time.sleep(0.001)

    except KeyboardInterrupt:
        print("\n[INTERRUPTED]")

    # ---- 5. Cleanup ----
    sender_thread.join(timeout=5)

    # Final progress line.
    elapsed = time.perf_counter() - loop_start
    print(f"\r{progress_line(metrics.sent, metrics.received, elapsed)}")

    # ---- 6. Summary ----
    s = metrics.as_summary()
    print('\n==== SUMMARY ====')
    print(f"  rate:     {s['rate_msg_s']} msg/s")
    print(f"  duration: {s['duration_s']}s")
    print(f"  sent:     {s['sent']}")
    print(f"  received: {s['received']}")
    print(f"  dropped:  {s['drop_count']} ({s['drop_rate_percent']:.2f}%)")
    print(f"  hash_err: {s['hash_failures']}  parse_err: {s['parse_failures']}  "
          f"unexpected: {s['unexpected_msgs']}")
    if s['rtt_avg_s'] > 0:
        print(f"  rtt:      avg={s['rtt_avg_s']:.4f}s  "
              f"p50={s['rtt_p50_s']:.4f}s  p95={s['rtt_p95_s']:.4f}s  "
              f"p99={s['rtt_p99_s']:.4f}s")
        print(f"            min={s['rtt_min_s']:.4f}s  max={s['rtt_max_s']:.4f}s")
    print('=================')


if __name__ == '__main__':
    main()
