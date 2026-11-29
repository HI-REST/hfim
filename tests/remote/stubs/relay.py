# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A byte relay that stands in for a Site's route command in the remote tests.

    relay.py --listen-unix PATH | --listen-tcp PORT
             --to-unix PATH | --to-tcp PORT
             [--print URL] [--log FILE]

Listens, and copies every connection both ways to the target, the way an
ssh -L forward or a vendor tunnel does. With --print it writes the URL on
stdout once it listens (`ready: stdout`). SIGTERM stops it.
"""
import argparse
import os
import signal
import socket
import sys
import threading


def _pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def serve(listen_unix=None, listen_tcp=None, to_unix=None, to_tcp=None, print_url=None) -> None:
    if listen_unix:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(listen_unix)
    else:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", int(listen_tcp)))
    srv.listen(64)
    if print_url:
        sys.stdout.write(print_url + "\n")
        sys.stdout.flush()

    def stop(*_):
        try:
            if listen_unix:
                os.unlink(listen_unix)
        except OSError:
            pass
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    while True:
        conn, _ = srv.accept()
        if to_unix:
            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            target = to_unix
        else:
            up = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            target = ("127.0.0.1", int(to_tcp))
        try:
            up.connect(target)
        except OSError:
            conn.close()
            continue
        threading.Thread(target=_pipe, args=(conn, up), daemon=True).start()
        threading.Thread(target=_pipe, args=(up, conn), daemon=True).start()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--listen-unix")
    p.add_argument("--listen-tcp")
    p.add_argument("--to-unix")
    p.add_argument("--to-tcp")
    p.add_argument("--print")
    a = p.parse_args()
    serve(a.listen_unix, a.listen_tcp, a.to_unix, a.to_tcp, a.print)


if __name__ == "__main__":
    main()
