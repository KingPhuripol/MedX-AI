"""voice worker backend

What the Voice Agent worker needs from the backend (DESIGN.md C7, S1-R33):
- voice_sessions.data_policy: the stored policy, local_only unless the patient is synthetic and
  MEDX_VOICE_EXTERNAL_SPEECH is on in dev or staging. Existing rows become local_only;
- voice_sessions.speaker_identity: the creator's LiveKit identity, backfilled as speaker-<session_id>;
- voice_sessions.generation, worker_id, claimed_at: the worker's claim and its fence;
- voice_sessions.extracting_deadline: existing extracting rows get now() + 10 minutes, so the sweep
  closes them instead of leaving them open forever;
- voice_outbox: LiveKit dispatch and room deletion owed per session, written in the session's
  transaction and sent by the runtime's voice loop.

Revision ID: 3b405de46d55
Revises: cff53b218e69
Create Date: 2026-11-18 21:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '3b405de46d55'
down_revision: str | Sequence[str] | None = 'cff53b218e69'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('voice_sessions', sa.Column(
        'data_policy', sa.String(length=32), server_default=sa.text("'local_only'"), nullable=False,
        comment="Stored policy: external_allowed only for a synthetic patient with MEDX_VOICE_EXTERNAL_SPEECH in dev "
        "or staging. The saved ClinicalText can't be less strict."))
    op.add_column('voice_sessions', sa.Column(
        'speaker_identity', sa.String(length=128), nullable=True,
        comment="The LiveKit identity of the creator's token, the only one that may publish audio."))
    op.execute("UPDATE voice_sessions SET speaker_identity = 'speaker-' || session_id")
    op.alter_column('voice_sessions', 'speaker_identity', nullable=False)
    op.add_column('voice_sessions', sa.Column(
        'generation', sa.Integer(), server_default=sa.text('0'), nullable=False,
        comment='0 until a worker claims the session; then the fence every worker write must carry.'))
    op.add_column('voice_sessions', sa.Column('worker_id', sa.String(length=128), nullable=True,
                                              comment='The worker holding the claim.'))
    op.add_column('voice_sessions', sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('voice_sessions', sa.Column(
        'extracting_deadline', sa.DateTime(timezone=True), nullable=True,
        comment='Set on entering extracting; the sweep fails the session after it (extracting_timeout).'))
    op.execute("UPDATE voice_sessions SET extracting_deadline = now() + interval '10 minutes' "
               "WHERE status = 'extracting'")
    op.create_check_constraint(op.f('ck_voice_sessions_known_policy'), 'voice_sessions',
                               "data_policy IN ('local_only', 'external_allowed')")
    op.create_check_constraint(op.f('ck_voice_sessions_extracting_has_deadline'), 'voice_sessions',
                               "status <> 'extracting' OR extracting_deadline IS NOT NULL")
    op.create_check_constraint(op.f('ck_voice_sessions_claim_has_worker'), 'voice_sessions',
                               "(generation = 0) = (worker_id IS NULL)")
    op.create_index('ix_voice_sessions_open', 'voice_sessions', ['status'], unique=False,
                    postgresql_where=sa.text("status IN ('active', 'extracting')"))

    op.create_table('voice_outbox',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False, comment='dispatch or delete_room.'),
    sa.Column('session_id', sa.String(length=64), nullable=False),
    sa.Column('room', sa.String(length=128), nullable=False),
    sa.Column('request_id', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False, comment='pending, sent, skipped or failed.'),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('not_before', sa.DateTime(timezone=True), nullable=True,
              comment='Set when the loop claims the row (a short lease) and after a failure (backoff).'),
    sa.Column('error', sa.Text(), nullable=True, comment='Last failure: a status code or exception type only.'),
    sa.Column('dispatch_id', sa.String(length=128), nullable=True, comment="LiveKit's id for the dispatch."),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("kind IN ('dispatch', 'delete_room')", name=op.f('ck_voice_outbox_known_kind')),
    sa.CheckConstraint("status IN ('pending', 'sent', 'skipped', 'failed')", name=op.f('ck_voice_outbox_known_status')),
    sa.ForeignKeyConstraint(['session_id'], ['voice_sessions.session_id'],
                            name=op.f('fk_voice_outbox_session_id_voice_sessions')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_voice_outbox')),
    sa.UniqueConstraint('request_id', name=op.f('uq_voice_outbox_request_id')),
    sa.UniqueConstraint('session_id', 'kind', name='uq_voice_outbox_session_kind'),
    )
    op.create_index('ix_voice_outbox_pending', 'voice_outbox', ['id'], unique=False,
                    postgresql_where=sa.text("status = 'pending'"))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_voice_outbox_pending', table_name='voice_outbox', postgresql_where=sa.text("status = 'pending'"))
    op.drop_table('voice_outbox')
    op.drop_index('ix_voice_sessions_open', table_name='voice_sessions',
                  postgresql_where=sa.text("status IN ('active', 'extracting')"))
    op.drop_constraint(op.f('ck_voice_sessions_claim_has_worker'), 'voice_sessions', type_='check')
    op.drop_constraint(op.f('ck_voice_sessions_extracting_has_deadline'), 'voice_sessions', type_='check')
    op.drop_constraint(op.f('ck_voice_sessions_known_policy'), 'voice_sessions', type_='check')
    for column in ('extracting_deadline', 'claimed_at', 'worker_id', 'generation', 'speaker_identity', 'data_policy'):
        op.drop_column('voice_sessions', column)
