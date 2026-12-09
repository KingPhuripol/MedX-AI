"""Who may do what (S1-R61). Every role and scope rule lives in this file.

There are two kinds of caller:
- **Staff** log in with a password and carry a role (nurse, doctor, pharmacist, admin).
- **Services** (the Voice Agent, the Case Graph Compiler/Executor) use a long-lived token and carry scopes.

An action lists the staff roles that may do it, and the scope a service needs for it, if any.
A staff token never counts as a service, and a service token never counts as staff.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from medx_contracts import MedicationListKind, SourceKind, StaffRole, TypeName

from . import models
from .errors import ApiError

Principal = models.User | models.ServiceAccount
"""Whoever made the request: a staff user or a service account."""


class ServiceKind(StrEnum):
    VOICE_AGENT = "voice_agent"
    CASE_GRAPH = "case_graph"


class Scope(StrEnum):
    ITEMS_VOICE = "items:voice"
    """Save voice_agent ClinicalText items (the intake conversation), only through a session's finalize."""
    VOICE_SESSIONS = "voice_sessions:write"
    """Read, claim and run voice sessions through their lifecycle and report usage (/internal/voice/sessions/...)."""
    GRAPHS_WRITE = "graphs:write"
    """Write graphs, node runs and outputs. No endpoint yet (S1-R65)."""


KIND_SCOPES: dict[ServiceKind, frozenset[Scope]] = {
    ServiceKind.VOICE_AGENT: frozenset({Scope.ITEMS_VOICE, Scope.VOICE_SESSIONS}),
    ServiceKind.CASE_GRAPH: frozenset({Scope.GRAPHS_WRITE}),
}
"""The scopes each kind of service may be given. The admin CLI refuses others."""


class Action(StrEnum):
    READ_PATIENT = "read_patient"
    """Patients, timelines, graphs, Snapshots, checkpoints, confirmations and the queue."""
    CREATE_PATIENT = "create_patient"
    COMPLETE_ENCOUNTER = "complete_encounter"
    REFER_TO_DEPARTMENT = "refer_to_department"
    HOLD_PRESCRIPTION = "hold_prescription"
    RECORD_PHARMACY_REVIEW = "record_pharmacy_review"
    CALL_PATIENT = "call_patient"
    """Record a call to the patient about a signed prescription."""
    HAND_OVER_MEDICATION = "hand_over_medication"
    """Record the double-check and the handover of dispensed medicine."""
    RETRY_WORK_ITEM = "retry_work_item"
    ADD_STAFF_ENTRY = "add_item:staff_entry"
    IMPORT_ITEM = "add_item:import"
    """Dataset and synthetic items, which keep their own available_at."""
    ADD_VOICE_ITEM = "add_item:voice_agent"
    RECORD_ALLERGY_HISTORY = "record_allergy_history"
    RECORD_HOME_MEDICATION_REVIEW = "record_home_medication_review"
    RECORD_DIAGNOSIS = "record_diagnosis"
    """A staff_entry EncounterDiagnosis: the doctor's diagnosis for one encounter."""
    ENTER_NEW_ORDER = "enter_new_order"
    """A staff_entry MedicationList with list_kind new_order."""
    UPLOAD_FILE = "upload_file"
    DECIDE_CHECKPOINT = "decide_checkpoint"
    """Also needs the caller's role to be the checkpoint's reviewer_role (see check_reviewer)."""
    REGENERATE = "regenerate"
    USE_VOICE_SESSION = "use_voice_session"
    """Start a voice session, find it again and get its join token."""
    READ_EVENTS = "read_events"
    READ_STAFF = "read_staff"
    """Staff names and roles (GET /staff), to show who acted on a record."""
    READ_AUDIT = "read_audit"
    """The audit log (GET /internal/audit)."""
    READ_VOICE_USAGE = "read_voice_usage"
    """The voice usage log and its totals (GET /internal/voice/usage)."""
    READ_VOICE_WORK = "read_voice_work"
    """The Voice Agent worker's token-free view of a session (GET /internal/voice/sessions/{id})."""
    CLAIM_VOICE_SESSION = "claim_voice_session"
    """Take the lease on an active session (POST /internal/voice/sessions/{id}/claim)."""
    RUN_VOICE_SESSION = "run_voice_session"
    """With the claim's generation: extracting, fail and finalize (POST /internal/voice/sessions/{id}/...).
    Finalize also needs `add_item:voice_agent` for the ClinicalText it saves."""


@dataclass(frozen=True)
class Rule:
    roles: frozenset[StaffRole]
    scope: Scope | None = None


ALL_STAFF = frozenset(StaffRole)
CLINICAL = frozenset({StaffRole.NURSE, StaffRole.DOCTOR, StaffRole.PHARMACIST})

