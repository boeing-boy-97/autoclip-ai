"""Auth0 identity columns on `users`.

Revision ID: 0002_auth0_identity
Revises: 0001_baseline
Create Date: 2026-11-29

The application keeps its own `users` table as the source of truth for authorization — every
foreign key in the schema (projects, clips, jobs, workspace membership) points at `users.id`. Auth0
becomes the *identity provider*: it proves who a person is, and this table records which local
account that person owns.

Design notes, each of which is enforced below:

* **`auth0_sub` is unique and nullable.** Nullable because every user that predates the
  integration (and every account created while `AUTH_MODE=local`) has no Auth0 identity, and the
  migration must not invent one. Unique because one Auth0 identity must never map to two accounts —
  that is the duplicate-account bug this column exists to prevent.
* **`password_hash` becomes nullable.** Accounts that authenticate through Auth0 never store a
  password here. The column stays so existing local accounts keep working unchanged.
* **No password is ever written for an Auth0 user.** That is enforced in the service layer, not by
  a constraint, because the column cannot express "null only when auth0_sub is set" without
  breaking the case of an Auth0 user who later sets a local password for an API client.
* **`auth0_synced_at`** records when the profile was last reconciled with the provider, so a
  support engineer can tell a stale cached name from a user-edited one.

Downgrade removes exactly what this revision added and restores `password_hash NOT NULL` only if
no NULL rows exist — refusing loudly rather than failing halfway through with a constraint error.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_auth0_identity"
down_revision: str | None = "0001_baseline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _inbound_fks(conn, table: str) -> list[tuple[str, str, str]]:  # noqa: ANN001
    """Every foreign key that points *at* `table`: (child table, constraint name, definition).

    A table rebuild drops these along with the table, so they are collected first and recreated
    afterwards. Reading them from the catalogue — rather than listing them by hand — is what keeps
    this migration correct when a later revision adds another reference.
    """
    return [
        (row[0], row[1], row[2])
        for row in conn.execute(
            sa.text(
                """
                SELECT conrelid::regclass::text AS tbl, conname, pg_get_constraintdef(oid) AS def
                FROM pg_constraint
                WHERE contype = 'f' AND confrelid = to_regclass(:table)
                ORDER BY conname
                """
            ),
            {"table": table},
        ).all()
    ]


def _recreate(conn, fks: list[tuple[str, str, str]]) -> None:  # noqa: ANN001
    for table, name, definition in fks:
        conn.execute(sa.text(f'ALTER TABLE {table} ADD CONSTRAINT "{name}" {definition}'))


def upgrade() -> None:
    """Add the identity-provider columns and the job-attribution column.

    Two constraints shape how this is written.

    1. **Column order is part of the schema.** `ops/scripts/verify_migrations.sh` diffs
       `pg_dump --schema-only` produced by this migration against `docs/database/schema.sql`, and
       PostgreSQL always appends new columns at the *end* of a table. `ADD COLUMN ... AFTER` is not
       supported, so a column that belongs before `created_at` can only be placed correctly by
       rebuilding the table. The alternative — accepting a different column order — makes the drift
       check fail forever, and a permanently-red check is worse than no check. `users` is small and
       this runs inside the migration's transaction, so the rebuild is cheap and atomic.
    2. **The foreign key name must match.** Alembic would emit
       `processing_jobs_requested_by_user_id_fkey`; the reference DDL relies on PostgreSQL's
       generated `fk_processing_jobs_requested_by`. The constraint is therefore named explicitly.

    `password_hash` is relaxed to nullable *before* the rebuild so the copied rows carry the same
    shape they will have afterwards.
    """
    conn = op.get_bind()

    # -- users: nullable password, then rebuild to place the provider columns correctly ----------
    op.alter_column("users", "password_hash", existing_type=sa.Text(), nullable=True)

    op.execute(
        """
        CREATE TABLE users_new (
            id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            email             citext NOT NULL UNIQUE,
            password_hash     text,
            display_name      text NOT NULL,
            status            user_status NOT NULL DEFAULT 'active',
            email_verified_at timestamptz,
            locale            text NOT NULL DEFAULT 'en',
            last_login_at     timestamptz,
            auth0_sub         text,
            picture_url       text,
            auth0_synced_at   timestamptz,
            is_platform_admin boolean NOT NULL DEFAULT false,
            created_at        timestamptz NOT NULL DEFAULT now(),
            updated_at        timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        INSERT INTO users_new (
            id, email, password_hash, display_name, status, email_verified_at, locale,
            last_login_at, created_at, updated_at
        )
        SELECT
            id, email, password_hash, display_name, status, email_verified_at, locale,
            last_login_at, created_at, updated_at
        FROM users
        """
    )
    users_fks = _inbound_fks(conn, "users")
    for table, name, _definition in users_fks:
        conn.execute(sa.text(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"'))
    op.drop_table("users")
    op.execute("ALTER TABLE users_new RENAME TO users")
    # Constraint names are *not* renamed with the table: PostgreSQL would leave `users_new_pkey`
    # and `users_new_email_key` behind, and schema.sql (correctly) names them after the table.
    op.execute("ALTER TABLE users RENAME CONSTRAINT users_new_pkey TO users_pkey")
    op.execute("ALTER TABLE users RENAME CONSTRAINT users_new_email_key TO users_email_key")
    # The BEFORE UPDATE trigger lived on the dropped table, so it must be recreated or the
    # migrated schema silently loses `updated_at` maintenance.
    op.execute(
        """
        CREATE TRIGGER trg_users_updated
        BEFORE UPDATE ON users
        FOR EACH ROW EXECUTE FUNCTION set_updated_at()
        """
    )
    _recreate(conn, users_fks)

    # `password_hash` can now be NULL, but only for accounts that never set a password.
    op.create_index(
        "uq_users_auth0_sub",
        "users",
        ["auth0_sub"],
        unique=True,
        postgresql_where=sa.text("auth0_sub IS NOT NULL"),
    )

    # -- processing_jobs: attribution ------------------------------------------------------
    # Same column-order constraint as `users`: the reference DDL declares
    # `requested_by_user_id` after `clip_id`, and PostgreSQL can only append. The table is
    # rebuilt with its dependent objects (indexes, CHECK, UNIQUE constraint, triggers) carried
    # over explicitly, because dropping the table drops all of them.
    op.execute(
        """
        CREATE TABLE processing_jobs_new (
            id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            workspace_id       uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            project_id         uuid REFERENCES projects(id) ON DELETE CASCADE,
            clip_id            uuid REFERENCES clips(id) ON DELETE CASCADE,
            requested_by_user_id uuid,
            stage              text NOT NULL,
            queue              text NOT NULL,
            task_name          text NOT NULL,
            celery_task_id     text UNIQUE,
            status             job_status NOT NULL DEFAULT 'PENDING',
            progress           smallint CHECK (progress BETWEEN 0 AND 100),
            progress_note      text,
            input_fingerprint  text,
            attempts           smallint NOT NULL DEFAULT 0,
            max_attempts       smallint NOT NULL DEFAULT 3,
            timeout_seconds    integer,
            heartbeat_at       timestamptz,
            next_retry_at      timestamptz,
            error_code         text,
            error_detail       text,
            trace_id           text,
            started_at         timestamptz,
            finished_at        timestamptz,
            created_at         timestamptz NOT NULL DEFAULT now(),
            updated_at         timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        INSERT INTO processing_jobs_new (
            id, workspace_id, project_id, clip_id, stage, queue, task_name, celery_task_id,
            status, progress, progress_note, input_fingerprint, attempts, max_attempts,
            timeout_seconds, heartbeat_at, next_retry_at, error_code, error_detail, trace_id,
            started_at, finished_at, created_at, updated_at
        )
        SELECT
            id, workspace_id, project_id, clip_id, stage, queue, task_name, celery_task_id,
            status, progress, progress_note, input_fingerprint, attempts, max_attempts,
            timeout_seconds, heartbeat_at, next_retry_at, error_code, error_detail, trace_id,
            started_at, finished_at, created_at, updated_at
        FROM processing_jobs
        """
    )
    # `clips.current_version_id` is DEFERRABLE INITIALLY DEFERRED and references clip_versions, not
    # this table, so nothing that points *at* processing_jobs survives a drop; the two FKs below
    # point outward and are recreated inside the new table definition above.
    jobs_fks = _inbound_fks(conn, "processing_jobs")
    for table, name, _definition in jobs_fks:
        conn.execute(sa.text(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"'))
    op.drop_table("processing_jobs")
    op.execute("ALTER TABLE processing_jobs_new RENAME TO processing_jobs")
    _recreate(conn, jobs_fks)
    op.execute(
        "ALTER TABLE processing_jobs RENAME CONSTRAINT processing_jobs_new_pkey "
        "TO processing_jobs_pkey"
    )
    # The outward FKs declared inline in the CREATE above were auto-named after the temporary
    # table, so they are renamed back to the convention schema.sql uses.
    for column in ("workspace_id", "project_id", "clip_id"):
        op.execute(
            f"ALTER TABLE processing_jobs RENAME CONSTRAINT "
            f"processing_jobs_new_{column}_fkey TO processing_jobs_{column}_fkey"
        )
    op.execute(
        "ALTER TABLE processing_jobs RENAME CONSTRAINT processing_jobs_new_progress_check "
        "TO processing_jobs_progress_check"
    )
    op.execute(
        "ALTER TABLE processing_jobs RENAME CONSTRAINT processing_jobs_new_celery_task_id_key "
        "TO processing_jobs_celery_task_id_key"
    )
    op.execute(
        """
        ALTER TABLE processing_jobs ADD CONSTRAINT fk_processing_jobs_requested_by
        FOREIGN KEY (requested_by_user_id) REFERENCES users(id) ON DELETE SET NULL
        """
    )
    op.execute("CREATE INDEX ix_jobs_project ON processing_jobs(project_id, created_at DESC)")
    op.execute("CREATE INDEX ix_jobs_status ON processing_jobs(status, next_retry_at)")
    op.execute(
        "CREATE UNIQUE INDEX ux_jobs_idempotent ON processing_jobs"
        "(project_id, stage, input_fingerprint) "
        "WHERE input_fingerprint IS NOT NULL "
        "AND status IN ('PENDING','RUNNING','RETRYING','SUCCEEDED')"
    )
    op.execute(
        "CREATE INDEX ix_jobs_heartbeat ON processing_jobs(status, heartbeat_at) "
        "WHERE status = 'RUNNING'"
    )
    op.execute("CREATE INDEX ix_jobs_requested_by ON processing_jobs(requested_by_user_id)")
    op.execute(
        """
        CREATE TRIGGER trg_processing_jobs_updated
        BEFORE UPDATE ON processing_jobs
        FOR EACH ROW EXECUTE FUNCTION set_updated_at()
        """
    )


def downgrade() -> None:
    conn = op.get_bind()
    # Restoring NOT NULL would fail on any Auth0-only account. Say so instead of half-migrating.
    orphans = conn.execute(
        sa.text("SELECT count(*) FROM users WHERE password_hash IS NULL")
    ).scalar_one()
    if orphans:
        raise RuntimeError(
            f"cannot downgrade 0002_auth0_identity: {orphans} user row(s) have no password "
            "(they were created through Auth0). Delete them or set a password first."
        )

    op.drop_index("ix_jobs_requested_by", table_name="processing_jobs")
    op.drop_constraint("fk_processing_jobs_requested_by", "processing_jobs", type_="foreignkey")
    op.drop_column("processing_jobs", "requested_by_user_id")

    op.drop_index("uq_users_auth0_sub", table_name="users")
    op.alter_column("users", "password_hash", existing_type=sa.Text(), nullable=False)
    op.drop_column("users", "is_platform_admin")
    op.drop_column("users", "auth0_synced_at")
    op.drop_column("users", "picture_url")
    op.drop_column("users", "auth0_sub")
