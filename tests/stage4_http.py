"""Exercise the native Raven server through the pinned sigix reverse proxy."""
import contextlib
import http.client
import json
import os
import pathlib
import re
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

def args(*values):
    return "[" + ",".join(map(str, values)) + "]"


def private_file(directory, name, data=b""):
    path = directory / name
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(data)
    return path


def token(rune, directory, key, user, name, audience="raven-mail", mode="current"):
    path = private_file(directory, name)
    completed = subprocess.run(
        [rune, args(key, user, path, audience, mode)], capture_output=True, check=True, timeout=10
    )
    assert completed.stdout.strip() == b"0", "Rune fixture failed"
    value = path.read_bytes()
    path.unlink()
    assert value.startswith(b"sigil1."), "Rune fixture did not issue a token"
    return b"Bearer " + value


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_listening(process, port):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError("server did not start")


@contextlib.contextmanager
def process(argv, **options):
    options.setdefault("stdout", subprocess.DEVNULL)
    options.setdefault("stderr", subprocess.DEVNULL)
    with subprocess.Popen(argv, **options) as proc:
        try:
            yield proc
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


class Relay(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 loopback test relay\r\n")
        in_data = False
        while line := self.rfile.readline():
            if in_data:
                if line == b".\r\n":
                    in_data = False
                    self.wfile.write(b"250 accepted\r\n")
                    self.server.delivered.append(recipient)
                continue
            if line.startswith(b"EHLO "):
                self.wfile.write(b"250 localhost\r\n")
            elif line.startswith(b"MAIL FROM:"):
                self.wfile.write(b"250 sender\r\n")
            elif line.startswith(b"RCPT TO:"):
                if b"reject@" in line:
                    self.wfile.write(b"550 rejected\r\n")
                elif b"stall@" in line:
                    self.server.release.wait(25)
                    return
                else:
                    recipient = line
                    self.wfile.write(b"250 recipient\r\n")
            elif line == b"DATA\r\n":
                in_data = True
                self.wfile.write(b"354 send mail\r\n")
            elif line == b"QUIT\r\n":
                self.wfile.write(b"221 goodbye\r\n")
                return
            else:
                self.wfile.write(b"500 unknown command\r\n")


def send(port, payload, expected, headers=(), path="/mail/send", method="POST", timeout=25):
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as conn:
        conn.putrequest(method, path)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(payload)))
        for value in headers:
            conn.putheader("Authorization", value)
        conn.endheaders(payload)
        reply = conn.getresponse()
        body = reply.read()
        assert reply.status == expected, f"expected status {expected}, got {reply.status}"
        if expected == 401:
            assert body == b"unauthorized"
            assert reply.getheader("WWW-Authenticate") == "Bearer"
        if expected in (200, 202):
            mail_id = json.loads(body)["mail_id"]
            assert re.fullmatch("[a-f0-9]{32}", mail_id)
            return mail_id
        assert all(value not in body for value in headers)
        return None


def mail(**overrides):
    envelope = {
        "from": "sender@example.test",
        "to": ["recipient@example.test"],
        "subject": "Raven HTTP test",
        "text_body": "hello",
    }
    envelope.update(overrides)
    return json.dumps(envelope).encode()


def wait_for_delivery(relay, count):
    deadline = time.monotonic() + 10
    while len(relay.delivered) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(relay.delivered) == count, "unexpected number of SMTP deliveries"


def main(raven_bin, sigix_bin, rune_bin):
    with tempfile.TemporaryDirectory() as temporary, socketserver.ThreadingTCPServer(
        ("127.0.0.1", 0), Relay
    ) as relay:
        relay.daemon_threads = True
        relay.delivered = []
        relay.release = threading.Event()
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        root = pathlib.Path(temporary)
        key = private_file(root, "key", os.urandom(32))
        sender = os.urandom(16)
        user = private_file(root, "user", sender)
        stranger = private_file(root, "stranger", os.urandom(16))
        raven_port, proxy_port = free_port(), free_port()
        while proxy_port == raven_port:
            proxy_port = free_port()
        config = root / "sigix.json"
        config.write_text(json.dumps({
            "listen": f"127.0.0.1:{proxy_port}",
            "routes": [{"prefix": "/mail/", "type": "proxy", "backends": [f"127.0.0.1:{raven_port}"]}],
        }))
        raven_args = list(map(str, (raven_bin,
            raven_port, root / "queue", root / "records", "127.0.0.1",
            relay.server_address[1], "-", key, "u" + sender.hex(),
        )))
        key.chmod(0o644)
        refused = subprocess.run(raven_args, capture_output=True, timeout=5)
        assert refused.returncode == 2, "Raven accepted an insecure audience key file"
        assert not refused.stdout and not refused.stderr, "Raven printed a startup error"
        key.chmod(0o600)
        try:
            with process(raven_args) as raven, process([sigix_bin, args(f"--config={config}")]) as sigix:
                wait_listening(raven, raven_port)
                wait_listening(sigix, proxy_port)
                good = token(rune_bin, root, key, user, "good")
                denied = token(rune_bin, root, key, stranger, "denied")
                wrong_aud = token(rune_bin, root, key, user, "wrong-aud", "another-service")
                expired = token(rune_bin, root, key, user, "expired", mode="expired")
                tag_start = good.rindex(b".") + 1
                replacement = b"A" if good[tag_start:tag_start + 1] != b"A" else b"B"
                forged = good[:tag_start] + replacement + good[tag_start + 1:]
                valid = (good,)

                send(proxy_port, mail(), 404, valid, path="/mail/unknown")
                send(proxy_port, b"", 405, valid, method="GET")
                for auth in ((), (b"Basic synthetic",), (forged,), (expired,), (wrong_aud,), (good, good)):
                    send(proxy_port, mail(), 401, auth)
                send(proxy_port, mail(), 403, (denied,))
                send(proxy_port, b"x" * (768 * 1024 + 1), 413, valid)
                send(proxy_port, mail(to=["to@example.test"] * 49,
                                      cc=["cc@example.test"], bcc=["bcc@example.test"]), 413, valid)
                send(proxy_port, mail(subject="invalid\r\nheader"), 400, valid)
                send(proxy_port, mail(text_body="x" * (256 * 1024), html_body="x"), 400, valid)
                send(proxy_port, mail(mail_id="client-id"), 400, valid)
                send(proxy_port, b"{", 400, valid)
                assert not relay.delivered

                payload = mail(to=["to@example.test"] * 50)
                payload += b" " * (768 * 1024 - len(payload))
                async_id = send(proxy_port, payload, 202, valid)
                wait_for_delivery(relay, 1)

                sync_path = "/mail/send?sync=true"
                sync_body = mail(idempotency_key="synchronous-replay")
                sync_id = send(proxy_port, sync_body, 200, valid, sync_path)
                assert async_id != sync_id
                assert send(proxy_port, sync_body, 200, valid, sync_path) == sync_id
                wait_for_delivery(relay, 2)
                send(proxy_port, mail(to=["reject@example.test"]), 502, valid, sync_path)
                before = time.monotonic()
                send(proxy_port, mail(to=["stall@example.test"]), 504, valid, sync_path)
                assert time.monotonic() - before < 18, "SMTP timeout exceeded 15 seconds plus HTTP overhead"
                assert len(relay.delivered) == 2
        finally:
            relay.release.set()
            relay.shutdown()
            thread.join(timeout=5)

    print("Stage 4 sigix, Rune auth, envelope limits and SMTP integration tests passed.")


if __name__ == "__main__":
    main(*sys.argv[1:])
