"""Exercise the native worker with a loopback SMTP relay and a real process crash."""

import os
from pathlib import Path
import socket
import subprocess
import sys


def exchange(listener, mode, after_data=None):
    client, _ = listener.accept()
    client.settimeout(5)
    with client, client.makefile("rb") as stream:
        client.sendall(b"220 mock.example.test\r\n")
        commands = (
            (b"EHLO ", b"250 mock.example.test\r\n"),
            (b"MAIL FROM:", b"250 sender ok\r\n"),
            (
                b"RCPT TO:",
                b"550 no such user\r\n" if mode == "permanent" else b"250 recipient ok\r\n",
            ),
        )
        for command, reply in commands:
            assert stream.readline().startswith(command), command
            client.sendall(reply)
        if mode == "permanent":
            return
        assert stream.readline() == b"DATA\r\n"
        client.sendall(b"354 send data\r\n")
        while True:
            line = stream.readline()
            assert line, "worker disconnected before end of DATA"
            if line == b".\r\n":
                break
        if after_data is not None:
            after_data()
            return
        if mode == "lost-reply":
            return
        if mode in ("transient", "final-retry"):
            client.sendall(b"451 try later\r\n")
            return
        client.sendall(b"250 accepted\r\n")
        assert stream.readline() == b"QUIT\r\n"
        client.sendall(b"221 goodbye\r\n")


def assert_passed(process):
    stdout, stderr = process.communicate(timeout=15)
    assert process.returncode == 0 and stdout.splitlines()[-1:] == ["0"], (stdout, stderr)


def run_case(binary, scratch, mode):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(15)
        env = dict(
            os.environ,
            RAVEN_TEST_DB=str(Path(scratch) / f"worker-{mode}"),
            RAVEN_TEST_SMTP_PORT=str(listener.getsockname()[1]),
            RAVEN_TEST_MODE=mode,
        )
        with subprocess.Popen(
            [binary], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as process:
            try:
                exchange(listener, mode)
                assert_passed(process)
            finally:
                if process.poll() is None:
                    process.kill()
        listener.setblocking(False)
        assert_no_connection(listener)


def assert_no_connection(listener):
    try:
        extra, _ = listener.accept()
    except BlockingIOError:
        return
    extra.close()
    raise AssertionError("worker opened an unexpected SMTP connection")


def crash_and_recover(binary, scratch):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(15)
        env = dict(
            os.environ,
            RAVEN_TEST_DB=str(Path(scratch) / "worker-crash"),
            RAVEN_TEST_SMTP_PORT=str(listener.getsockname()[1]),
            RAVEN_TEST_MODE="lost-reply",
        )
        with subprocess.Popen([binary], env=env) as process:
            try:
                exchange(listener, "lost-reply", after_data=process.kill)
                assert process.wait(timeout=5) < 0
            finally:
                if process.poll() is None:
                    process.kill()
        env["RAVEN_TEST_MODE"] = "recover"
        with subprocess.Popen(
            [binary], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as recovered:
            try:
                assert_passed(recovered)
            finally:
                if recovered.poll() is None:
                    recovered.kill()
        listener.setblocking(False)
        assert_no_connection(listener)


if __name__ == "__main__":
    executable, temporary = sys.argv[1:]
    for case in ("delivered", "transient", "final-retry", "permanent", "lost-reply"):
        run_case(executable, temporary, case)
    crash_and_recover(executable, temporary)
    print("Stage 3 SMTP and crash redelivery tests passed.")
