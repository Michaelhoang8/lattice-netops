"""Tiny TCP service for lab hosts: accepts on the given ports and replies with the host name (used by firewall tests)."""

import socket
import sys
import threading


def serve(port: int) -> None:
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.listen(16)
    while True:
        c, _ = s.accept()
        try:
            c.sendall(f"{socket.gethostname()}:{port}\n".encode())
        finally:
            c.close()


if __name__ == "__main__":
    for p in sys.argv[1:]:
        threading.Thread(target=serve, args=(int(p),), daemon=True).start()
    threading.Event().wait()
