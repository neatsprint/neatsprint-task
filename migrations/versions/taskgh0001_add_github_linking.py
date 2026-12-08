"""GitHub webhook linking: repository mappings and item links (P2-T12).

Revision ID: taskgh0001
Revises: b7c1d2e3f4a5
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "taskgh0001"
down_revision = "b7c1d2e3f4a5"
branch_labels = None
depends_on = None

POLICY = (
    "(nullif(current_setting('app.tenant_id', true), '') IS NULL OR "
    "tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)"
)

TABLES = ("github_repositories", "item_links")


def upgrade() -> None:
    op.create_table(
        "github_repositories",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository", sa.String(length=200), nullable=False),
        sa.Column("webhook_secret_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("webhook_secret_nonce", sa.LargeBinary(), nullable=False),
        sa.Column("auto_done_on_merge", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_github_repositories"),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name="fk_github_repositories_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "tenant_id", "repository", name="uq_github_repositories_tenant_repo"
        ),
    )
    op.create_index(
        "ix_github_repositories_tenant_id", "github_repositories", ["tenant_id"]
    )
    op.create_index(
        "ix_github_repositories_project", "github_repositories", ["project_id"]
    )

    op.create_table(
        "item_links",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("item_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("url", sa.String(length=512), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("author", sa.String(length=120), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_item_links"),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["backlog_items.id"],
            name="fk_item_links_item_id_backlog_items",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "item_id", "kind", "external_id", name="uq_item_links_item_kind_external"
        ),
        sa.CheckConstraint("kind IN ('COMMIT','PR')", name="kind"),
        sa.CheckConstraint("state IN ('COMMIT','OPEN','MERGED','CLOSED')", name="state"),
    )
    op.create_index("ix_item_links_tenant_id", "item_links", ["tenant_id"])
    op.create_index("ix_item_links_item", "item_links", ["item_id", "created_at"])

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING ({POLICY}) WITH CHECK ({POLICY})"
        )


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_item_links_item", table_name="item_links")
    op.drop_index("ix_item_links_tenant_id", table_name="item_links")
    op.drop_table("item_links")
    op.drop_index("ix_github_repositories_project", table_name="github_repositories")
    op.drop_index("ix_github_repositories_tenant_id", table_name="github_repositories")
    op.drop_table("github_repositories")
