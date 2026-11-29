# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Headless host side of the starter motor's UART protocol."""

import argparse
import csv
import math
import os
import select
import signal
import sys
import termios
import time
import tty

from motor import advance

TICKS = 32
STOP = b"\xff"


def read_frame(port, size, timeout):
    data = bytearray()
    deadline = time.monotonic() + timeout
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([port], [], [], remaining)[0]:
            raise TimeoutError("timed out waiting for the controller")
        chunk = os.read(port, size - len(data))
        if not chunk:
            raise EOFError("controller disconnected")
        data.extend(chunk)
    return bytes(data)


def send(port, data):
    # At most three bytes per request, with only one request outstanding.
    # A full nonblocking PTY fails immediately and leaves a partial trace.
    while data:
        written = os.write(port, data)
        if written == 0:
            raise EOFError("controller disconnected")
        data = data[written:]


def exchange(port, trace, timeout):
    writer = csv.writer(trace)
    writer.writerow(("tick", "speed", "drive", "next_speed"))
    trace.flush()
    send(port, b"H")
    if read_frame(port, 1, timeout) != b"R":
        raise ValueError("expected READY")
    speed = 0
    for tick in range(TICKS):
        send(port, b"S" + bytes((tick, speed)))
        frame = read_frame(port, 3, timeout)
        if frame[:2] != b"D" + bytes((tick,)) or frame[2] > 100:
            raise ValueError(f"invalid drive frame at tick {tick}: {frame.hex()}")
        drive = frame[2]
        next_speed = advance(speed, drive)
        if type(next_speed) is not int or not 0 <= next_speed <= 100:
            raise ValueError(f"invalid plant speed at tick {tick}: {next_speed!r}")
        writer.writerow((tick, speed, drive, next_speed))
        trace.flush()
        speed = next_speed
    send(port, b"E")
    if read_frame(port, 1, timeout) != b"F":
        raise ValueError("expected DONE")
    send(port, b"A")


def run(path, trace_path, timeout):
    port = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        attributes = termios.tcgetattr(port)
        tty.setraw(port, termios.TCSANOW)
        try:
            with open(trace_path, "w", newline="") as trace:
                exchange(port, trace, timeout)
        except BaseException:
            try:
                send(port, STOP)
            except OSError:
                pass  # A disconnected controller cannot receive STOP.
            raise
        finally:
            termios.tcsetattr(port, termios.TCSANOW, attributes)
    finally:
        os.close(port)


def stop(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pty", required=True)
    parser.add_argument("--trace", required=True)
    parser.add_argument("--timeout", type=float, default=60, help="seconds per reply")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be positive and finite")
    signal.signal(signal.SIGTERM, stop)
    try:
        run(args.pty, args.trace, args.timeout)
    except (OSError, EOFError, ValueError) as exc:
        sys.exit(f"motor plant: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)
