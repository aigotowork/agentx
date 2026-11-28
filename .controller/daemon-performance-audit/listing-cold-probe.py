#!/usr/bin/env python3
"""Compare real Linux native listings on disposable, identical SQLite state."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time


def invoke(binary, scope, args, *, check=True):
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENTX_")}
    env["AGENTX_DIR"] = str(scope)
    return subprocess.run([binary, *args], cwd=scope, env=env, capture_output=True, text=True, timeout=32, check=check)


@contextmanager
def daemon(binary, scope):
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENTX_")}
    env["AGENTX_DIR"] = str(scope)
    with (scope / "daemon.stderr").open("w") as stderr:
        process = subprocess.Popen([binary, "daemon", "serve", "--scope", scope], cwd=scope, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr)
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and process.poll() is None:
            status = invoke(binary, scope, ["daemon", "status", "--scope", scope], check=False)
            if status.returncode == 0 and re.search(fr"^Peer: pid={process.pid} ", status.stdout, re.M):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError(f"Disposable daemon failed to start: {(scope / 'daemon.stderr').read_text()}")
        yield process.pid
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def disk_bytes(pid):
    return int(next(line.split()[1] for line in Path(f"/proc/{pid}/io").read_text().splitlines() if line.startswith("read_bytes:")))


def measure(binary, scope):
    with daemon(binary, scope) as pid:
        with (scope / "agentx.db").open("rb") as database:
            os.posix_fadvise(database.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        before, start = disk_bytes(pid), time.monotonic()
        empty = invoke(binary, scope, ["list"])
        outcome = {"cold_wall_ms": round((time.monotonic() - start) * 1000, 1), "disk_bytes": disk_bytes(pid) - before}
        assert "No active agents." in empty.stdout
    return outcome


def seed_peers(scope):
    with sqlite3.connect(scope / "agentx.db") as database:
        now = time.time()
        for name, device in [("local", None), ("local-empty", ""), ("fresh", "Peer-A"), ("stale", "peer-a"), ("invalid", "peer-b"), ("missing", "peer-c")]:
            database.execute("INSERT INTO instances(name,created_at,origin_device_id,tool,status,status_time) VALUES(?,?,?,'qoder','listening',?)", (name, now, device, int(now)))
        for device, synced in [("Peer-A", str(now)), ("peer-a", str(now - 100)), ("peer-b", "invalid"), ("PEER-C", str(now))]:
            database.execute("INSERT INTO kv(key,value) VALUES(?,?)", (f"relay_sync_time_{device}", synced))


def main():
    baseline, candidate = (Path(path).resolve(strict=True) for path in sys.argv[1:])
    with tempfile.TemporaryDirectory(prefix="agentx-listing-compare-") as temp:
        root = Path(temp)
        reference = root / "reference"
        reference.mkdir()
        with daemon(baseline, reference):
            pass
        with sqlite3.connect(reference / "agentx.db") as database:
            database.execute("PRAGMA journal_mode=DELETE")
            database.execute("WITH RECURSIVE nums(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM nums WHERE n<340000) INSERT INTO kv(key,value) SELECT printf('fixture:%08d',n),printf('%0550d',n) FROM nums")
        results = {}
        for label, binary in [("baseline", baseline), ("candidate", candidate)]:
            scope = root / label
            scope.mkdir()
            shutil.copyfile(reference / "agentx.db", scope / "agentx.db")
            results[label] = measure(binary, scope)
            seed_peers(scope)
            with daemon(binary, scope):
                listing = invoke(binary, scope, ["list", "--all", "--json"])
                names = sorted(row["name"] for row in json.loads(listing.stdout))
                assert names == ["fresh", "local", "local-empty"], names
                results[label]["remaining"] = names
        print(json.dumps(results, indent=2), flush=True)
        assert results["baseline"]["disk_bytes"] >= 16 * 2**20, "baseline did not exercise cold storage"
        assert results["candidate"]["disk_bytes"] * 5 < results["baseline"]["disk_bytes"], "candidate still reads unrelated KV history"


if __name__ == "__main__":
    main()
