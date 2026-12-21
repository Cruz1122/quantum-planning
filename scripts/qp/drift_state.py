from qp import brief
from qp import evidence

def requirements_at(plan):
    return {field: plan["spec"].get(field) for field in ("requirements", "acceptance")}


def same_requirements(left, right):
    """Whether two requirement snapshots say the same: order and repeats change nothing."""
    right = right or {}
    return all(set(left.get(field) or []) == set(right.get(field) or []) for field in ("requirements", "acceptance"))


def owed(plan, change):
    """What a drift still owes before its task can resume: "change" until a spec or task change is recorded, and
    "requirements" while the spec's requirements and acceptance still equal the ones the hard drift reopened."""
    return [section for section in change["unrevised"]
            if section != "requirements" or same_requirements(requirements_at(plan), change.get("requirements_at"))]


def approvable_drift(plan, task_id):
    """A gated drift that owes nothing waits only for the user's approval."""
    change = plan["drifts"].get(task_id)
    return bool(change and change["gated"] and not owed(plan, change))


def unrevised(plan, section):
    """The open drifts that still owe section."""
    return [task_id for task_id, change in plan["drifts"].items() if section in owed(plan, change)]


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
            change.update(unrevised=["requirements"], requirements_at=requirements_at(plan))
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


def drifted(task):
    """A drift changed the task: reopened once it was done before, revised otherwise."""
    return "reopened" in task or "revised" in task


def mark_drift(task, reason, was_done, discarded, baseline=None):
    """Raise the task's revision. A task done before, or already reopened, reads as reopened and keeps a digest of
    each evidence body and EDD baseline a drift discarded; any other reads as revised and must record a red run."""
    revision = evidence.task_revision(task) + 1
    if was_done or "reopened" in task:
        digests = list(task.get("reopened", {}).get("discarded", []))
        for body in (discarded, baseline):
            if body is not None:
                digests.append(evidence.evidence_digest(body))
        task.pop("revised", None)
        task["reopened"] = {"revision": revision, "reason": reason, **({"discarded": digests} if digests else {})}
    else:
        task["revised"] = {"revision": revision, "reason": reason}


def record_dependent_checks(plan, task, dependents):
    """Keep the done and running dependents of a drifted task until each is drifted or acknowledged; return those of
    this drift. A drifted task is redone, so it no longer needs a check of its own."""
    checks = plan.setdefault("dependent_checks", {})
    checks.pop(task["id"], None)
    started = [tid for tid in dependents if plan["tasks"][tid]["status"] in {"done", "in_progress"}]
    for tid in started:
        checks[tid] = sorted(set(checks.get(tid, [])) | {task["id"]})
    if not checks:
        plan.pop("dependent_checks")
    return started


def record_revised_checks(plan):
    """List every done task for a check after a revise changed approved requirements. Such a check names the task
    itself as its source: the change came from the spec, not from another task's drift."""
    checks = plan.setdefault("dependent_checks", {})
    for task in plan["tasks"].values():
        if task["status"] == "done":
            checks[task["id"]] = sorted(set(checks.get(task["id"], [])) | {task["id"]})
    if not checks:
        plan.pop("dependent_checks")


def dependent_checks(plan):
    """The tasks still to check against a change, for every plan result while any remain."""
    checks = []
    for tid, sources in sorted(plan.get("dependent_checks", {}).items()):
        status = plan["tasks"][tid]["status"]
        state = "done" if status == "done" else "started"
        drifts = [source for source in sources if source != tid]
        causes = ([f"{', '.join(drifts)} drifted"] if drifts else []) + \
                 (["revise changed the approved requirements"] if tid in sources else [])
        checks.append({"id": tid, "status": status, "drifted": sources,
                       "check": f"{tid} was {state} before {' and '.join(causes)}. Check it against that change: "
                                f"drift {tid} if the change breaks it, or send revise with acknowledge [{tid}] and "
                                "reason once it holds."})
    return checks


def resume_drift(plan, task):
    del plan["drifts"][task["id"]]
    task["status"] = "pending"
    task.pop("reason", None)
    brief.reset_checklist(task)
