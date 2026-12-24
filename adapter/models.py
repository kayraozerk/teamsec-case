"""Database models.

Two groups, deliberately different:

* Control tables (`tenant`, `api_key`, `user_tenant`, `ctl_*`) are normal *managed* models:
  Django creates them through ordinary migrations.
* Warehouse tables (`dw_*`) are `managed = False`: their DDL lives in a hand-written
  `RunSQL` migration (0002) so the composite PK/FK is visible line by line. The models
  below only describe the columns so the API can *read* them through the ORM.

NEDEN `objects = TenantScopedManager()` on every tenant-owned model: `objects`
raises unless you say `.for_tenant(t)`; `unscoped` is the explicit escape hatch for the worker
and tests. `objects` is declared first so it is also Django's default manager.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import CompositePrimaryKey, Q

from adapter.tenancy import TenantScopedManager

LOAN_TYPES = ["RETAIL", "COMMERCIAL"]


def _in(column: str, values: list[str]) -> Q:
    return Q(**{f"{column}__in": values})


class Tenant(models.Model):
    # NEDEN text PK like 'BANK001': the tenant id is also the bank's path segment and the
    # value of the RLS setting (`app.tenant_id`); a surrogate integer would need a join.
    id = models.CharField(primary_key=True, max_length=32)
    name = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "tenant"


class ApiKey(models.Model):
    """Only the sha256 of the key is stored; the plaintext is shown once at creation."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="api_keys")
    # NEDEN prefix: lets the auth code find ONE candidate row by index, then compare hashes
    # in constant time. It is not secret.
    prefix = models.CharField(max_length=8, unique=True)
    key_hash = models.CharField(max_length=64)
    name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "api_key"
        constraints = [
            # NEDEN: Django has no fixed-width CHAR; the check gives the same guarantee as
            # char(64) (a sha256 hex digest is always 64 characters).
            models.CheckConstraint(
                condition=Q(key_hash__regex=r"^[0-9a-f]{64}$"), name="api_key_hash_is_sha256_hex"
            ),
            models.CheckConstraint(
                condition=Q(prefix__regex=r"^.{8}$"), name="api_key_prefix_len8"
            ),
        ]


class UserTenant(models.Model):
    # NEDEN OneToOne: one tenant per dashboard user, so the session user
    # alone determines the tenant.
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tenant_link"
    )
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="users")

    class Meta:
        db_table = "user_tenant"


# NEDEN enums at module level: a nested Meta class cannot see the enclosing class body.
class SyncStatus(models.TextChoices):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    REJECTED = "REJECTED"  # data error: no retry, version counts as processed
    FAILED = "FAILED"  # infrastructure error: retried with backoff
    UNCHANGED = "UNCHANGED"  # version not newer than the active one


class SyncStage(models.TextChoices):
    FETCHING = "FETCHING"
    NORMALIZING = "NORMALIZING"
    VALIDATING = "VALIDATING"
    PUBLISHING = "PUBLISHING"


class SyncJob(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="sync_jobs")
    loan_type = models.TextField()
    trigger = models.TextField()
    status = models.TextField(default=SyncStatus.QUEUED)
    # NEDEN status and stage are separate columns: status is the *result*, stage is *where*
    # a RUNNING job currently is.
    stage = models.TextField(null=True, blank=True)
    source_version = models.IntegerField(null=True, blank=True)
    error_code = models.TextField(null=True, blank=True)
    error_message = models.TextField(null=True, blank=True)
    engine = models.TextField(null=True, blank=True)
    engine_version = models.TextField(null=True, blank=True)
    attempts = models.IntegerField(default=0)
    counts = models.JSONField(default=dict)
    timings = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    objects = TenantScopedManager()
    unscoped = models.Manager()

    class Meta:
        db_table = "ctl_sync_job"
        constraints = [
            models.CheckConstraint(
                condition=_in("loan_type", LOAN_TYPES), name="sync_job_loan_type_valid"
            ),
            models.CheckConstraint(
                condition=_in("trigger", ["MANUAL", "SCHEDULED"]), name="sync_job_trigger_valid"
            ),
            models.CheckConstraint(
                condition=_in("status", SyncStatus.values), name="sync_job_status_valid"
            ),
            models.CheckConstraint(
                condition=Q(stage__isnull=True) | _in("stage", SyncStage.values),
                name="sync_job_stage_valid",
            ),
            # NEDEN partial unique index: at most one QUEUED/RUNNING job per slot. The DB,
            # not application code, makes concurrent POST /api/sync calls deduplicate.
            models.UniqueConstraint(
                fields=["tenant", "loan_type"],
                condition=_in("status", ["QUEUED", "RUNNING"]),
                name="one_active_job",
            ),
        ]
        indexes = [
            # history screen: newest jobs of one slot first
            models.Index(
                "tenant", "loan_type", models.F("created_at").desc(), name="sync_job_history_idx"
            ),
        ]