RULES: dict[Action, Rule] = {
    Action.READ_PATIENT: Rule(ALL_STAFF),
    Action.CREATE_PATIENT: Rule(frozenset({StaffRole.NURSE, StaffRole.DOCTOR, StaffRole.ADMIN})),
    Action.COMPLETE_ENCOUNTER: Rule(frozenset({StaffRole.DOCTOR})),
    Action.REFER_TO_DEPARTMENT: Rule(frozenset({StaffRole.NURSE})),
    Action.HOLD_PRESCRIPTION: Rule(frozenset({StaffRole.PHARMACIST})),
    Action.RECORD_PHARMACY_REVIEW: Rule(frozenset({StaffRole.PHARMACIST})),
    # A second dispensing pharmacist is out of scope: any pharmacist may call and hand over.
    Action.CALL_PATIENT: Rule(frozenset({StaffRole.PHARMACIST})),
    Action.HAND_OVER_MEDICATION: Rule(frozenset({StaffRole.PHARMACIST})),
    Action.RETRY_WORK_ITEM: Rule(ALL_STAFF),
    Action.ADD_STAFF_ENTRY: Rule(ALL_STAFF),
    Action.IMPORT_ITEM: Rule(frozenset({StaffRole.ADMIN})),
    Action.ADD_VOICE_ITEM: Rule(frozenset(), Scope.ITEMS_VOICE),
    Action.RECORD_ALLERGY_HISTORY: Rule(CLINICAL),
    Action.RECORD_HOME_MEDICATION_REVIEW: Rule(CLINICAL),
    Action.RECORD_DIAGNOSIS: Rule(frozenset({StaffRole.DOCTOR})),
    Action.ENTER_NEW_ORDER: Rule(frozenset({StaffRole.DOCTOR})),
    Action.UPLOAD_FILE: Rule(ALL_STAFF),
    # Admins run the system; clinical decisions are for clinical staff (AGENTS.md rule 4).
    Action.DECIDE_CHECKPOINT: Rule(CLINICAL),
    Action.REGENERATE: Rule(ALL_STAFF),
    Action.USE_VOICE_SESSION: Rule(ALL_STAFF),
    Action.READ_EVENTS: Rule(ALL_STAFF),
    Action.READ_STAFF: Rule(ALL_STAFF),
    Action.READ_AUDIT: Rule(frozenset({StaffRole.ADMIN})),
    Action.READ_VOICE_USAGE: Rule(frozenset({StaffRole.ADMIN})),
    Action.READ_VOICE_WORK: Rule(frozenset(), Scope.VOICE_SESSIONS),
    Action.CLAIM_VOICE_SESSION: Rule(frozenset(), Scope.VOICE_SESSIONS),
    Action.RUN_VOICE_SESSION: Rule(frozenset(), Scope.VOICE_SESSIONS),
}

VOICE_ITEM_TYPES = frozenset({TypeName.CLINICAL_TEXT})
"""What the Voice Agent may post: the intake conversation as ClinicalText."""


def allowed(principal: Principal, action: Action) -> bool:
    rule = RULES[action]
    if isinstance(principal, models.ServiceAccount):
        return rule.scope is not None and rule.scope in (principal.scopes or [])
    return principal.role in rule.roles


def check(principal: Principal, action: Action, detail: str | None = None) -> None:
    """Raise 403 unless the principal may do the action."""
    if allowed(principal, action):
        return
    rule = RULES[action]
    if detail is None:
        if isinstance(principal, models.ServiceAccount):
            detail = f"service {principal.name!r} can't do {action}"
            detail += f" (needs scope {rule.scope})" if rule.scope else " (staff only)"
        else:
            who = ", ".join(sorted(rule.roles)) or "a service account"
            detail = f"role {principal.role!r} can't do {action} (needs {who})"
    raise ApiError(403, detail, "forbidden")


def item_action(item: Any) -> Action:
    """The action that posting this data item needs, decided by its source."""
    kind = item.source.kind
    if kind is SourceKind.HUMAN_CHECKPOINT:
        raise ApiError(422, "human_checkpoint items are only created by a checkpoint decision", "bad_source")
    if kind is SourceKind.STAFF_ENTRY:
        return Action.ADD_STAFF_ENTRY
    if kind is SourceKind.VOICE_AGENT:
        return Action.ADD_VOICE_ITEM
    return Action.IMPORT_ITEM


def check_item(principal: Principal, item: Any) -> None:
    """Whether the principal may post this item (the "caller's permissions" in the contract)."""
    action = item_action(item)
    if action is Action.ADD_STAFF_ENTRY:
        check(principal, action)
        if item.data_type == TypeName.ALLERGY_HISTORY:
            check(principal, Action.RECORD_ALLERGY_HISTORY)
        if item.data_type == TypeName.HOME_MEDICATION_REVIEW:
            check(principal, Action.RECORD_HOME_MEDICATION_REVIEW)
        if item.data_type == TypeName.ENCOUNTER_DIAGNOSIS:
            check(principal, Action.RECORD_DIAGNOSIS, "only a doctor can record a diagnosis")
        if item.data_type == TypeName.MEDICATION_LIST and item.list_kind is MedicationListKind.NEW_ORDER:
            check(principal, Action.ENTER_NEW_ORDER, "only a doctor can enter new orders")
    elif action is Action.ADD_VOICE_ITEM:
        check(principal, action, "only the Voice Agent service can add voice_agent items")
        if item.data_type not in VOICE_ITEM_TYPES:
            raise ApiError(403, f"the Voice Agent can only add {', '.join(sorted(VOICE_ITEM_TYPES))} items", "forbidden")
    else:
        check(principal, action, f"only an admin can add {item.source.kind} items; staff add staff_entry items")


def check_reviewer(user: models.User, reviewer_role: StaffRole) -> None:
    """A checkpoint is decided by clinical staff in its reviewer role, and no one else."""
    check(user, Action.DECIDE_CHECKPOINT)
    if user.role != reviewer_role:
        raise ApiError(403, f"this checkpoint is for the {reviewer_role}, not the {user.role}", "wrong_reviewer")
