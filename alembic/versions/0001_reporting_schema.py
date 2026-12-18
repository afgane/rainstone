"""The reporting schema.

Revision ID: 0001
Revises:

The schema as first released. Its tables are explicit definitions, not built
from the current models, so later revisions can change them: every schema
change since needs its own revision.

Report-affecting writes advance a per-tenant marker through statement-level
triggers, so a write that bypasses the application still invalidates pinned
report snapshots.

The Galaxy server session row is a report fact too, but the collector rewrites
its last observation time every minute. Treating that heartbeat as a fact change
would mark every pinned report stale once a minute, so updates to it advance the
marker only when something other than `observed_at` changed.
"""

import sqlalchemy as sa

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# Each table names the query that resolves its changed rows to tenants. The
# transition table is always called `changed`. Every query joins `tenant`, so a
# tenant removal and its cascaded child deletes do not try to mark a tenant that
# no longer exists. Price changes affect every tenant, because catalogs are
# shared.
_DIRECT = "SELECT c.tenant_id FROM changed c JOIN tenant t ON t.id = c.tenant_id"

TENANT_SOURCES: dict[str, str] = {
    "tenant": "SELECT c.id AS tenant_id FROM changed c JOIN tenant t ON t.id = c.id",
    "owner": _DIRECT,
    "job": _DIRECT,
    "execution_attempt": (
        "SELECT j.tenant_id FROM changed c JOIN job j ON j.id = c.job_id "
        "JOIN tenant t ON t.id = j.tenant_id"
    ),
    "resource_lifetime": _DIRECT,
    "resource_segment": (
        "SELECT l.tenant_id FROM changed c "
        "JOIN resource_lifetime l ON l.id = c.lifetime_id "
        "JOIN tenant t ON t.id = l.tenant_id"
    ),
    "lifetime_attempt": (
        "SELECT l.tenant_id FROM changed c "
        "JOIN resource_lifetime l ON l.id = c.lifetime_id "
        "JOIN tenant t ON t.id = l.tenant_id"
    ),
    "invocation": _DIRECT,
    "invocation_job": (
        "SELECT i.tenant_id FROM changed c "
        "JOIN invocation i ON i.id = c.invocation_id "
        "JOIN tenant t ON t.id = i.tenant_id"
    ),
    "deployment_policy": _DIRECT,
    "price_version": "SELECT id AS tenant_id FROM tenant WHERE EXISTS (SELECT 1 FROM changed)",
}

OPERATIONS = (("insert", "INSERT", "NEW"), ("update", "UPDATE", "NEW"), ("delete", "DELETE", "OLD"))

SERVER_SESSION = "galaxy_server_session"
SERVER_FACT_COLUMNS = (
    "tenant_id", "provider", "resource_uid", "name", "project", "zone", "region",
    "machine_type", "purchase_model", "state", "descriptor_source", "session_key",
    "launch_at", "launch_source", "launch_unavailable_reason", "ended_at",
    "shape_conflict", "first_observed_at",
)
_CHANGED_SERVER_FACTS = (
    "SELECT c.tenant_id FROM changed c JOIN tenant t ON t.id = c.tenant_id "
    "LEFT JOIN previous p ON p.id = c.id "
    "WHERE p.id IS NULL OR "
    f"ROW({', '.join('p.' + name for name in SERVER_FACT_COLUMNS)}) IS DISTINCT FROM "
    f"ROW({', '.join('c.' + name for name in SERVER_FACT_COLUMNS)})"
)
SERVER_SESSION_TRIGGERS = (
    ("insert", "INSERT", "NEW TABLE AS changed", _DIRECT),
    ("update", "UPDATE", "OLD TABLE AS previous NEW TABLE AS changed", _CHANGED_SERVER_FACTS),
    ("delete", "DELETE", "OLD TABLE AS changed", _DIRECT),
)

FUNCTION = """
CREATE OR REPLACE FUNCTION rainstone_advance_report_generation()
RETURNS trigger AS $$
BEGIN
    EXECUTE format(
        'INSERT INTO report_generation (tenant_id, generation, updated_at) '
        'SELECT DISTINCT x.tenant_id, 1, now() FROM (%s) x '
        'WHERE x.tenant_id IS NOT NULL '
        'ON CONFLICT (tenant_id) DO UPDATE '
        '   SET generation = report_generation.generation + 1, updated_at = now()',
        TG_ARGV[0]);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql
"""


