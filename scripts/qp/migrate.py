"""Read state stored by earlier CLI versions as the current shape. Every read-time data upgrade lives here.

Each function runs on every read until a write saves the plan in the current shape. dispatch calls upgrade at its
three reads of a stored plan: recovery (the error path), and in execute for resume (each listed plan) and for every
command on a selected plan.
Once stored plans are migrated once, this module and those three calls can be deleted in one step.
"""
import hashlib

from qp import claims
from qp import drift_state
from qp.store import now


def upgrade(plan, project):
    """Read state stored by an earlier version as the current shape; any write saves it that way."""
    return upgrade_approvals(upgrade_checks(upgrade_drifts(upgrade_launches(upgrade_policies(upgrade_claims(plan)),
                                                                            project))))


def upgrade_approvals(plan):
    """Give a gated plan stored before approvals kept a snapshot the requirements it last approved.

    Past the requirements phase the spec still holds them. In the requirements phase a hard drift kept the
    requirements and acceptance it reopened, which were the approved ones; without such a drift the snapshot is
    unknown, and the next approval starts one.
    """
    if not plan["signals"]["hard"] or "approved_requirements" in plan or plan["phase"] == "exploration":
        return plan
    if plan["phase"] != "requirements":
        plan["approved_requirements"] = drift_state.requirements_view(plan)
        return plan
    reopened = [change["requirements_at"] for change in plan["drifts"].values() if change.get("requirements_at")]
    if reopened:
        view = {**drift_state.requirements_view(plan), **reopened[0]}
        plan["approved_requirements"] = {field: value for field, value in view.items() if value is not None}
    return plan


def upgrade_claims(plan):
    """Give a claim stored before claims carried an execution record the inline record a claim gets now.

    Such a claim had no launch to track, so it reads as inline work its worker holds: the worker finishes it, or the
    coordinator stops it and releases it with orchestrate requeue, as for any inline claim. Its claim time is unknown,
    so it is the plan's last update. A plan without a coordinator gets the implicit one a claim registers now.
    """
    for task in plan["tasks"].values():
        if task["status"] == "in_progress" and "execution" not in task:
            task["execution"] = {"mode": "inline", "claimed_at": plan.get("updated_at") or now().isoformat()}
            claims.ensure_coordinator(plan, task["worker"])
    return plan


def upgrade_policies(plan):
    """Store defaults-fallback on a claim an earlier version stored as defaults, keeping the fallback only in the
    claim's resolution record."""
    for task in plan["tasks"].values():
        execution = task.get("execution", {})
        resolved = plan.get("delegation_records", {}).get(f"{task['id']}/implement/resolved", {})
        if execution.get("model_policy") == "defaults" and resolved.get("policy") == "defaults-fallback":
            execution["model_policy"] = "defaults-fallback"
    return plan


def upgrade_checks(plan):
    """Name the revise that listed a done task in dependent_checks, where an earlier version named the task itself."""
    for task_id, sources in plan.get("dependent_checks", {}).items():
        if task_id in sources:
            sources[:] = sorted({source for source in sources if source != task_id} | {drift_state.REVISE_ORIGIN})
    return plan


LEGACY_FIELDS = ("launches", "launch_id", "route", "failed_launches", "run_id", "deadline_at", "cancel_requested_at")


