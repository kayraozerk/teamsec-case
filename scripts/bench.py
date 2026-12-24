"""Measure time, memory and disk use of the whole chain at several file sizes.

Usage:
    python -m scripts.bench --sizes 20,100,200 --work-dir /tmp/bench --json /tmp/bench/result.json

Every size gets a new database and runs, with the same programs as in production:
    upload v1 -> sync v1 (empty warehouse) -> upload v2 -> sync v2 (replaces v1) -> API requests
The bank and the API are gunicorn processes, the worker is `manage.py sync_worker --once`.

NEDEN from outside: a thread looks at the processes, at PostgreSQL's list of running statements
and at the folders every 0.1 s. The product code needs no measuring code, and what we measure is
what runs in production. A peak shorter than 0.1 s can be missed, so the worker's peak is also
read from the operating system when it exits (`peak_by_os`).

Needs PostgreSQL on this computer (its memory is read with `ps`) and a user that may create
databases. The database must not exist yet; it is dropped at the end.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

import httpx
import psycopg
from psycopg import sql

from adapter.contract import LOAN_TYPES
from config.env import env, load_dotenv
from scripts.generate_large_dataset import MIB, generate, loan_number

ROOT = Path(__file__).resolve().parent.parent
MANAGE = [sys.executable, str(ROOT / "manage.py")]
TENANT, BANK_KEY = "BANK001", "bench-key"
SAMPLE_S = 0.1
# Start of a statement in publish() -> name of the phase in the report.
PHASES = (
    ("COPY", "copy"),
    ("ANALYZE", "copy"),
    ("CREATE TEMP TABLE stg_plan", "checks"),
    ("SELECT source_row", "checks"),
    ("SELECT v, COUNT", "profile"),
    ("SELECT COUNT", "profile"),
    ("DELETE FROM dw_fact", "delete"),
    ("INSERT INTO dw_fact", "insert"),
    ("COMMIT", "commit"),
    ("SELECT dw_analyze_facts", "analyze"),
)


def connect(database: str) -> psycopg.Connection:
    return psycopg.connect(
        host=env("POSTGRES_HOST", "localhost"),
        port=env("POSTGRES_PORT", "5432"),
        user=env("POSTGRES_USER", "app_owner"),
        password=env("POSTGRES_PASSWORD"),
        dbname=database,
        autocommit=True,
    )


class Sampler(threading.Thread):
    """Remembers, per step, the biggest memory of each program and the biggest folder sizes."""

    def __init__(self, database: str, roots: dict[str, int], folders: dict[str, Path]):
        super().__init__(daemon=True)
        self.database, self.roots, self.folders = database, roots, folders
        self.step = "start"
        self.peak = defaultdict(lambda: defaultdict(int))  # step -> program or folder -> bytes
        self.seconds = defaultdict(lambda: defaultdict(float))  # step -> statement -> seconds
        self.running = True

    def run(self) -> None:
        with connect(self.database) as conn:
            last = time.monotonic()
            while self.running:
                step = self.step
                statements = conn.execute(
                    "SELECT pid, query FROM pg_stat_activity WHERE datname = %s "
                    "AND state = 'active' AND backend_type = 'client backend' "
                    "AND pid <> pg_backend_pid()",
                    [self.database],
                ).fetchall()
                now = time.monotonic()
                for _, query in statements:
                    self.seconds[step][" ".join(query.split())[:300]] += now - last
                last = now
                self._memory(step, {pid for pid, _ in statements})
                for name, folder in self.folders.items():
                    self._keep_max(step, name, folder_bytes(folder))
                time.sleep(SAMPLE_S)

    def _keep_max(self, step: str, name: str, value: int) -> None:
        self.peak[step][name] = max(self.peak[step][name], value)

    def _memory(self, step: str, backends: set[int]) -> None:
        listing = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,rss=,comm="],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        rows = {}
        for line in listing.splitlines():
            pid, ppid, rss, command = line.split(None, 3)
            rows[int(pid)] = (int(ppid), int(rss) * 1024, command)
        roots = dict(self.roots)  # a copy: the main thread adds and removes the worker
        for pid, (_, rss, command) in rows.items():
            if pid in backends:
                self._keep_max(step, "postgres", rss)
                continue
            ancestor = pid
            while ancestor in rows and ancestor not in roots.values():
                ancestor = rows[ancestor][0]
            for name, root in roots.items():
                if ancestor == root:
                    self._keep_max(step, "rust" if "loan-normalizer" in command else name, rss)


def folder_bytes(folder: Path) -> int:
    total = 0
    for path in folder.rglob("*"):
        try:
            total += path.stat().st_size if path.is_file() else 0
        except FileNotFoundError:  # deleted while we were looking
            continue
    return total


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def server(module: str, port: int, environ: dict, log: Path):
    """One gunicorn, with the options of docker-compose.yml."""
    command = [sys.executable, "-m", "gunicorn", module, "--bind", f"127.0.0.1:{port}"]
    with log.open("ab") as out:
        process = subprocess.Popen(  # noqa: S603
            [*command, "--timeout", "300"], cwd=ROOT, env=environ, stdout=out, stderr=out
        )
    try:
        for _ in range(100):
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        yield process.pid
    finally:
        process.terminate()
        process.wait()


@contextmanager
def new_database(name: str):
    with connect("postgres") as admin:
        # NEDEN no "IF EXISTS": a wrong --database must stop here and not delete somebody's data.
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield
        finally:
            # NEDEN not WITH (FORCE): it is refused while autovacuum, which is busy after the big
            # replace, works in the database. The plain form stops autovacuum by itself, and our
            # own connections are closed by now.
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def run_worker(environ: dict, log: Path, sampler: Sampler) -> tuple[float, int]:
    """One worker round; returns (seconds, biggest memory of the worker or its child)."""
    start = time.monotonic()
    with log.open("ab") as out:
        process = subprocess.Popen(  # noqa: S603
            [*MANAGE, "sync_worker", "--once"], cwd=ROOT, env=environ, stdout=out, stderr=out
        )
    sampler.roots["worker"] = process.pid
    _, status, usage = os.wait4(process.pid, 0)
    del sampler.roots["worker"]
    if status != 0:
        raise SystemExit(f"worker failed, see {log}")
    unit = 1 if sys.platform == "darwin" else 1024  # macOS counts bytes, Linux KiB
    return time.monotonic() - start, usage.ru_maxrss * unit


def phases(statements: dict[str, float]) -> dict[str, float]:
    result = defaultdict(float)
    for statement, seconds in statements.items():
        name = next((name for start, name in PHASES if statement.startswith(start)), "other")
        result[name] += seconds
    return {name: round(seconds, 1) for name, seconds in result.items()}


def measure(size_mib: int, args) -> dict:
    """The whole run for one file size."""
    work = args.work_dir / f"{size_mib}mib"
    temp, storage = work / "tmp", work / "bank"
    temp.mkdir(parents=True)
    log = args.work_dir / f"{size_mib}mib.log"
    bank_port, web_port = free_port(), free_port()
    environ = os.environ | {
        "POSTGRES_DB": args.database,
        "BANK_BASE_URL": f"http://127.0.0.1:{bank_port}",
        "BANK_KEYS": f"{TENANT}:{BANK_KEY},BANK002:unused-2,BANK003:unused-3",
        "BANK_STORAGE": str(storage),
        "TMPDIR": str(temp),  # so that all temporary files are in a folder we can measure
    }
    result: dict = {"target_mib": size_mib, "loan_type": args.loan_type, "steps": {}}
    with (
        new_database(args.database),
        connect(args.database) as db,
        server("config.wsgi_bank", bank_port, environ, log) as bank_pid,
        server("config.wsgi", web_port, environ, log) as web_pid,
    ):
        subprocess.run([*MANAGE, "migrate", "-v0"], cwd=ROOT, env=environ, check=True)  # noqa: S603
        created = subprocess.run(  # noqa: S603
            [*MANAGE, "create_api_key", "--tenant", TENANT, "--name", "bench"],
            cwd=ROOT,
            env=environ,
            check=True,
            capture_output=True,
            text=True,
        )
        key = re.search(r"tsk_\w+[\w-]*", created.stdout).group()
        api = httpx.Client(
            base_url=f"http://127.0.0.1:{web_port}/api", headers={"X-API-Key": key}, timeout=300
        )
        folders = {"temp_folder": temp, "bank_storage": storage}
        sampler = Sampler(args.database, {"bank": bank_pid, "web": web_pid}, folders)
        sampler.start()
        try:
            for version in (1, 2):
                files = work / f"v{version}"
                totals = generate(
                    files, args.loan_type, size_mib * MIB, seed=version, id_prefix=f"V{version}_"
                )
                name = f"upload_v{version}"
                sampler.step = name
                seconds = upload(bank_port, args.loan_type, files)
                result["steps"][name] = {"seconds": round(seconds, 1)}
                shutil.rmtree(files)

                name = f"sync_v{version}"
                sampler.step = name
                wal = db.execute("SELECT pg_current_wal_lsn()").fetchone()[0]
                seconds, peak = run_worker(environ, log, sampler)
                sampler.step = "between"
                written = db.execute(
                    "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), %s)::bigint", [wal]
                ).fetchone()[0]
                job = api.get("/jobs").json()["results"][0]
                if job["status"] != "SUCCEEDED":
                    raise SystemExit(f"{name}: {job['status']} {job['error_code']}, see {log}")
                result["steps"][name] = {
                    "seconds": round(seconds, 1),
                    "timings_ms": job["timings_ms"],
                    "peak_by_os": peak,
                    "wal_bytes": written,  # of the whole PostgreSQL server
                    "database_bytes": db.execute(
                        "SELECT pg_database_size(current_database())"
                    ).fetchone()[0],
                }
                result[f"v{version}"] = vars(totals)
                assert job["counts"] == {"credit": totals.loans, "payment": totals.installments}
            sampler.step = "api"
            result["api_ms"] = api_requests(api, args.loan_type, totals.installments)
        finally:
            sampler.running = False
            sampler.join()
            api.close()
        result["temp_file_bytes"] = db.execute(
            "SELECT temp_bytes FROM pg_stat_database WHERE datname = current_database()"
        ).fetchone()[0]
    for step, peaks in sampler.peak.items():
        if step in result["steps"] or step == "api":
            target = result["steps"].setdefault(step, {})
            target["peak_bytes"] = dict(peaks)
            if step.startswith("sync"):
                target["publish_seconds"] = phases(sampler.seconds[step])
                slowest = sorted(sampler.seconds[step].items(), key=lambda item: -item[1])
                target["slowest_statements"] = {q: round(s, 1) for q, s in slowest[:12]}
    return result


def upload(port: int, loan_type: str, files: Path) -> float:
    start = time.monotonic()
    with (files / "credit.csv").open("rb") as credit, (files / "payment.csv").open("rb") as payment:
        response = httpx.post(  # file objects are sent in small blocks
            f"http://127.0.0.1:{port}/bank/{TENANT}/{loan_type}/uploads?publish=true",
            files={"credit": credit, "payment": payment},
            headers={"X-Bank-Key": BANK_KEY},
            timeout=300,
        )
    response.raise_for_status()
    return time.monotonic() - start


def api_requests(api: httpx.Client, loan_type: str, installments: int) -> dict[str, int]:
    """Milliseconds of typical requests on the loaded warehouse (median of 3)."""
    data = f"/data?loan_type={loan_type}"
    last_page = -(-installments // 200)
    requests = {
        "loans, first page": data,
        "installments, first page": f"{data}&resource=installments",
        "installments of one loan": f"{data}&resource=installments"
        f"&loan_account_number={loan_number('V2_', 100)}",
        "installments, last page": f"{data}&resource=installments&page_size=200&page={last_page}",
        "profiling": f"/profiling?loan_type={loan_type}",
    }
    result = {}
    for name, url in requests.items():
        times = []
        for _ in range(3):
            start = time.monotonic()
            answer = api.get(url).raise_for_status().json()
            times.append(time.monotonic() - start)
            # NEDEN: a wrong page or loan number would be an empty answer, and a fast one.
            assert answer.get("results") or answer.get("datasets"), url
        result[name] = round(sorted(times)[1] * 1000)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sizes", default="20,100,200", help="payment file sizes in MiB")
    parser.add_argument("--loan-type", choices=LOAN_TYPES, default="RETAIL")
    parser.add_argument("--database", default="loan_bench", help="is created and dropped")
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--json", type=Path, help="also write the full result to this file")
    args = parser.parse_args()
    args.work_dir = args.work_dir.resolve()
    load_dotenv(ROOT / ".env")
    sizes = [int(size) for size in args.sizes.split(",")]
    # NEDEN before the loop: the cleanup below deletes these folders, so they must be ours.
    for size in sizes:
        if (args.work_dir / f"{size}mib").exists():
            parser.error(f"{args.work_dir / f'{size}mib'} already exists; delete it first")
    results = []
    for size in sizes:
        try:
            results.append(measure(size, args))
        finally:  # hundreds of MiB, also after Ctrl-C
            shutil.rmtree(args.work_dir / f"{size}mib", ignore_errors=True)
        print(json.dumps(results[-1], indent=2), flush=True)
        if args.json:
            args.json.write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
