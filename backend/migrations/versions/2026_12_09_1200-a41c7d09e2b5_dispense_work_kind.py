"""Allow the pharmacist dispense work kind (S1-R49).

Revision ID: a41c7d09e2b5
Revises: e36ab8972c45
"""

from alembic import op

revision = "a41c7d09e2b5"
down_revision = "e36ab8972c45"
branch_labels = None
depends_on = None

_OLD = "kind IN ('intake','t1_review','doctor_consult','t2_review','pharmacy_review','order_revision')"
_NEW = "kind IN ('intake','t1_review','doctor_consult','t2_review','pharmacy_review','order_revision','dispense')"


def _replace(condition: str) -> None:
    op.drop_constraint(op.f("ck_work_items_known_kind"), "work_items", type_="check")
    op.create_check_constraint("known_kind", "work_items", condition)


def upgrade() -> None:
    _replace(_NEW)


def downgrade() -> None:
    """Fails while any dispense work item exists."""
    _replace(_OLD)
