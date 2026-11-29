"""Submit distinct mail IDs with one idempotency key from concurrent processes."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
import os
import subprocess
import sys
import time


def main():
    binary, scratch = sys.argv[1:]
    database = Path(scratch) / "records-concurrent"
    workers = 8
    start = Barrier(workers)

    def submit(index):
        env = dict(os.environ, RAVEN_TEST_DB=str(database), RAVEN_TEST_MAIL_ID=f"race-{index}")
        start.wait(timeout=10)
        deadline = time.monotonic() + 30
        busy = 0
        while time.monotonic() < deadline:
            result = subprocess.run(
                [binary], env=env, capture_output=True, text=True, check=True, timeout=10
            )
            code = int(result.stdout.splitlines()[-1])
            if code != 3:
                assert code in (1, 2), result.stdout + result.stderr
                return code, busy
            busy += 1
            time.sleep(0.02)
        raise AssertionError(f"worker {index} did not complete before the deadline")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(submit, range(workers)))

    assert sorted(code for code, _ in results) == [1] + [2] * (workers - 1), results
    assert sum(busy for _, busy in results) > 0, results
    print("Stage 2 concurrent submissions: one delivery claim, seven duplicates.")

    database = Path(scratch) / "records-native"
    stored = (database / "main.db").read_bytes() + (database / "wal.log").read_bytes()
    for forbidden in (
        b"record-test-to@example.test",
        b"record-test-cc@example.test",
        b"record-test-bcc@example.test",
        b"record-test-private-subject",
        b"record-test-private-body",
        b"record-test-private-key",
    ):
        assert forbidden not in stored, forbidden


if __name__ == "__main__":
    main()
