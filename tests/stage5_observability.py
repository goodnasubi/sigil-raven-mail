"""Exercise Raven telemetry against the pinned Argus collector over loopback."""
import base64
import contextlib
import datetime
import email
import email.policy
import hashlib
import http.client
import json
import os
import pathlib
import socket
import socketserver
import sys
import tempfile
import threading
import time

from stage4_http import free_port, mail, private_file, process, send, token, wait_listening

COMPONENT = "sigil-raven-mail"
BODY = "body-canary-7f148b04"
SUBJECT = "subject-canary-2a30b77d"
ATTACHMENT = b"attachment-canary-77e2e590"
PASSWORD = b"smtp-password-canary-77b28415"
ADDRESS = "private-recipient@example.test"


@contextlib.contextmanager
def server(handler, **attributes):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler) as listener:
        listener.daemon_threads = True
        vars(listener).update(attributes)
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        try:
            yield listener
        finally:
            listener.shutdown()
            thread.join(timeout=5)


class ArgusProxy(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            with socket.create_connection(("127.0.0.1", self.server.upstream), timeout=5) as upstream:
                with upstream.makefile("rb") as replies:
                    while line := self.rfile.readline(65537):
                        self.server.wire.append(line)
                        upstream.sendall(line)
                        reply = replies.readline(256)
                        if reply == b"OK\n":
                            self.server.accepted.append(json.loads(line))
                        elif reply:
                            self.server.rejected.append(reply)
                        self.wfile.write(reply)
        except OSError:
            # An absent collector is part of this test.
            return


class SmtpRelay(socketserver.StreamRequestHandler):
    def handle(self):
        if self.server.require_tls:
            self.wfile.write(b"220 relay\r\n")
            assert self.rfile.readline().startswith(b"EHLO ")
            self.wfile.write(b"250-localhost\r\n250 STARTTLS\r\n")
            assert self.rfile.readline() == b"STARTTLS\r\n"
            self.wfile.write(b"550 " + PASSWORD + b"\r\n")
            return

        self.wfile.write(b"220 relay\r\n")
        recipients = []
        body = bytearray()
        in_data = False
        while line := self.rfile.readline():
            if in_data:
                if line != b".\r\n":
                    body.extend(line)
                    continue
                self.server.delivered.append((int(time.time()), recipients, bytes(body)))
                self.wfile.write(b"250 delivery accepted\r\n")
                in_data = False
            elif line.startswith((b"EHLO ", b"MAIL FROM:")):
                self.wfile.write(b"250 OK\r\n")
            elif line.startswith(b"RCPT TO:"):
                address = line.split(b"<", 1)[1].split(b">", 1)[0].decode()
                self.server.attempted.append((int(time.time()), address))
                if address.startswith("reject@"):
                    self.wfile.write(b"550 " + PASSWORD + b"\r\n")
                elif address.startswith("transient-sync@"):
                    self.wfile.write(b"451 " + PASSWORD + b"\r\n")
                elif address.startswith("retry@") and not self.server.retried:
                    self.server.retried = True
                    self.wfile.write(b"451 " + PASSWORD + b"\r\n")
                else:
                    recipients.append(address)
                    self.wfile.write(b"250 OK\r\n")
            elif line == b"DATA\r\n":
                in_data = True
                self.wfile.write(b"354 send data\r\n")
            elif line == b"QUIT\r\n":
                self.wfile.write(b"221 goodbye\r\n")
                return
            else:
                self.wfile.write(b"500 unexpected command\r\n")


def wait_for(condition, description, timeout=12):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError(description)


def max_mail(addresses):
    attachment = {
        "name": "filename-canary-5ab82f1d.bin",
        "content_type": "application/octet-stream",
        "data_base64": base64.b64encode((ATTACHMENT * 9000)[:196608]).decode(),
    }
    envelope = json.loads(mail(
        to=addresses[:25], cc=addresses[25:45], bcc=addresses[45:],
        subject=SUBJECT, text_body=BODY, attachments=[attachment, attachment],
    ))

    def compact():
        return json.dumps(envelope, separators=(",", ":")).encode()

    limit = 768 * 1024
    assigned_id_bytes = len(b',"mail_id":"' + b"0" * 32 + b'"')
    envelope["text_body"] += "x" * (limit - assigned_id_bytes - len(compact()))
    assert len(envelope["text_body"]) <= 256 * 1024
    # Match the size of both the HTTP body and the canonical Herald payload.
    payload = compact() + b" " * assigned_id_bytes
    assert len(payload) == limit
    return payload, attachment


def metric(records, name, value, **labels):
    return any(
        row.get("name") == name
        and row.get("value") >= value
        and all(row["labels"].get(key) == label for key, label in labels.items())
        for row in records
    )


def main(raven_bin, rune_bin, argus_bin):
    with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
        root = pathlib.Path(directory)
        key = private_file(root, "key", os.urandom(32))
        user = private_file(root, "user", os.urandom(16))
        smtp_secret = private_file(root, "smtp-secret", b"raven-user:" + PASSWORD)
        authorization = token(rune_bin, root, key, user, "token")
        raven_port, argus_port, secret_raven_port = [free_port() for _ in range(3)]
        relay = stack.enter_context(server(
            SmtpRelay, require_tls=False, attempted=[], delivered=[], retried=False,
        ))
        secret_relay = stack.enter_context(server(SmtpRelay, require_tls=True))
        ingest = stack.enter_context(server(
            ArgusProxy, upstream=argus_port, wire=[], accepted=[], rejected=[],
        ))
        env = dict(os.environ, RAVEN_ARGUS_PORT=str(ingest.server_address[1]))
        stdio = root / "raven.log"
        log = stack.enter_context(stdio.open("wb"))

        def start_raven(port, relay_port, secret, prefix):
            command = list(map(str, (
                raven_bin, port, root / (prefix + "-queue"), root / (prefix + "-records"),
                "127.0.0.1", relay_port, secret, key, "u" + user.read_bytes().hex(),
            )))
            proc = stack.enter_context(process(command, env=env, stdout=log, stderr=log))
            wait_listening(proc, port)
            return proc

        raven = start_raven(raven_port, relay.server_address[1], "-", "main")
        headers = (authorization,)
        addresses = [ADDRESS] + [f"private-{i}@example.test" for i in range(1, 50)]
        payload, attachment = max_mail(addresses)
        send(raven_port, payload + b" ", 413, headers)
        send(raven_port, mail(to=addresses + ["extra@example.test"]), 413, headers)
        send(raven_port, mail(send_at="tomorrow"), 400, headers)
        send(raven_port, mail(send_at=int(time.time()) + 86410), 400, headers)
        outage_id = send(raven_port, mail(to=[ADDRESS]), 202, headers)
        wait_for(lambda: len(relay.delivered) == 1, "Argus outage interrupted delivery")
        # Let the sender finish accounting for the three logs before restoring Argus.
        time.sleep(1.3)
        argus = stack.enter_context(process([argus_bin, str(root / "argus-db"), str(argus_port)]))
        wait_listening(argus, argus_port)
        wait_for(lambda: metric(ingest.accepted, "raven_telemetry_dropped_total", 3),
                 "Argus did not receive the cumulative outage count", timeout=22)

        scheduled = int(time.time()) + 8
        delay_id = send(raven_port, mail(to=[ADDRESS], subject=SUBJECT, text_body=BODY,
                                       send_at=scheduled), 202, headers)
        assert int(time.time()) < scheduled, "fixture did not submit mail before its deadline"
        send(raven_port, mail(send_at=scheduled), 400, headers, "/mail/send?sync=true")
        wait_for(lambda: len(relay.delivered) == 2, "scheduled mail was not delivered")
        assert relay.delivered[1][0] >= scheduled
        attempts = [ts for ts, address in relay.attempted if address == ADDRESS]
        assert len(attempts) == 2 and attempts[-1] >= scheduled, "SMTP was attempted early"

        sync = "/mail/send?sync=true"
        send(raven_port, mail(to=["reject@example.test"], subject=SUBJECT, text_body=BODY,
                             attachments=[attachment]), 502, headers, sync)
        send(raven_port, mail(to=["transient-sync@example.test"]), 502, headers, sync)
        retry_address = "retry@example.test"
        send(raven_port, mail(to=[retry_address]), 202, headers)
        wait_for(lambda: any(row.get("msg") == "retry_scheduled" for row in ingest.accepted),
                 "temporary SMTP failure was not observed")
        wait_for(lambda: metric(ingest.accepted, "raven_retry_total", 1),
                 "the Herald retry did not reach Argus", timeout=52)
        retry_times = [ts for ts, address in relay.attempted if address == retry_address]
        assert len(retry_times) == 2 and retry_times[1] >= retry_times[0] + 30
        assert len(relay.delivered) == 3

        max_start = time.monotonic()
        async_id = send(raven_port, payload, 202, headers, timeout=120)
        max_accepted = time.monotonic() - max_start
        wait_for(lambda: len(relay.delivered) == 4, "maximum envelope was not delivered", timeout=120)
        max_delivered = time.monotonic() - max_start
        assert relay.delivered[3][1] == addresses
        decoded = email.message_from_bytes(relay.delivered[3][2], policy=email.policy.default)
        assert decoded.get_body().get_content().startswith(BODY)
        assert [part.get_payload(decode=True) for part in decoded.iter_attachments()] == [
            base64.b64decode(attachment["data_base64"]),
            base64.b64decode(attachment["data_base64"]),
        ]

        assert not ingest.rejected, "Argus rejected a Raven record"
        raven.terminate()
        raven.wait(timeout=5)
        time.sleep(1.1)
        # The configured secret is loaded, and a relay reflects the same canary
        # in a failing SMTP reply. Both sources must stay out of telemetry.
        start_raven(secret_raven_port, secret_relay.server_address[1], smtp_secret, "secret")
        send(secret_raven_port, mail(to=[ADDRESS]), 502, headers, sync)
        recipient_hash = hashlib.sha256(ADDRESS.encode()).hexdigest()
        wait_for(lambda: any(
            row.get("msg") == "permanent_failure"
            and row["fields"]["recipient_sha256"] == [recipient_hash]
            for row in ingest.accepted
        ), "the password-bearing relay failure was not logged safely")

        rows = ingest.accepted[:]
        assert {"accepted", "relay_started", "success", "permanent_failure", "retry_scheduled"} <= {
            row["msg"] for row in rows if "msg" in row
        }
        assert metric(rows, "raven_send_total", 2, state="transient_failure")
        assert metric(rows, "raven_send_total", 1, state="permanent_failure")
        assert metric(rows, "raven_send_total", 2, state="success")
        assert metric(rows, "raven_active_workers", 1)
        assert metric(rows, "raven_send_duration_seconds_bucket", 1, le="+Inf")
        assert metric(rows, "raven_send_duration_seconds_count", 3)
        assert metric(rows, "raven_send_duration_seconds_sum", 0)
        for row in rows:
            assert row["component"] == COMPONENT
            assert datetime.datetime.fromisoformat(row["ts"]).tzinfo == datetime.timezone.utc
            if "msg" in row:
                assert set(row["fields"]) == {"recipient_sha256"}
            else:
                expected_labels = {"component"}
                if row["name"] == "raven_send_total":
                    expected_labels.add("state")
                    assert row["labels"]["state"] in {
                        "success", "transient_failure", "permanent_failure", "suppressed",
                    }
                elif row["name"].endswith("_bucket"):
                    expected_labels.add("le")
                assert set(row["labels"]) == expected_labels

        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", argus_port, timeout=5)) as conn:
            conn.request("GET", f"/api/logs?component={COMPONENT}&prefix=accepted")
            reply = conn.getresponse()
            assert reply.status == 200
            assert recipient_hash.encode() in reply.read()

        output = b"".join(ingest.wire) + stdio.read_bytes()
        for sensitive in (ADDRESS.encode(), b"private-49@example.test", BODY.encode(),
                          SUBJECT.encode(), ATTACHMENT, attachment["data_base64"][:64].encode(),
                          attachment["name"].encode(), PASSWORD, base64.b64encode(PASSWORD),
                          authorization, authorization.split()[1], async_id.encode(), outage_id.encode(), delay_id.encode()):
            assert sensitive not in output, "protected input was found in Raven output"

    print("Stage 5 Argus ingest, outage recovery, privacy, maximum load and delayed delivery passed.")
    print(f"768 KiB / 50 recipients: HTTP acceptance {max_accepted:.2f}s, SMTP delivery {max_delivered:.2f}s.")


if __name__ == "__main__":
    main(*sys.argv[1:])
