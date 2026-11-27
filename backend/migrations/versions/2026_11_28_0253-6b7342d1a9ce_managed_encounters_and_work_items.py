"""managed encounters and work items

Revision ID: 6b7342d1a9ce
Revises: 5c2e8a1f7b90
Create Date: 2026-11-28 02:53:30.061254

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "6b7342d1a9ce"
down_revision: str | Sequence[str] | None = "5c2e8a1f7b90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "encounters",
        sa.Column("encounter_id", sa.String(length=64), nullable=False),
        sa.Column("patient_id", sa.String(length=64), nullable=False),
        sa.Column("opened_by", sa.String(length=64), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "retired_at IS NULL OR retired_at >= opened_at", name=op.f("ck_encounters_retirement_after_opening")
        ),
        sa.CheckConstraint("revision > 0", name=op.f("ck_encounters_positive_revision")),
        sa.ForeignKeyConstraint(["opened_by"], ["users.user_id"], name=op.f("fk_encounters_opened_by_users")),
        sa.ForeignKeyConstraint(
            ["patient_id"], ["patients.patient_id"], name=op.f("fk_encounters_patient_id_patients")
        ),
        sa.PrimaryKeyConstraint("encounter_id", name=op.f("pk_encounters")),
    )
    op.create_index("ix_encounters_patient_opened", "encounters", ["patient_id", "opened_at"], unique=False)
    op.create_index(
        "uq_encounters_current_patient",
        "encounters",
        ["patient_id"],
        unique=True,
        postgresql_where=sa.text("retired_at IS NULL"),
    )
    op.create_table(
        "work_items",
        sa.Column("work_item_id", sa.String(length=64), nullable=False),
        sa.Column("encounter_id", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("owner_role", sa.String(length=32), nullable=False),
        sa.Column("assignee_id", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("blocked_reason", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("compile_job_id", sa.BigInteger(), nullable=True),
        sa.Column("graph_id", sa.String(length=128), nullable=True),
        sa.Column("checkpoint_node_id", sa.String(length=128), nullable=True),
        sa.Column("order_item_id", sa.String(length=128), nullable=True),
        sa.Column("trigger_seq", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "kind <> 'order_revision' OR order_item_id IS NOT NULL", name=op.f("ck_work_items_revision_has_order")
        ),
        sa.CheckConstraint(
            "kind IN ('intake','t1_review','doctor_consult','t2_review','pharmacy_review','order_revision')",
            name=op.f("ck_work_items_known_kind"),
        ),
        sa.CheckConstraint(
            "owner_role IN ('nurse','doctor','pharmacist','admin')", name=op.f("ck_work_items_known_role")
        ),
        sa.CheckConstraint(
            "status <> 'blocked' OR (blocked_reason IS NOT NULL AND btrim(blocked_reason) <> '')",
            name=op.f("ck_work_items_blocked_has_reason"),
        ),
        sa.CheckConstraint(
            "status IN ('open','blocked','completed','superseded')", name=op.f("ck_work_items_known_status")
        ),
        sa.CheckConstraint(
            "checkpoint_node_id IS NULL OR graph_id IS NOT NULL", name=op.f("ck_work_items_checkpoint_has_graph")
        ),
        sa.CheckConstraint("revision > 0", name=op.f("ck_work_items_positive_revision")),
        sa.ForeignKeyConstraint(["assignee_id"], ["users.user_id"], name=op.f("fk_work_items_assignee_id_users")),
        sa.ForeignKeyConstraint(
            ["compile_job_id"], ["compile_jobs.id"], name=op.f("fk_work_items_compile_job_id_compile_jobs")
        ),
        sa.ForeignKeyConstraint(
            ["encounter_id"], ["encounters.encounter_id"], name=op.f("fk_work_items_encounter_id_encounters")
        ),
        sa.ForeignKeyConstraint(
            ["graph_id", "checkpoint_node_id"],
            ["node_runs.graph_id", "node_runs.node_id"],
            name=op.f("fk_work_items_graph_id_node_runs"),
        ),
        sa.ForeignKeyConstraint(["graph_id"], ["graphs.graph_id"], name=op.f("fk_work_items_graph_id_graphs")),
        sa.ForeignKeyConstraint(
            ["order_item_id"], ["data_items.item_id"], name=op.f("fk_work_items_order_item_id_data_items")
        ),
        sa.PrimaryKeyConstraint("work_item_id", name=op.f("pk_work_items")),
    )
    op.create_index("ix_work_items_encounter_updated", "work_items", ["encounter_id", "updated_at"], unique=False)
    op.create_index(
        "ix_work_items_role_status", "work_items", ["owner_role", "status", "assignee_id", "updated_at"], unique=False
    )
    op.create_index(
        "uq_work_items_active_order_revision",
        "work_items",
        ["order_item_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'order_revision' AND status IN ('open','blocked')"),
    )
    op.create_index(
        "uq_work_items_active_slot",
        "work_items",
        ["encounter_id", "kind"],
        unique=True,
        postgresql_where=sa.text("kind <> 'order_revision' AND status IN ('open','blocked')"),
    )
    op.create_table(
        "encounter_actions",
        sa.Column("action_id", sa.String(length=64), nullable=False),
        sa.Column("encounter_id", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.String(length=64), nullable=False),
        sa.Column("command_id", sa.String(length=128), nullable=True),
        sa.Column("request_hash", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("work_item_id", sa.String(length=64), nullable=True),
        sa.Column("graph_id", sa.String(length=128), nullable=True),
        sa.Column("checkpoint_node_id", sa.String(length=128), nullable=True),
        sa.Column("order_item_id", sa.String(length=128), nullable=True),
        sa.Column("replacement_item_id", sa.String(length=128), nullable=True),
        sa.Column("related_action_id", sa.String(length=64), nullable=True),
        sa.Column("confirmation_item_id", sa.String(length=128), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "receipt", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.CheckConstraint(
            "(command_id IS NULL) = (request_hash IS NULL)", name=op.f("ck_encounter_actions_command_has_digest")
        ),
        sa.CheckConstraint(
            "checkpoint_node_id IS NULL OR graph_id IS NOT NULL", name=op.f("ck_encounter_actions_checkpoint_has_graph")
        ),
        sa.CheckConstraint(
            "replacement_item_id IS NULL OR related_action_id IS NOT NULL",
            name=op.f("ck_encounter_actions_replacement_has_hold"),
        ),
        sa.ForeignKeyConstraint(["actor_id"], ["users.user_id"], name=op.f("fk_encounter_actions_actor_id_users")),
        sa.ForeignKeyConstraint(
            ["confirmation_item_id"],
            ["checkpoint_decisions.confirmation_item_id"],
            name=op.f("fk_encounter_actions_confirmation_item_id_checkpoint_decisions"),
        ),
        sa.ForeignKeyConstraint(
            ["encounter_id"], ["encounters.encounter_id"], name=op.f("fk_encounter_actions_encounter_id_encounters")
        ),
        sa.ForeignKeyConstraint(
            ["graph_id", "checkpoint_node_id"],
            ["node_runs.graph_id", "node_runs.node_id"],
            name=op.f("fk_encounter_actions_graph_id_node_runs"),
        ),
        sa.ForeignKeyConstraint(["graph_id"], ["graphs.graph_id"], name=op.f("fk_encounter_actions_graph_id_graphs")),
        sa.ForeignKeyConstraint(
            ["order_item_id"], ["data_items.item_id"], name=op.f("fk_encounter_actions_order_item_id_data_items")
        ),
        sa.ForeignKeyConstraint(
            ["related_action_id"],
            ["encounter_actions.action_id"],
            name=op.f("fk_encounter_actions_related_action_id_encounter_actions"),
        ),
        sa.ForeignKeyConstraint(
            ["replacement_item_id"],
            ["data_items.item_id"],
            name=op.f("fk_encounter_actions_replacement_item_id_data_items"),
        ),
        sa.ForeignKeyConstraint(
            ["work_item_id"], ["work_items.work_item_id"], name=op.f("fk_encounter_actions_work_item_id_work_items")
        ),
        sa.PrimaryKeyConstraint("action_id", name=op.f("pk_encounter_actions")),
        sa.UniqueConstraint("confirmation_item_id", name=op.f("uq_encounter_actions_confirmation_item_id")),
        sa.UniqueConstraint("encounter_id", "actor_id", "command_id", name="uq_encounter_actions_command"),
    )
    op.create_index(
        "ix_encounter_actions_encounter_created", "encounter_actions", ["encounter_id", "created_at"], unique=False
    )
    op.create_index(
        "uq_encounter_actions_hold_replacement",
        "encounter_actions",
        ["related_action_id"],
        unique=True,
        postgresql_where=sa.text("replacement_item_id IS NOT NULL"),
    )
    op.add_column("compile_jobs", sa.Column("managed_encounter_id", sa.String(length=64), nullable=True))
    op.add_column("compile_jobs", sa.Column("run_number", sa.Integer(), server_default=sa.text("1"), nullable=False))
    op.drop_constraint(op.f("uq_compile_jobs_trigger_stage"), "compile_jobs", type_="unique")
    op.create_index(
        "uq_compile_jobs_trigger_stage",
        "compile_jobs",
        ["trigger_item_id", "stage"],
        unique=True,
        postgresql_where=sa.text("managed_encounter_id IS NULL"),
    )
    op.create_index(
        "ix_compile_jobs_managed_encounter",
        "compile_jobs",
        ["managed_encounter_id", "stage", "trigger_seq", "run_number"],
        unique=False,
    )
    op.create_index(
        "uq_compile_jobs_managed_run",
        "compile_jobs",
        ["trigger_item_id", "stage", "managed_encounter_id", "run_number"],
        unique=True,
        postgresql_where=sa.text("managed_encounter_id IS NOT NULL"),
    )
    op.create_foreign_key(
        op.f("fk_compile_jobs_managed_encounter_id_encounters"),
        "compile_jobs",
        "encounters",
        ["managed_encounter_id"],
        ["encounter_id"],
    )
    op.create_check_constraint(
        op.f("ck_compile_jobs_positive_run_number"),
        "compile_jobs",
        "run_number > 0",
    )
    op.create_check_constraint(
        op.f("ck_compile_jobs_managed_encounter_matches"),
        "compile_jobs",
        "managed_encounter_id IS NULL OR managed_encounter_id IS NOT DISTINCT FROM encounter_id",
    )
    op.execute(
        "CREATE TRIGGER encounter_actions_append_only BEFORE UPDATE OR DELETE ON encounter_actions "
        "FOR EACH ROW EXECUTE FUNCTION medx_append_only()"
    )


def downgrade() -> None:
    """Dev rollback. Repeated managed runs can violate the restored legacy unique constraint."""
    op.drop_constraint(op.f("ck_compile_jobs_managed_encounter_matches"), "compile_jobs", type_="check")
    op.drop_constraint(op.f("ck_compile_jobs_positive_run_number"), "compile_jobs", type_="check")
    op.drop_constraint(op.f("fk_compile_jobs_managed_encounter_id_encounters"), "compile_jobs", type_="foreignkey")
    op.drop_index(
        "uq_compile_jobs_managed_run",
        table_name="compile_jobs",
        postgresql_where=sa.text("managed_encounter_id IS NOT NULL"),
    )
    op.drop_index("ix_compile_jobs_managed_encounter", table_name="compile_jobs")
    op.drop_index(
        "uq_compile_jobs_trigger_stage",
        table_name="compile_jobs",
        postgresql_where=sa.text("managed_encounter_id IS NULL"),
    )
    op.create_unique_constraint(
        op.f("uq_compile_jobs_trigger_stage"),
        "compile_jobs",
        ["trigger_item_id", "stage"],
        postgresql_nulls_not_distinct=False,
    )
    op.drop_column("compile_jobs", "run_number")
    op.drop_column("compile_jobs", "managed_encounter_id")
    op.drop_index(
        "uq_encounter_actions_hold_replacement",
        table_name="encounter_actions",
        postgresql_where=sa.text("replacement_item_id IS NOT NULL"),
    )
    op.drop_index("ix_encounter_actions_encounter_created", table_name="encounter_actions")
    op.drop_table("encounter_actions")
    op.drop_index(
        "uq_work_items_active_slot",
        table_name="work_items",
        postgresql_where=sa.text("kind <> 'order_revision' AND status IN ('open','blocked')"),
    )
    op.drop_index(
        "uq_work_items_active_order_revision",
        table_name="work_items",
        postgresql_where=sa.text("kind = 'order_revision' AND status IN ('open','blocked')"),
    )
    op.drop_index("ix_work_items_role_status", table_name="work_items")
    op.drop_index("ix_work_items_encounter_updated", table_name="work_items")
    op.drop_table("work_items")
    op.drop_index(
        "uq_encounters_current_patient", table_name="encounters", postgresql_where=sa.text("retired_at IS NULL")
    )
    op.drop_index("ix_encounters_patient_opened", table_name="encounters")
    op.drop_table("encounters")