def upgrade_launches(plan, project):
    """Move claims stored before the launch ledger into it, the same way on every read until a write saves it.

    A legacy claim derived its launch ID as <worker>-l<launches>. Where two tasks derive the same ID, or one an
    issued ID already holds, neither keeps it: each gets a qualified ID derived from its task and attempt instead,
    so no native launch keyed by the shared ID can match another task's run.
    """
    legacy = [task for task in plan["tasks"].values() if "launches" not in task
              and any(field in task.get("execution", {}) for field in LEGACY_FIELDS)]
    derived = {}
    for task in legacy:
        execution = task["execution"]
        count = execution.get("launches", 0)
        if "launch_id" not in execution and count and execution.get("route", True) is not None:
            derived[task["id"]] = f"{task['worker']}-l{count}"
    issued = [launch["id"] for task in plan["tasks"].values() for launch in task.get("launches", [])]
    issued += [task["execution"]["launch_id"] for task in legacy if "launch_id" in task["execution"]]
    shared = {value for value in derived.values() if [*derived.values(), *issued].count(value) > 1}
    for task in legacy:
        execution = task["execution"]
        number = len(task.get("retired_workers", [])) + 1
        count = execution.pop("launches", 0)
        current_id = execution.pop("launch_id", None) or derived.get(task["id"])
        if current_id in shared:
            digest = hashlib.sha256(f"{task['worker']}|{task['id']}|{count}".encode()).hexdigest()[:16]
            current_id = f"{project}-{plan['key']}-{task['id']}-a{number}-l{count}-{digest}"
        route = execution.pop("route", False)
        run = {field: execution.pop(field) for field in ("run_id", "deadline_at", "cancel_requested_at")
               if field in execution}
        at = execution.get("claimed_at", now().isoformat())
        records = [{"id": failed, "worker": task["worker"], "candidate": None, "status": "failed", "at": at,
                    "failure": {"kind": "other", "candidate": None}} for failed in execution.pop("failed_launches", [])]
        head = None
        if route:
            # A legacy route listed its untried candidates, the launched one first.
            execution["candidates"] = route["candidates"]
            head = dict(route["candidates"][0])
        if route is not None and (current_id or run):
            status = "done" if task["status"] == "done" else "tracked" if "run_id" in run else "pending"
            current_id = current_id or f"{project}-{plan['key']}-{task['id']}-a{number}-l0-{run['run_id']}"
            # Its worker got a brief without a launch ID, so a completion may name none (see completing_launch).
            records.append({"id": current_id, "worker": task["worker"], "candidate": head, "status": status,
                            "at": at, "legacy": True, **run})
        task["launches"] = records
    return plan


def upgrade_drifts(plan):
    """Read a drift stored before drifts carried their change in the current rule.

    A gated plan approves every drift, as drift does now. A hard drift on a gated plan owes requirements that differ
    from a snapshot; the record kept none, so the requirements read now are the snapshot, and the plan returns to
    requirements without its design, as a fresh hard drift does. Whether the old record called itself revised does
    not matter: the old CLI accepted the unchanged requirements as that revision.
    """
    for change in plan["drifts"].values():
        if "revised" not in change:
            continue
        revised = change.pop("revised")
        change.update(gated=bool(plan["signals"]["hard"]), unrevised=[] if revised else ["change"])
        if change["gated"] and change["hard"]:
            change.update(unrevised=["requirements"], requirements_at=drift_state.requirements_at(plan))
            if plan["phase"] in {"design", "tasks", "ready", "validation"}:
                plan["phase"] = "requirements"
                plan["spec"].pop("design", None)
    return upgrade_markers(plan)


# The gotcha labels record_reason gives a claim that ended without a drift (requeue, block, release).
NON_DRIFT_ENDS = ("Requeued ", "Blocked: ", "Released: ")


def upgrade_markers(plan):
    """Give a task drifted before drifts left a revision marker on it the marker it would carry now.

    The round-6 CLI logged each drift but left nothing on the task, so its pre-drift evidence would complete it again.
    The revision is 1 plus the task's logged drifts. A drift that ended a claim left a retired worker that no requeue,
    block or release finding explains; such a task was claimed or done, and reads as reopened. Any other one was
    pending and reads as revised, so it records a red run.
    """
    for task in plan["tasks"].values():
        if "reopened" in task or "revised" in task:
            continue
        drifts = sum(entry["action"] == "drift" and entry["reason"].startswith(task["id"] + " ")
                     for entry in plan["log"])
        if not drifts:
            continue
        explained = sum(finding["task_id"] == task["id"] and finding["text"].startswith(NON_DRIFT_ENDS)
                        for finding in plan.get("findings", []))
        reason = "A drift recorded before this task carried its revision."
        marker = "reopened" if len(task.get("retired_workers", [])) > explained else "revised"
        task[marker] = {"revision": 1 + drifts, "reason": reason}
    return plan
