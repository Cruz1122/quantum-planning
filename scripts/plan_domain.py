"""Validate the plan protocol and apply state transitions."""
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta
from graphlib import CycleError, TopologicalSorter
from pathlib import PurePosixPath
import plan_launch as launches
from plan_store import FINDING_KINDS, KEY, PlanError, now, require

from qp.types import (
    DISCIPLINES, any_case, JSON_KINDS, NULL_HINT, json_kind, kind_error, obj, items, string, choice, discipline,
    flag, enum_list,
)
from qp.ears import (
    EARS_KEYWORD, EARS_MARKER, EARS_LETTER, EARS_SHALL, EARS_INSIDE, EARS_WORD, EARS_RESPONSE, EARS_PATTERN, EARS,
    EARS_HINT, EARS_PATTERNS, SPEC_TEXT, SPEC_LIST, ears, requirements, distinct, spec_fields,
)
from qp.signals import (
    HARD, SOFT, signals, strategy,
)
from qp.paths import (
    project_path, within, overlaps, disjoint,
)
from qp.build import (
    NORMAL_TIERS, EFFORTS, TASK_ROLES, TASK_ID, MAX_ROUTE, MAX_SKIP, MAX_VERIFY_SECONDS, task_context,
    task_verify, checklist_items, build_tasks, parse_task, audit, init,
)
from qp.claims import (
    get_task, require_current_claim, claim_hint, running_task, set_coordinator, ensure_coordinator,
    require_coordinator, retire_claim, runnable_tasks, fresh_worker, suggested_worker, retry_with_worker,
    require_claim_coordinator, next_task,
)
from qp.claim_steps import (
    delegated_claim, explicit_record, worker_commands, claim_commands, claim_step, claim_recovery, claim_launch,
)
from qp.views import (
    MAX_PENDING, WORKER_HIDDEN, compact, progress_view, spec_view, plan_action, task_result, progress_result,
    pending_warnings, unmet, finding_view, task_view, drift_view, phase_state,
)
from qp.drift_state import (
    requirements_at, same_requirements, owed, approvable_drift, unrevised, upgrade_drifts, NON_DRIFT_ENDS,
    upgrade_markers, drifted, mark_drift, record_dependent_checks, dependent_checks, resume_drift,
)
from qp.drift import (
    REQUIREMENTS_VIEW, DESIGN_VIEW, DRIFT_TASK, drift_task, drift_request, drift_template, drift_actor, drift,
    drift_commands, to_drift,
)
from qp.evidence import (
    SETUP_FAILURE, task_revision, evidence_digest, evidence_template, rate, count, evidence_for, current_evidence,
    plan_requirement_revision, integration_text, repeated_completion, completing_launch,
)
from qp.execution import (
    ITEM_ID, prepare_edd, require_eval_baseline, check, mark_checked, complete,
)
from qp.findings import (
    FINDING_ID, MAX_FINDING_PATHS, MAX_FINDING_TEXT, invariants_to_preserve, add_finding, record_reason, note,
    finding_ids,
)
from qp.brief import (
    MAX_BRIEF_FINDINGS, task_brief, reset_checklist,
)
from qp.gates import (
    STATUSES, task_status, finalize, finalize_evidence, approve, promote,
)
from qp.revise import (
    PATCH_ONLY, task_patches, apply_patches, revise, unchanged_requirements, guard_replacement,
)
from qp.waves import (
    MAX_WAVES, MAX_PROBES, WAVE_MINUTES, wave_expired, wave_exhausted, unrecorded_probes, open_wave, USER_GATE,
    ESCALATE_HINT, wave_budget, active_wave, probe_wave, close_wave, converge,
)
