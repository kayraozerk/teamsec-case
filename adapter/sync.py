"""One sync job from start to end.

    manifest -> download both files -> loan-normalizer on both -> publish()

How it can end:
    SUCCEEDED  publish() committed
    REJECTED   the data has ERRORs (Rust exit 2, or the SQL checks inside publish())
    UNCHANGED  the bank has nothing newer than what we have
    FAILED     anything else; the worker retries later (job_queue.fail_job)

NEDEN no transaction here: downloads and Rust can take minutes, and publish() and
record_rejection() open their own durable transactions, which refuse to run inside another one.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings
from django.db import connection

from adapter.bank_client import BankClient, Manifest, VersionGone
from adapter.contract import KINDS
from adapter.failures import describe, error_code
from adapter.findings import rust_findings
from adapter.job_queue import SCHEDULED, fail_job, finish_unchanged, short_transaction
from adapter.jobs import transition
from adapter.llm_mapper import extra_aliases
from adapter.models import DatasetState, SyncJob, SyncStage, SyncStatus
from adapter.normalizer import NormalizerResult, run_normalizer
from adapter.warehouse import RejectSnapshot, StaleSnapshot, publish, record_rejection
from adapter.workspace import job_folder

logger = logging.getLogger(__name__)


def run_job(job: SyncJob, bank: BankClient) -> None:
    """Process one RUNNING job; every outcome, also a crash, ends in a final status."""
    timings: dict[str, int] = {}
    try:
        with job_folder() as folder:
            _process(job, bank, Path(folder), timings)
    except Exception as exc:
        code = error_code(exc)
        logger.error("job %s failed with %s: %s", job.pk, code, describe(exc))
        logger.debug("job %s", job.pk, exc_info=exc)  # NEDEN only DEBUG: may quote cell values
        # NEDEN: if the database connection itself broke, a new one is needed to write FAILED.
        connection.close_if_unusable_or_obsolete()
        fail_job(job, code)
    # NEDEN attempts: the row may already belong to a newer attempt (see transition()).
    SyncJob.unscoped.filter(pk=job.pk, attempts=job.attempts).update(timings=timings)


def _process(job: SyncJob, bank: BankClient, folder: Path, timings: dict[str, int]) -> None:
    tenant_id, loan_type = job.tenant_id, job.loan_type

    # A. Is there anything to do? Costs one small request.
    manifest = fetch_manifest(bank, tenant_id, loan_type)
    if manifest is None:
        return finish_unchanged(job, "NO_SNAPSHOT")
    version = manifest.version
    _progress(job, source_version=version)
    if not is_new(version, tenant_id, loan_type, job.trigger):
        return finish_unchanged(job)

    # B. Both files of the SAME version, checked against the manifest we decided on.
    with _timed(timings, "fetch"):
        for kind in KINDS:
            expected = manifest.files[kind]
            bank.download(tenant_id, loan_type, version, kind, folder / f"{kind}.raw", expected)

    # C. NEDEN both files, even if the first has ERRORs: the bank gets one complete report.
    _progress(job, stage=SyncStage.NORMALIZING, timings=timings)
    with _timed(timings, "normalize"):
        results = {kind: _normalize(loan_type, kind, folder) for kind in KINDS}
    aliases = {}
    if settings.LLM_ENABLED:
        with _timed(timings, "llm"):
            aliases = extra_aliases(job, loan_type, [result.report for result in results.values()])
    # NEDEN Rust runs again: it stays the only place that turns a cell into a value.
    for kind, found in aliases.items():
        with _timed(timings, "normalize"):
            results[kind] = _normalize(loan_type, kind, folder, found)

    # [credit, payment], as publish() expects
    reports = [result.report for result in results.values()]
    _progress(job, stage=SyncStage.VALIDATING, timings=timings, **_engine_and_counts(reports))
    if any(result.exit_code == 2 for result in results.values()):
        return record_rejection(job, tenant_id, loan_type, version, rust_findings(reports))

    # D. NEDEN one stage for SQL checks and replace: they are one transaction, and other
    # connections could not see a stage that is written in the middle of it.
    _progress(job, stage=SyncStage.PUBLISHING)
    with _timed(timings, "publish"):
        try:
            publish(
                job,
                tenant_id,
                loan_type,
                version,
                folder / "credit.csv",
                folder / "payment.csv",
                reports,
                content_sha256={kind: manifest.files[kind].sha256 for kind in KINDS},
            )
        except RejectSnapshot as rejected:
            # publish() has rolled back; only now can the report be stored.
            record_rejection(job, tenant_id, loan_type, version, rejected.report)
        except StaleSnapshot:
            finish_unchanged(job, "STALE")


def fetch_manifest(
    bank: BankClient, tenant_id: str, loan_type: str, retry: bool = True
) -> Manifest | None:
    """The bank's current manifest, or None if it has never published this slot."""
    state = DatasetState.objects.for_tenant(tenant_id).filter(loan_type=loan_type)
    try:
        manifest = bank.get_manifest(tenant_id, loan_type, retry)
    except VersionGone:
        # NEDEN two meanings of a 404: before the first snapshot it is normal. But if we have
        # live data from this slot, the bank has lost something, and people should see that.
        if state.filter(active_version__isnull=False).exists():
            raise
        return None
    with short_transaction():
        state.update(last_seen_version=manifest.version)
    return manifest


def is_new(version: int, tenant_id: str, loan_type: str, trigger: str) -> bool:
    """Should this version be processed? Asked by the scan and again by the job itself."""
    state = DatasetState.objects.for_tenant(tenant_id).get(loan_type=loan_type)
    done = state.active_version or 0
    if trigger == SCHEDULED:
        # NEDEN only SCHEDULED: a rejected version is "processed", so the worker does not load
        # the same broken file every 30 s. A person may try it again, e.g. after the contract
        # got a new alias.
        done = max(done, state.last_processed_version or 0)
    return version > done


def _normalize(
    loan_type: str, kind: str, folder: Path, aliases: dict | None = None
) -> NormalizerResult:
    raw, output, report = (folder / f"{kind}.{ext}" for ext in ("raw", "csv", "json"))
    if aliases is None:
        return run_normalizer(loan_type, kind, raw, output, report)
    extra = folder / f"{kind}.aliases.json"
    extra.write_text(json.dumps(aliases), encoding="utf-8")
    return run_normalizer(loan_type, kind, raw, output, report, extra_aliases=extra)


def _engine_and_counts(reports: list[dict]) -> dict:
    # NEDEN rows_read: a rejected job also shows how big the snapshot was. On success publish()
    # replaces it with the number of rows really loaded.
    counts = {kind: report["rows_read"] for kind, report in zip(KINDS, reports, strict=True)}
    engine, engine_version = reports[0]["engine"], reports[0]["engine_version"]
    return {"counts": counts, "engine": engine, "engine_version": engine_version}


def _progress(job: SyncJob, **fields) -> None:
    """Save what is known so far, so that GET /api/sync/{job_id} can show it."""
    # NEDEN transition() RUNNING -> RUNNING: if the job was closed meanwhile (reaper), this
    # raises and we stop, instead of working on for a job that is no longer ours.
    transition(job, SyncStatus.RUNNING, SyncStatus.RUNNING, **fields)


@contextmanager
def _timed(timings: dict[str, int], name: str):
    start = time.monotonic()
    try:
        yield
    finally:  # also for a step that failed: "60 s, then timeout" is worth knowing
        timings[name] = timings.get(name, 0) + round((time.monotonic() - start) * 1000)
