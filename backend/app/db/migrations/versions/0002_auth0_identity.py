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


def upgrade() -> None:
    op.add_column("users", sa.Column("auth0_sub", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("picture_url", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("auth0_synced_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "users",
        sa.Column(
            "is_platform_admin", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )
    op.alter_column("users", "password_hash", existing_type=sa.Text(), nullable=True)

    # Background jobs record the member whose request created them. Workspace scoping already
    # prevents cross-tenant reads; this adds attribution that survives the originating request.
    op.add_column(
        "processing_jobs",
        sa.Column("requested_by_user_id", sa.UUID(), nullable=True),
    )
    op.create_foreign_key(
        "fk_processing_jobs_requested_by",
        "processing_jobs",
        "users",
        ["requested_by_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_jobs_requested_by", "processing_jobs", ["requested_by_user_id"])

    # One Auth0 identity, one local account. Partial so the (many) NULL rows do not collide.
    op.create_index(
        "uq_users_auth0_sub",
        "users",
        ["auth0_sub"],
        unique=True,
        postgresql_where=sa.text("auth0_sub IS NOT NULL"),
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