def _create_trigger(table: str, suffix: str, operation: str, transitions: str, source: str) -> None:
    name = f"rainstone_generation_{table}_{suffix}"
    quoted = source.replace("'", "''")
    op.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
    op.execute(f"""
        CREATE TRIGGER {name}
        AFTER {operation} ON {table}
        REFERENCING {transitions}
        FOR EACH STATEMENT
        EXECUTE FUNCTION rainstone_advance_report_generation('{quoted}')
    """)


def upgrade() -> None:
    _create_tables()
    op.execute(FUNCTION)
    for table, source in TENANT_SOURCES.items():
        for suffix, operation, transition in OPERATIONS:
            _create_trigger(table, suffix, operation, f"{transition} TABLE AS changed", source)
    for suffix, operation, transitions, source in SERVER_SESSION_TRIGGERS:
        _create_trigger(SERVER_SESSION, suffix, operation, transitions, source)


def downgrade() -> None:
    for table in [*TENANT_SOURCES, SERVER_SESSION]:
        for suffix, _, _ in OPERATIONS:
            op.execute(f"DROP TRIGGER IF EXISTS rainstone_generation_{table}_{suffix} ON {table}")
    op.execute("DROP FUNCTION IF EXISTS rainstone_advance_report_generation()")
    for table in reversed(TABLES):
        op.drop_table(table)
    op.execute("DROP TYPE IF EXISTS cost_quality")
    op.execute("DROP TYPE IF EXISTS capacity_relationship")


TABLES = (
    "catalog_version",
    "price_version",
    "tenant",
    "capability_report",
    "cost_revision",
    "deployment_policy",
    "galaxy_server_session",
    "guard_audit",
    "guard_control_status",
    "guard_notification",
    "ingestion_event",
    "ingestion_state",
    "installation_record",
    "observation_gap",
    "owner",
    "pending_attempt",
    "report_generation",
    "resource_lifetime",
    "source_binding",
    "invocation",
    "job",
    "resource_segment",
    "spend_guard",
    "execution_attempt",
    "guard_cancellation",
    "invocation_job",
    "job_metric",
    "job_state_event",
    "cost_line",
    "lifetime_attempt",
)


