"""voice session encounter

voice_sessions.encounter_id: the patient's encounter when the session was created. Finalize stamps it
on the intake ClinicalText, so the Compiler (which reads one encounter only) puts the intake in the
same graph as that visit's vitals. Existing rows get the patient's current encounter.

Revision ID: 5c2e8a1f7b90
Revises: 9e6100aa4a98
Create Date: 2026-11-20 12:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '5c2e8a1f7b90'
down_revision: str | Sequence[str] | None = '9e6100aa4a98'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('voice_sessions', sa.Column(
        'encounter_id', sa.String(length=64), nullable=True,
        comment="The patient's encounter when the session was created; finalize stamps it on the intake."))
    op.execute("""
        UPDATE voice_sessions v SET encounter_id = p.encounter_id
        FROM patients p WHERE p.patient_id = v.patient_id
    """)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('voice_sessions', 'encounter_id')
