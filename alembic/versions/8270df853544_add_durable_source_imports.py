"""Persist local uploads and source chunk results; enqueue unfinished legacy imports."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "8270df853544"
down_revision = "1a31e22aaf6e"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("source_type", "sources", type_="check")
    op.create_check_constraint("source_type", "sources", "type IN ('feishu_doc', 'pasted_text', 'local_file')")
    op.add_column("sources", sa.Column("file_info", JSONB()))
    op.add_column("sources", sa.Column("upload_payload", sa.LargeBinary()))
    op.create_table(
        "source_chunk_checkpoints",
        sa.Column("source_id", UUID(as_uuid=True), sa.ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("source_version", sa.Integer, primary_key=True),
        sa.Column("chunk_index", sa.Integer, primary_key=True),
        sa.Column("chunk_sha256", sa.String(64), primary_key=True),
        sa.Column("job_kind", sa.String(32), primary_key=True),
        sa.Column("result", JSONB, nullable=False),
    )
    op.execute("""
        INSERT INTO workflow_tasks (id, workspace_id, kind, target_id, status, stage, trace_id, payload,
                                    attempt_count, max_attempts, available_at, is_deleted, created_at, updated_at)
        SELECT gen_random_uuid(), workspace_id, 'source_processing', job_id, 'queued', 'queued',
               gen_random_uuid()::text, jsonb_build_object('actor_id', imported_by_id), 0, 3, now(), false, now(), now()
        FROM (
            SELECT DISTINCT ON (j.target_id) j.id AS job_id, j.workspace_id, j.status, s.imported_by_id
            FROM jobs j JOIN sources s ON s.id = j.target_id AND s.workspace_id = j.workspace_id
            WHERE j.type = 'source_processing' AND NOT j.is_deleted AND NOT s.is_deleted
              AND s.status IN ('pending', 'fetching', 'parsing', 'extracting')
            ORDER BY j.target_id, j.created_at DESC, j.id DESC
        ) latest WHERE status IN ('pending', 'running')
        ON CONFLICT (kind, target_id) DO NOTHING
    """)


def downgrade():
    op.execute("DELETE FROM workflow_tasks WHERE kind = 'source_processing'")
    op.execute("UPDATE sources SET type = 'pasted_text' WHERE type = 'local_file'")
    op.drop_table("source_chunk_checkpoints")
    op.drop_column("sources", "upload_payload")
    op.drop_column("sources", "file_info")
    op.drop_constraint("source_type", "sources", type_="check")
    op.create_check_constraint("source_type", "sources", "type IN ('feishu_doc', 'pasted_text')")