def _create_tables() -> None:
    op.create_table('catalog_version',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('catalog_id', sa.String(length=200), nullable=False),
    sa.Column('schema_version', sa.Integer(), nullable=False),
    sa.Column('artifact_digest', sa.String(length=64), nullable=False),
    sa.Column('signature_key_id', sa.String(length=200), nullable=True),
    sa.Column('source', sa.String(length=500), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('imported_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('signature_verified', sa.Boolean(), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('rate_count', sa.Integer(), nullable=False),
    sa.Column('provenance', sa.JSON(), nullable=False),
    sa.Column('coverage', sa.JSON(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('catalog_id')
    )
    op.create_table('price_version',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('catalog_id', sa.String(length=200), nullable=False),
    sa.Column('machine_type', sa.String(length=100), nullable=False),
    sa.Column('provider', sa.String(length=40), nullable=False),
    sa.Column('region', sa.String(length=100), nullable=False),
    sa.Column('purchase_model', sa.String(length=40), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('hourly_rate', sa.Numeric(precision=24, scale=12), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('effective_from', sa.DateTime(timezone=True), nullable=True),
    sa.Column('provenance', sa.JSON(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('catalog_id', 'machine_type', 'region', 'purchase_model')
    )
    op.create_table('tenant',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('slug', sa.String(length=80), nullable=False),
    sa.Column('display_name', sa.String(length=200), nullable=False),
    sa.Column('source_version', sa.String(length=100), nullable=True),
    sa.Column('base_url', sa.String(length=500), nullable=True),
    sa.Column('capabilities', sa.JSON(), nullable=False),
    sa.Column('synced_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('slug')
    )
    op.create_table('capability_report',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('context', sa.String(length=40), nullable=False),
    sa.Column('generated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('overall_status', sa.String(length=20), nullable=False),
    sa.Column('report', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'context')
    )
    op.create_table('cost_revision',
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('calculation_version', sa.String(length=100), nullable=False),
    sa.Column('input_digest', sa.String(length=64), nullable=False),
    sa.Column('facts_generation', sa.BigInteger(), nullable=False),
    sa.Column('reason', sa.String(length=200), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('tenant_id'),
    sa.UniqueConstraint('id')
    )
    op.create_table('deployment_policy',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('version', sa.String(length=100), nullable=False),
    sa.Column('effective_from', sa.DateTime(timezone=True), nullable=False),
    sa.Column('effective_to', sa.DateTime(timezone=True), nullable=True),
    sa.Column('baseline_resource_ids', sa.JSON(), nullable=False),
    sa.Column('assumptions', sa.JSON(), nullable=False),
    sa.Column('evidence', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'version')
    )
    op.create_table('galaxy_server_session',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('provider', sa.String(length=40), nullable=False),
    sa.Column('resource_uid', sa.String(length=300), nullable=False),
    sa.Column('name', sa.String(length=300), nullable=True),
    sa.Column('project', sa.String(length=200), nullable=True),
    sa.Column('zone', sa.String(length=100), nullable=True),
    sa.Column('region', sa.String(length=100), nullable=True),
    sa.Column('machine_type', sa.String(length=100), nullable=True),
    sa.Column('purchase_model', sa.String(length=40), nullable=True),
    sa.Column('state', sa.String(length=40), nullable=True),
    sa.Column('descriptor_source', sa.String(length=80), nullable=False),
    sa.Column('session_key', sa.String(length=400), nullable=True),
    sa.Column('launch_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('launch_source', sa.String(length=200), nullable=True),
    sa.Column('launch_unavailable_reason', sa.Text(), nullable=True),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('shape_conflict', sa.Text(), nullable=True),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('facts', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id')
    )
    op.create_table('guard_audit',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('actor', sa.String(length=200), nullable=False),
    sa.Column('action', sa.String(length=80), nullable=False),
    sa.Column('details', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_guard_audit_tenant_time', 'guard_audit', ['tenant_id', 'occurred_at'], unique=False)
    op.create_table('guard_control_status',
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('checked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('error', sa.String(length=200), nullable=True),
    sa.Column('retry_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('tenant_id')
    )
    op.create_table('guard_notification',
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('condition', sa.String(length=40), nullable=False),
    sa.Column('notification_id', sa.String(length=100), nullable=True),
    sa.Column('error', sa.String(length=200), nullable=True),
    sa.Column('retry_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('tenant_id', 'condition')
    )
    op.create_table('ingestion_event',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('source', sa.String(length=80), nullable=False),
    sa.Column('idempotency_key', sa.String(length=300), nullable=False),
    sa.Column('payload_digest', sa.String(length=64), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ingested_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'source', 'idempotency_key')
    )
    op.create_table('ingestion_state',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('source', sa.String(length=80), nullable=False),
    sa.Column('cursor', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=40), nullable=False),
    sa.Column('last_success_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_attempt_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('consecutive_failures', sa.Integer(), nullable=False),
    sa.Column('metrics', sa.JSON(), nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'source')
    )
    op.create_table('installation_record',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('installation_id', sa.String(length=200), nullable=False),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('details', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'installation_id')
    )
    op.create_table('observation_gap',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('source', sa.String(length=80), nullable=False),
    sa.Column('kind', sa.String(length=80), nullable=False),
    sa.Column('detected_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('gap_start', sa.DateTime(timezone=True), nullable=True),
    sa.Column('gap_end', sa.DateTime(timezone=True), nullable=True),
    sa.Column('recoverable', sa.Boolean(), nullable=False),
    sa.Column('detail', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('owner',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('source_id', sa.String(length=200), nullable=False),
    sa.Column('label', sa.String(length=200), nullable=False),
    sa.Column('configured_as', sa.String(length=320), nullable=True),
    sa.Column('is_admin', sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'source_id')
    )
    op.create_table('pending_attempt',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('source', sa.String(length=80), nullable=False),
    sa.Column('job_source_id', sa.String(length=200), nullable=False),
    sa.Column('source_attempt_id', sa.String(length=300), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('attempt', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'job_source_id', 'source_attempt_id')
    )
    op.create_index('ix_pending_attempt_tenant_job', 'pending_attempt', ['tenant_id', 'job_source_id'], unique=False)
    op.create_table('report_generation',
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('generation', sa.BigInteger(), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('tenant_id')
    )
    op.create_table('resource_lifetime',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('provider', sa.String(length=40), nullable=False),
    sa.Column('resource_key', sa.String(length=400), nullable=False),
    sa.Column('resource_uid', sa.String(length=300), nullable=False),
    sa.Column('project', sa.String(length=200), nullable=True),
    sa.Column('zone', sa.String(length=100), nullable=True),
    sa.Column('region', sa.String(length=100), nullable=True),
    sa.Column('machine_type', sa.String(length=100), nullable=True),
    sa.Column('purchase_model', sa.String(length=40), nullable=True),
    sa.Column('capacity_relationship', sa.Enum('existing', 'dedicated', 'elastic_shared', 'unknown', name='capacity_relationship'), nullable=False),
    sa.Column('observed_start', sa.DateTime(timezone=True), nullable=True),
    sa.Column('observed_end', sa.DateTime(timezone=True), nullable=True),
    sa.Column('timing_method', sa.String(length=200), nullable=True),
    sa.Column('requested_vcpu', sa.Numeric(precision=12, scale=6), nullable=True),
    sa.Column('requested_memory_mib', sa.Numeric(precision=18, scale=6), nullable=True),
    sa.Column('facts', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'provider', 'resource_key')
    )
    op.create_index('ix_resource_lifetime_tenant', 'resource_lifetime', ['tenant_id', 'observed_start'], unique=False)
    op.create_table('source_binding',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('instance_uuid', sa.UUID(), nullable=False),
    sa.Column('enrollment_uuid', sa.UUID(), nullable=False),
    sa.Column('source_kind', sa.String(length=40), nullable=False),
    sa.Column('source_endpoint', sa.String(length=300), nullable=True),
    sa.Column('source_fingerprint', sa.String(length=64), nullable=True),
    sa.Column('evidence', sa.JSON(), nullable=False),
    sa.Column('schema_fingerprint', sa.String(length=200), nullable=True),
    sa.Column('source_version', sa.String(length=100), nullable=True),
    sa.Column('descriptor', sa.JSON(), nullable=False),
    sa.Column('bound_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('enrolled_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('enrollment_uuid'),
    sa.UniqueConstraint('instance_uuid'),
    sa.UniqueConstraint('tenant_id')
    )
    op.create_table('invocation',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('owner_id', sa.UUID(), nullable=False),
    sa.Column('source_id', sa.String(length=200), nullable=False),
    sa.Column('workflow_id', sa.String(length=300), nullable=True),
    sa.Column('workflow_family_id', sa.String(length=300), nullable=True),
    sa.Column('parent_id', sa.UUID(), nullable=True),
    sa.Column('workflow_name', sa.String(length=300), nullable=False),
    sa.Column('workflow_version', sa.String(length=100), nullable=True),
    sa.Column('state', sa.String(length=40), nullable=False),
    sa.Column('membership_settled', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['owner.id'], ),
    sa.ForeignKeyConstraint(['parent_id'], ['invocation.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'source_id')
    )
    op.create_index('ix_invocation_workflow_identity', 'invocation', ['tenant_id', 'workflow_id', 'workflow_version'], unique=False)
    op.create_table('job',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('owner_id', sa.UUID(), nullable=False),
    sa.Column('source_id', sa.String(length=200), nullable=False),
    sa.Column('tool_id', sa.String(length=500), nullable=False),
    sa.Column('tool_version', sa.String(length=100), nullable=True),
    sa.Column('state', sa.String(length=40), nullable=False),
    sa.Column('exit_code', sa.Integer(), nullable=True),
    sa.Column('runner', sa.String(length=100), nullable=True),
    sa.Column('destination', sa.String(length=200), nullable=True),
    sa.Column('handler', sa.String(length=200), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('copied_from_source_id', sa.String(length=200), nullable=True),
    sa.Column('resource_hints', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['owner.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'source_id')
    )
    op.create_index('ix_job_tenant_owner_created', 'job', ['tenant_id', 'owner_id', 'created_at'], unique=False)
    op.create_index('ix_job_tenant_updated', 'job', ['tenant_id', 'updated_at'], unique=False)
    op.create_index('ix_job_tool_version', 'job', ['tenant_id', 'tool_id', 'tool_version'], unique=False)
    op.create_table('resource_segment',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('lifetime_id', sa.UUID(), nullable=False),
    sa.Column('source_segment_id', sa.String(length=300), nullable=False),
    sa.Column('observed_start', sa.DateTime(timezone=True), nullable=True),
    sa.Column('observed_end', sa.DateTime(timezone=True), nullable=True),
    sa.Column('timing_method', sa.String(length=200), nullable=True),
    sa.Column('facts', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['lifetime_id'], ['resource_lifetime.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('lifetime_id', 'source_segment_id')
    )
    op.create_table('spend_guard',
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('owner_id', sa.UUID(), nullable=False),
    sa.Column('enrollment', sa.String(length=100), nullable=True),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('amount', sa.Numeric(precision=24, scale=12), nullable=True),
    sa.Column('stop_jobs', sa.Boolean(), nullable=False),
    sa.Column('triggered_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('snapshot', sa.JSON(), nullable=False),
    sa.Column('page_url', sa.String(length=2000), nullable=True),
    sa.ForeignKeyConstraint(['owner_id'], ['owner.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('tenant_id')
    )
    op.create_table('execution_attempt',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('job_id', sa.UUID(), nullable=False),
    sa.Column('source_attempt_id', sa.String(length=300), nullable=False),
    sa.Column('parent_attempt_id', sa.UUID(), nullable=True),
    sa.Column('runner', sa.String(length=100), nullable=False),
    sa.Column('external_id', sa.String(length=500), nullable=True),
    sa.Column('outcome', sa.String(length=40), nullable=False),
    sa.Column('provider_outcome', sa.String(length=40), nullable=True),
    sa.Column('exit_code', sa.Integer(), nullable=True),
    sa.Column('task_index', sa.Integer(), nullable=True),
    sa.Column('attempt_ordinal', sa.Integer(), nullable=True),
    sa.Column('tool_started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('tool_finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('facts', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['job_id'], ['job.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['parent_attempt_id'], ['execution_attempt.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('job_id', 'source_attempt_id')
    )
    op.create_table('guard_cancellation',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('job_id', sa.UUID(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('galaxy_id', sa.String(length=100), nullable=False),
    sa.Column('external_id', sa.String(length=500), nullable=False),
    sa.Column('project', sa.String(length=200), nullable=False),
    sa.Column('location', sa.String(length=100), nullable=False),
    sa.Column('requested_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('retry_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('error', sa.String(length=200), nullable=True),
    sa.Column('evidence', sa.JSON(), nullable=False),
    sa.Column('cost_reconciled', sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(['job_id'], ['job.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenant.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'job_id', 'external_id')
    )
    op.create_table('invocation_job',
    sa.Column('invocation_id', sa.UUID(), nullable=False),
    sa.Column('job_id', sa.UUID(), nullable=False),
    sa.Column('step_key', sa.String(length=200), nullable=False),
    sa.Column('relationship', sa.String(length=40), nullable=False),
    sa.ForeignKeyConstraint(['invocation_id'], ['invocation.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['job_id'], ['job.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('invocation_id', 'job_id', 'step_key')
    )
    op.create_table('job_metric',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('job_id', sa.UUID(), nullable=False),
    sa.Column('plugin', sa.String(length=80), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('numeric_value', sa.Numeric(precision=30, scale=6), nullable=False),
    sa.ForeignKeyConstraint(['job_id'], ['job.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('job_id', 'plugin', 'name')
    )
    op.create_table('job_state_event',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('job_id', sa.UUID(), nullable=False),
    sa.Column('state', sa.String(length=40), nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['job_id'], ['job.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('job_id', 'state', 'occurred_at')
    )
    op.create_table('cost_line',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('job_id', sa.UUID(), nullable=False),
    sa.Column('lifetime_id', sa.UUID(), nullable=False),
    sa.Column('attempt_id', sa.UUID(), nullable=True),
    sa.Column('basis', sa.String(length=40), nullable=False),
    sa.Column('component', sa.String(length=80), nullable=False),
    sa.Column('amount', sa.Numeric(precision=24, scale=12), nullable=True),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('quality', sa.Enum('complete', 'approximate', 'partial', 'unpriced', 'in_progress', 'known_zero', name='cost_quality'), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('price_version_id', sa.UUID(), nullable=True),
    sa.Column('policy_id', sa.UUID(), nullable=True),
    sa.Column('details', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['attempt_id'], ['execution_attempt.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['job_id'], ['job.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['lifetime_id'], ['resource_lifetime.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['policy_id'], ['deployment_policy.id'], ),
    sa.ForeignKeyConstraint(['price_version_id'], ['price_version.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('lifetime_id', 'job_id', 'basis', 'component')
    )
    op.create_index('ix_cost_line_job_basis', 'cost_line', ['job_id', 'basis'], unique=False)
    op.create_table('lifetime_attempt',
    sa.Column('lifetime_id', sa.UUID(), nullable=False),
    sa.Column('attempt_id', sa.UUID(), nullable=False),
    sa.Column('task_index', sa.Integer(), nullable=True),
    sa.Column('attempt_ordinal', sa.Integer(), nullable=True),
    sa.Column('correlation', sa.String(length=80), nullable=False),
    sa.Column('facts', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['attempt_id'], ['execution_attempt.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['lifetime_id'], ['resource_lifetime.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('lifetime_id', 'attempt_id')
    )