class DatasetState(models.Model):
    # NEDEN CompositePrimaryKey (Django 5.2): the natural key *is* (tenant, loan_type), no
    # surrogate id needed. Verified to work with migrations on a managed model; Django
    # models with a composite PK cannot be the target of a ForeignKey, and nothing needs to.
    pk = CompositePrimaryKey("tenant", "loan_type")
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="dataset_states")
    loan_type = models.TextField()
    active_version = models.IntegerField(null=True, blank=True)
    active_job = models.ForeignKey(
        SyncJob, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    last_seen_version = models.IntegerField(null=True, blank=True)
    last_processed_version = models.IntegerField(null=True, blank=True)
    last_result = models.TextField(null=True, blank=True)
    # NEDEN jsonb {"credit": "<sha256>", "payment": "<sha256>"}: one value per file of the
    # snapshot, so "same bytes again" can be detected per file.
    content_sha256 = models.JSONField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    row_counts = models.JSONField(default=dict)
    failure_count = models.IntegerField(default=0)
    # NEDEN: FAILED backoff (30 s … 10 min) must survive a worker restart, so the next
    # allowed attempt is stored, not kept in memory.
    next_retry_at = models.DateTimeField(null=True, blank=True)

    objects = TenantScopedManager()
    unscoped = models.Manager()

    class Meta:
        db_table = "ctl_dataset_state"
        constraints = [
            models.CheckConstraint(
                condition=_in("loan_type", LOAN_TYPES), name="dataset_state_loan_type_valid"
            ),
        ]


class ValidationSummary(models.Model):
    job = models.ForeignKey(SyncJob, on_delete=models.CASCADE, related_name="validation_rows")
    # NEDEN tenant_id/loan_type repeated although job knows them: row level security
    # needs a tenant column on the table itself, and it avoids a join on reads.
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="+")
    loan_type = models.TextField()
    rule_id = models.TextField()
    severity = models.TextField()
    file = models.TextField()
    count = models.BigIntegerField()
    samples = models.JSONField(default=list)  # bounded list (≤10) enforced by the loader

    objects = TenantScopedManager()
    unscoped = models.Manager()

    class Meta:
        db_table = "ctl_validation_summary"
        constraints = [
            models.CheckConstraint(
                condition=_in("loan_type", LOAN_TYPES), name="validation_loan_type_valid"
            ),
            models.CheckConstraint(
                condition=_in("severity", ["ERROR", "WARNING", "FIX"]),
                name="validation_severity_valid",
            ),
            models.CheckConstraint(
                condition=_in("file", ["credit", "payment", "snapshot"]),
                name="validation_file_valid",
            ),
        ]
        # NEDEN no explicit index on job: the ForeignKey already creates one on job_id.


