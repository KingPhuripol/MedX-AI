"""voice claimant and external speech flag

From the Codex review of the voice worker backend (DESIGN.md C7, S1-R33):
- patients.external_speech_ok: internal, not in the contract. A voice session is external_allowed
  only for a patient with this set (and MEDX_VOICE_EXTERNAL_SPEECH on, in dev or staging), because
  POST /patients marks every patient synthetic. Existing rows get false; the seed sets it on its
  role-play patient and `python -m medx_backend.admin allow-external-speech` on others;
- voice_sessions.worker_service_id: the service account that claimed the session. Every later worker
  write must come from it. Claimed rows are backfilled from their `voice_session_claimed` audit
  entry, which the claim wrote in the same transaction.

Revision ID: 9e6100aa4a98
Revises: 3b405de46d55
Create Date: 2026-11-18 23:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '9e6100aa4a98'
down_revision: str | Sequence[str] | None = '3b405de46d55'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_POLICY_COMMENT = (
    "Stored policy: external_allowed only for a synthetic patient with MEDX_VOICE_EXTERNAL_SPEECH in dev or "
    "staging. The saved ClinicalText can't be less strict."
)
NEW_POLICY_COMMENT = (
    "Stored policy: external_allowed only for a patient with external_speech_ok, with MEDX_VOICE_EXTERNAL_SPEECH "
    "in dev or staging. The saved ClinicalText can't be less strict."
)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('patients', sa.Column(
        'external_speech_ok', sa.Boolean(), server_default=sa.text('false'), nullable=False,
        comment="Internal, not in the contract. Voice sessions may use external speech services only for a patient "
        "with this set (seed role-play patients, `admin allow-external-speech`). `synthetic` doesn't allow it."))
    op.alter_column('voice_sessions', 'data_policy', existing_type=sa.String(length=32), existing_nullable=False,
                    comment=NEW_POLICY_COMMENT, existing_comment=OLD_POLICY_COMMENT)

    op.add_column('voice_sessions', sa.Column(
        'worker_service_id', sa.String(length=64), nullable=True,
        comment='The service account that claimed the session; every later worker write must come from it.'))
    op.create_foreign_key(op.f('fk_voice_sessions_worker_service_id_service_accounts'), 'voice_sessions',
                          'service_accounts', ['worker_service_id'], ['service_id'])
    op.execute("""
        UPDATE voice_sessions v SET worker_service_id = (
            SELECT a.actor_id FROM audit_log a
            WHERE a.action = 'voice_session_claimed' AND a.target_id = v.session_id
            ORDER BY a.id DESC LIMIT 1)
        WHERE v.generation > 0
    """)
    op.create_check_constraint(op.f('ck_voice_sessions_claim_has_service'), 'voice_sessions',
                               "(generation = 0) = (worker_service_id IS NULL)")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('ck_voice_sessions_claim_has_service'), 'voice_sessions', type_='check')
    op.drop_constraint(op.f('fk_voice_sessions_worker_service_id_service_accounts'), 'voice_sessions',
                       type_='foreignkey')
    op.drop_column('voice_sessions', 'worker_service_id')
    op.alter_column('voice_sessions', 'data_policy', existing_type=sa.String(length=32), existing_nullable=False,
                    comment=OLD_POLICY_COMMENT, existing_comment=NEW_POLICY_COMMENT)
    op.drop_column('patients', 'external_speech_ok')
