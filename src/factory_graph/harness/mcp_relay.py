"""Dumb stdio <-> Unix socket relay for our MCP server. No logic, no secrets."""
from __future__ import annotations

import os
import select
import socket
import sys
import threading


def _copy_stdin(sock: socket.socket, done: threading.Event) -> None:
    try:
        while True:
            chunk = os.read(0, 65536)
            if not chunk:
                break
            sock.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        done.set()


def _write_all(data: bytes) -> None:
    while data:
        written = os.write(1, data)
        data = data[written:]


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(sys.argv[1])
    except OSError:
        return 1
    done = threading.Event()
    threading.Thread(target=_copy_stdin, args=(sock, done), daemon=True).start()
    try:
        while not done.is_set():
            try:
                ready, _, _ = select.select([sock], [], [], 0.1)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            chunk = sock.recv(65536)
            if not chunk:
                break
            _write_all(chunk)
    except OSError:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