class LlmMapping(models.Model):
    """Every answer of the LLM: the record of what it decided, and at the same time the cache."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="+")
    field = models.TextField()  # CSV column, e.g. installment_status
    value = models.TextField()  # as the contract compares it: trimmed, upper case
    code = models.TextField(null=True)  # NULL: the model said that no code fits
    model = models.TextField()
    prompt_hash = models.CharField(max_length=16)
    # The job that asked first; later jobs use this row again.
    job = models.ForeignKey(SyncJob, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TenantScopedManager()
    unscoped = models.Manager()

    class Meta:
        db_table = "ctl_llm_mapping"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "field", "value", "model", "prompt_hash"],
                name="one_answer_per_value",
            ),
        ]


# ----------------------------------------------------------------------------------------
# Warehouse (managed = False; DDL is in migrations/0002_warehouse_tables.py)
# ----------------------------------------------------------------------------------------
def _money() -> models.DecimalField:
    return models.DecimalField(max_digits=20, decimal_places=2)


def _rate(**kw) -> models.DecimalField:
    return models.DecimalField(max_digits=14, decimal_places=10, **kw)


class FactLoan(models.Model):
    pk = CompositePrimaryKey("tenant", "loan_type", "loan_account_number")
    tenant = models.ForeignKey(Tenant, on_delete=models.DO_NOTHING, related_name="+")
    loan_type = models.TextField()
    loan_account_number = models.TextField()
    customer_id = models.TextField()
    customer_type = models.TextField()
    loan_status = models.TextField()  # ACTIVE | CLOSED (normalized from loan_status_code)
    loan_status_flag = models.TextField(null=True)  # COMMERCIAL only
    loan_product_type = models.TextField(null=True)  # COMMERCIAL only
    days_past_due = models.IntegerField()
    final_maturity_date = models.DateField()
    total_installment_count = models.IntegerField()
    outstanding_installment_count = models.IntegerField()
    paid_installment_count = models.IntegerField()
    first_payment_date = models.DateField()
    original_loan_amount = _money()
    outstanding_principal_balance = _money()
    nominal_interest_rate = _rate()
    total_interest_amount = _money()
    kkdf_rate = _rate()
    kkdf_amount = _money()
    bsmv_rate = _rate()
    bsmv_amount = _money()
    grace_period_months = models.IntegerField()
    installment_frequency = models.IntegerField()
    loan_start_date = models.DateField()
    loan_closing_date = models.DateField(null=True)
    internal_rating = models.IntegerField(null=True)
    external_rating = models.IntegerField(null=True)
    # COMMERCIAL only
    customer_region_code = models.TextField(null=True)
    sector_code = models.TextField(null=True)
    internal_credit_rating = models.SmallIntegerField(null=True)
    default_probability = _rate(null=True)
    risk_class = models.TextField(null=True)
    customer_segment = models.TextField(null=True)
    # RETAIL only
    insurance_included = models.BooleanField(null=True)
    customer_district_code = models.TextField(null=True)
    customer_province_code = models.TextField(null=True)
    batch_job_id = models.UUIDField()
    source_version = models.IntegerField()

    objects = TenantScopedManager()
    unscoped = models.Manager()

    class Meta:
        db_table = "dw_fact_loan"
        managed = False


class FactInstallment(models.Model):
    pk = CompositePrimaryKey("tenant", "loan_type", "loan_account_number", "installment_number")
    tenant = models.ForeignKey(Tenant, on_delete=models.DO_NOTHING, related_name="+")
    loan_type = models.TextField()
    loan_account_number = models.TextField()
    installment_number = models.IntegerField()
    actual_payment_date = models.DateField(null=True)
    scheduled_payment_date = models.DateField()
    installment_amount = _money()
    principal_component = _money()
    interest_component = _money()
    kkdf_component = _money()
    bsmv_component = _money()
    installment_status = models.TextField()  # OPEN | PAID
    remaining_principal = _money()
    remaining_interest = _money()
    remaining_kkdf = _money()
    remaining_bsmv = _money()

    objects = TenantScopedManager()
    unscoped = models.Manager()

    class Meta:
        db_table = "dw_fact_installment"
        managed = False


class FieldProfile(models.Model):
    pk = CompositePrimaryKey("tenant", "loan_type", "dataset", "field")
    tenant = models.ForeignKey(Tenant, on_delete=models.DO_NOTHING, related_name="+")
    loan_type = models.TextField()
    dataset = models.TextField()  # credit | payment
    field = models.TextField()
    kind = models.TextField()  # numeric | categorical | date | id
    row_count = models.BigIntegerField()
    null_count = models.BigIntegerField()
    null_pct = models.DecimalField(max_digits=7, decimal_places=4)
    min_value = models.TextField(null=True)
    max_value = models.TextField(null=True)
    avg_value = models.DecimalField(max_digits=40, decimal_places=10, null=True)
    stddev_pop = models.DecimalField(max_digits=40, decimal_places=10, null=True)
    unique_count = models.BigIntegerField(null=True)
    most_frequent = models.TextField(null=True)
    most_frequent_count = models.BigIntegerField(null=True)
    snapshot_version = models.IntegerField()
    computed_at = models.DateTimeField()
    extra = models.JSONField(default=dict)

    objects = TenantScopedManager()
    unscoped = models.Manager()

    class Meta:
        db_table = "dw_field_profile"
        managed = False
