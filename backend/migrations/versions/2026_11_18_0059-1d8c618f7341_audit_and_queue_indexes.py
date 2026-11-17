"""audit and queue indexes

Indexes for the hot read paths (S2-R47):
- audit_log (patient_id, id) and (actor_id, id) for GET /internal/audit, newest first by id. The first
  replaces the single-column patient_id index;
- graphs (patient_id, created_at) for a patient's graphs in order and the newest graph in the queue.
  It replaces the single-column patient_id index;
- a partial index on node_runs for checkpoints waiting for a reviewer (the queue, GET /checkpoints).

Revision ID: 1d8c618f7341
Revises: 1d8f62e92536
Create Date: 2026-11-18 00:59:21.254836

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '1d8c618f7341'
down_revision: str | Sequence[str] | None = '1d8f62e92536'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_index(op.f('ix_audit_log_patient_id'), table_name='audit_log')
    op.create_index('ix_audit_log_actor_id_id', 'audit_log', ['actor_id', 'id'], unique=False)
    op.create_index('ix_audit_log_patient_id_id', 'audit_log', ['patient_id', 'id'], unique=False)
    op.drop_index(op.f('ix_graphs_patient_id'), table_name='graphs')
    op.create_index('ix_graphs_patient_created', 'graphs', ['patient_id', 'created_at'], unique=False)
    op.create_index('ix_node_runs_waiting', 'node_runs', ['graph_id'], unique=False, postgresql_where=sa.text("status = 'waiting_confirmation'"))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_node_runs_waiting', table_name='node_runs', postgresql_where=sa.text("status = 'waiting_confirmation'"))
    op.drop_index('ix_graphs_patient_created', table_name='graphs')
    op.create_index(op.f('ix_graphs_patient_id'), 'graphs', ['patient_id'], unique=False)
    op.drop_index('ix_audit_log_patient_id_id', table_name='audit_log')
    op.drop_index('ix_audit_log_actor_id_id', table_name='audit_log')
    op.create_index(op.f('ix_audit_log_patient_id'), 'audit_log', ['patient_id'], unique=False)
