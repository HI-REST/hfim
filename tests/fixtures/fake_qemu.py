# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A stand-in for qemu-system-* that QEMUController can launch for real.

It reads the -qmp and -name arguments the controller passes, answers QMP
(greeting, qmp_capabilities, query-name, stop, cont, query-chardev) and
writes guest console text to stdout. Its behaviour comes from environment
variables, so a test sets them before calling start():

FAKE_QEMU_QMP_DELAY   seconds before the QMP socket opens (default 0)
FAKE_QEMU_DIE_AFTER   exit with FAKE_QEMU_DIE_CODE after this many seconds,
                      without ever opening QMP
FAKE_QEMU_ON_CONT     text written to stdout when QMP 'cont' arrives
FAKE_QEMU_IGNORE_TERM 1: ignore SIGTERM (only SIGKILL ends it)
"""

import json
import os
import signal
import socket
import sys
import threading
import time


def _arg(argv, flag):
    for i, a in enumerate(argv[:-1]):
        if a == flag:
            return argv[i + 1]
    return None


def _serve(conn, name):
    def send(obj):
        conn.sendall((json.dumps(obj) + "\r\n").encode())

    send({"QMP": {"version": {}, "capabilities": []}})
    buf = b""
    while True:
        data = conn.recv(4096)
        if not data:
            return
        buf += data
        while b"\n" in buf:
            line, _, buf = buf.partition(b"\n")
            if not line.strip():
                continue
            cmd = json.loads(line)["execute"]
            if cmd == "query-name":
                send({"return": {"name": name}})
            elif cmd == "query-chardev":
                send({"return": []})
            elif cmd == "cont":
                # The console text first, then the answer: answering first
                # let the test's stop() end this process between the two
                # under load, and the text was never written, so the test
                # failed on output that did not exist rather than on output
                # lost (about 1 run in 3 alone at load 60).
                text = os.environ.get("FAKE_QEMU_ON_CONT", "")
                if text:
                    os.write(1, text.encode())
                send({"return": {}})
            elif cmd == "quit":
                send({"return": {}})
                os._exit(0)
            else:
                send({"return": {}})


def main(argv):
    if os.environ.get("FAKE_QEMU_IGNORE_TERM") == "1":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    die_after = os.environ.get("FAKE_QEMU_DIE_AFTER")
    if die_after is not None:
        time.sleep(float(die_after))
        sys.stderr.write("fake-qemu: giving up\n")
        sys.stderr.flush()
        os._exit(int(os.environ.get("FAKE_QEMU_DIE_CODE", "1")))
    time.sleep(float(os.environ.get("FAKE_QEMU_QMP_DELAY", "0")))
    qmp = _arg(argv, "-qmp")            # tcp:127.0.0.1:PORT,server,wait=off
    name = _arg(argv, "-name")
    host_port = qmp.split(",")[0].split(":", 1)[1]
    host, port = host_port.rsplit(":", 1)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, int(port)))
    srv.listen(4)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=_serve, args=(conn, name), daemon=True).start()


if __name__ == "__main__":
    main(sys.argv[1:])
