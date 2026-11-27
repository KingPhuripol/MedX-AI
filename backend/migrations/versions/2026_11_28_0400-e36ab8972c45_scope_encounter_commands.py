"""Separate encounter opening and work action command IDs.

Revision ID: e36ab8972c45
Revises: 6b7342d1a9ce
"""

import sqlalchemy as sa
from alembic import op

revision = "e36ab8972c45"
down_revision = "6b7342d1a9ce"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("uq_encounter_actions_command", "encounter_actions", type_="unique")
    op.create_index(
        "uq_encounter_actions_open_command", "encounter_actions", ["encounter_id", "actor_id", "command_id"],
        unique=True, postgresql_where=sa.text("kind = 'encounter_opened' AND command_id IS NOT NULL"),
    )
    op.create_index(
        "uq_encounter_actions_work_command", "encounter_actions", ["encounter_id", "actor_id", "command_id"],
        unique=True, postgresql_where=sa.text("kind <> 'encounter_opened' AND command_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Restoring the combined scope fails if either namespace has reused a command ID from the other."""
    op.drop_index("uq_encounter_actions_work_command", table_name="encounter_actions")
    op.drop_index("uq_encounter_actions_open_command", table_name="encounter_actions")
    op.create_unique_constraint(
        "uq_encounter_actions_command", "encounter_actions", ["encounter_id", "actor_id", "command_id"],
    )
