#!/usr/bin/env python3
"""
ADR 0071 Stage 1: Mock SMTP Server for TCP Dialog Testing.
Listens on 127.0.0.1, writes the assigned port to a file, handles 1 SMTP session, and exits.
"""

import socket
import sys

def main():
    port_file = sys.argv[1] if len(sys.argv) > 1 else "/tmp/sigil_raven_mock_port.txt"
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    port = server.getsockname()[1]
    with open(port_file, "w") as f:
        f.write(str(port))
    server.settimeout(15.0)

    try:
        conn, _ = server.accept()
        conn.settimeout(10.0)
        # 1. Greeting
        conn.sendall(b"220 mock.local ESMTP Sigil-Raven\r\n")

        data_mode = False
        while True:
            line = b""
            while not line.endswith(b"\n"):
                chunk = conn.recv(1)
                if not chunk:
                    break
                line += chunk
            if not line:
                break

            text = line.decode("utf-8", errors="replace").strip()
            if data_mode:
                if text == ".":
                    data_mode = False
                    conn.sendall(b"250 2.0.0 Message accepted for delivery\r\n")
                continue

            if text.startswith("EHLO") or text.startswith("HELO"):
                conn.sendall(b"250-mock.local\r\n250-AUTH PLAIN LOGIN\r\n250-8BITMIME\r\n250 OK\r\n")
            elif text.startswith("AUTH PLAIN"):
                conn.sendall(b"235 2.7.0 Authentication successful\r\n")
            elif text.startswith("MAIL FROM:"):
                conn.sendall(b"250 2.1.0 Sender ok\r\n")
            elif text.startswith("RCPT TO:"):
                conn.sendall(b"250 2.1.5 Recipient ok\r\n")
            elif text == "DATA":
                data_mode = True
                conn.sendall(b"354 Start mail input; end with <CRLF>.<CRLF>\r\n")
            elif text.startswith("QUIT"):
                conn.sendall(b"221 2.0.0 Service closing transmission channel\r\n")
                break
            else:
                conn.sendall(b"250 OK\r\n")
        conn.close()
    finally:
        server.close()

if __name__ == "__main__":
    main()
