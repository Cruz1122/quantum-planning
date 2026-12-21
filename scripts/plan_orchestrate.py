"""Track the execution coordinator and report the current task frontier."""
from datetime import datetime, timedelta

import plan_domain
import plan_launch as launches
from plan_delegate import models_state
from plan_domain import (
    approvable_drift, audit, choice, claim_step, compact, dependent_checks, drift_template, flag, get_task, phase_state,
    plan_action,
    progress_view, record_reason, require, require_coordinator, retire_claim, runnable_tasks, running_task,
    set_coordinator, string, suggested_worker, unrecorded_probes, unrevised,
)
from plan_store import now

# Lists a coordinator acts on next; mutation results include only the nonempty ones.
ACTION_LISTS = ("runnable", "overdue", "unconfirmed", "inherited", "cancellation_pending", "blocked_ids")


def execution_status(plan):
    active = []
    timestamp = now()
    inherited_workers = (plan.get("orchestration") or {}).get("inherited_workers", {})
    for task in plan["tasks"].values():
        if task["status"] != "in_progress":
            continue
        execution = task.get("execution", {})
        # The candidate pool stays out of status; the launch ID is what a coordinator matches a native launch by.
        entry = {"id": task["id"], "worker": task["worker"], **launches.claim_view(task)}
        if inherited_workers.get(task["id"]) == task["worker"]:
            entry["inherited"] = True
        if not execution:
            entry["legacy_claim"] = True
        elif execution["mode"] == "delegated" and "run_id" not in entry:
            entry["launch_pending"] = True
        if deadline := entry.get("deadline_at"):
            entry["overdue"] = datetime.fromisoformat(deadline) <= timestamp
        active.append(entry)

    pending = [entry["id"] for entry in active if entry.get("cancel_requested_at")]
    inherited = [entry["id"] for entry in active if entry.get("inherited")]
    actionable = [entry for entry in active if not entry.get("cancel_requested_at") and not entry.get("inherited")]
    overdue = [entry["id"] for entry in actionable if entry.get("overdue")]
    # A claim with no route left is released before anything else is dispatched, so it is listed first.
    exhausted = [entry["id"] for entry in actionable if entry.get("routes_exhausted")]
    unconfirmed = exhausted + [entry["id"] for entry in actionable if entry["id"] not in exhausted
                               and (entry.get("launch_pending") or entry.get("legacy_claim"))]
    runnable = []
    if plan["phase"] == "ready":
        claimed = [task for task in plan["tasks"].values() if task["status"] == "in_progress"]
        runnable = [task["id"] for task in runnable_tasks(plan, claimed, parallel=True)]
        if runnable:
            state = "dispatch"
        elif overdue:
            state = "worker_deadline"
        elif unconfirmed:
            state = "launch_unconfirmed"
        else:
            state = "waiting_for_worker" if active else "blocked"
    else:
        state = phase_state(plan)["state"]
    plan_next, blocked = plan_action(plan)
    if exhausted:
        next_action = "reconcile_launch"
    elif runnable:
        next_action = "dispatch"
    elif inherited:
        next_action = "reconcile_takeover"
    elif overdue:
        next_action = "recover_overdue"
    elif unconfirmed:
        # A fresh launch is tracked by its ID; a legacy claim without a launch can only be released.
        first = next(entry for entry in actionable if entry["id"] == unconfirmed[0])
        next_action = "track_launch" if first.get("launch_pending") else "reconcile_launch"
    elif plan["phase"] != "ready" and any(entry.get("mode") == "inline" for entry in actionable):
        # An inline claim is finished before an approval; a tracked worker keeps running and is awaited below.
        next_action = "reconcile_phase"
    elif plan_next in {"revise_blocked", "revise_spec"}:
        next_action = plan_next
    elif any(entry.get("mode") == "inline" for entry in actionable):
        next_action = "resume_inline"
    elif pending:
        next_action = "cancellation_pending"
    elif actionable:
        # Workers run within their deadlines and nothing else can start: their events, not a cancellation, move on.
        next_action = "await_event"
    else:
        # Every approval, a drift's included, waits until no claim runs, so the user approves a settled plan.
        next_action = plan_next
    return {"state": state, "next_action": next_action, "coordinator": plan.get("orchestration"),
            "runnable": runnable, "active": active, "overdue": overdue, "unconfirmed": unconfirmed,
            "inherited": inherited, "cancellation_pending": pending, "progress": compact(plan),
            **({"blocked_ids": blocked} if blocked else {}),
            **({"dependent_checks": checks} if (checks := dependent_checks(plan)) else {}),
            **({"await": await_details(actionable)} if next_action == "await_event" else {})}


def await_details(actionable):
    """The soonest worker deadline and how to wait for it, for every result whose next_action is await_event."""
    deadline = min((entry["deadline_at"] for entry in actionable if "deadline_at" in entry), default=None)
    hint = "End the turn: each tracked worker's completion event wakes you. Then handle that event."
    if deadline:
        hint += f" If no event arrives by {deadline}, orchestrate names recover_overdue."
    return {"deadline_at": deadline, "hint": hint}


def next_request(plan, action):
    """The request that performs next_action, with null for each value the caller supplies, or None for a wait."""
    tasks = list(plan["tasks"].values())
    owner = plan.get("orchestration") or {}
    claim_owner = {} if not owner or owner.get("implicit") else {"coordinator": owner["id"]}

    def request(command, **fields):
        return {"command": command, "request": {"key": plan["key"], **fields}}

    def task_where(condition):
        return next(task for task in tasks if condition(task))

    def claim_request(task_id, status_action, **fields):
        task = plan["tasks"][task_id]
        run = launches.run_of(task)
        return request("orchestrate", action=status_action, coordinator=owner["id"], task_id=task_id,
                       worker=task["worker"], **({"run_id": run} if run else {}), **fields)

    def requeue(task_id):
        # The live launch, when one remains, names the attempt this requeue ends.
        live = launches.current_id(plan["tasks"][task_id])
        return claim_request(task_id, "requeue", **({"launch_id": live} if live else {}), stopped=None, reason=None)

    wave = plan["waves"][-1] if plan["waves"] and "decision" not in plan["waves"][-1] else None
    if action == "dispatch":
        claimed = [task for task in tasks if task["status"] == "in_progress"]
        if not claim_owner:
            # Execution starts by registering its one coordinator; with claims running, only their implicit owner can.
            return request("orchestrate", action="start", coordinator=owner["id"] if owner and claimed else None)
        task = runnable_tasks(plan, claimed, parallel=True)[0]
        if launches.ended_with_route(task):
            # The attempt that ended still had a route, so the task is offered to a worker again. The coordinator
            # fills capabilities from this turn's orchestrator_capabilities; the CLI never guesses them.
            return request("next", task_id=task["id"], delegated=True, capabilities=None, parallel=True,
                           **claim_owner)
        return request("next", task_id=task["id"], worker=suggested_worker(plan, task), parallel=True, **claim_owner)
    if action == "explore":
        return request("wave-probe", probe=None) if wave else request("wave-open", hypothesis=None, criterion=None)
    if action == "record_probes":
        return request("wave-probe", probe_id=unrecorded_probes(wave)[0]["id"], evidence=None)
    if action == "close_wave":
        return request("wave-close", decision=None, evidence=None)
    if action == "converge":
        return request("converge", evidence=None, tasks=None)
    if action == "escalate":
        return request("revise", hard=None, reason=None)
    if action in {"approve_requirements", "approve_design"}:
        return request("approve", phase=action.removeprefix("approve_"))
    if action == "approve_drift":
        return request("approve", phase="drift", task_id=task_where(lambda task: approvable_drift(plan, task["id"]))["id"])
    # A spec revision counts for every open drift, so a proposal names no task.
    if action == "propose_requirements":
        return request("revise", spec={"requirements": None, "acceptance": None}, reason=None)
    if action == "propose_design":
        return request("revise", spec={"design": None}, reason=None)
    if action == "add_tasks":
        return request("revise", tasks=None, reason=None)
    if action == "revise_blocked":
        task = task_where(lambda task: task["status"] == "blocked" and task["id"] not in plan["drifts"])
        return request("revise", task_id=task["id"], reason=None)
    if action == "revise_spec":
        # A drift sent without its change gets the change through drift again.
        return {"command": "drift", "request": drift_template(plan, plan["tasks"][unrevised(plan, "change")[0]])}
    if action == "finalize":
        return request("finalize", evidence=plan_domain.finalize_evidence(plan), **claim_owner)
    if action in {"reconcile_takeover", "recover_overdue", "reconcile_launch", "track_launch", "reconcile_phase",
                  "resume_inline", "cancellation_pending"}:
        if not owner:
            # A claim from before coordinators existed is recovered only after one registers.
            return request("orchestrate", action="start", coordinator=None)
        status = execution_status(plan)
        actionable = [entry for entry in status["active"]
                      if not entry.get("cancel_requested_at") and not entry.get("inherited")]
        if action == "reconcile_takeover":
            return requeue(status["inherited"][0])
        if action == "cancellation_pending":
            # Requeue once the cancelled run has stopped: stopped true confirms it.
            return requeue(status["cancellation_pending"][0])
        if action == "track_launch":
            task = plan["tasks"][status["unconfirmed"][0]]
            return claim_request(task["id"], "track", launch_id=launches.current_id(task), run_id=None)
        if action == "recover_overdue":
            # Cancel first: the run may still be alive, and requeue needs it stopped. A run-less claim is requeued.
            task_id = status["overdue"][0]
            return claim_request(task_id, "cancel-requested") if launches.run_of(plan["tasks"][task_id]) else requeue(task_id)
        if action == "reconcile_launch":
            # A claim with no route left, or a legacy claim without a launch, can only be released.
            return requeue(status["unconfirmed"][0])
        inline = [plan["tasks"][entry["id"]] for entry in actionable if entry.get("mode") == "inline"]
        if action == "reconcile_phase":
            # Settle active work before the approval: finish an inline claim, or stop and release a worker.
            return claim_step(plan, inline[0]) if inline else requeue(actionable[0]["id"])
        return claim_step(plan, inline[0])
    return None


def mutation_result(plan, task=None):
    status = execution_status(plan)
    owner = plan.get("orchestration")
    return {**({"task_id": task["id"], "status": task["status"]} if task else {}),
            "coordinator": {"id": owner["id"], "mode": owner["mode"]} if owner else None,
            "progress": progress_view(plan), "next_action": status["next_action"],
            **{field: status[field] for field in (*ACTION_LISTS, "await") if status.get(field)}}


def orchestrate(plan, data):
    action = choice(data.get("action", "status"), ACTIONS, "action")
    if action not in {"status", "track"}:
        # A worker can finish the last task before its track arrives; that late track still records its run.
        require(plan["phase"] != "complete", "A completed plan is read-only.", "wrong_phase")
    return ACTIONS[action](plan, data)


def report_status(plan, data):
    # bounded_wait is still accepted: await_event no longer depends on it.
    flag(data, "bounded_wait")
    # Whether a delegated claim can route at all, so the coordinator picks inline work before calling next.
    return {**execution_status(plan), "models_json": models_state()}, False


def register(plan, data):
    """start, handoff and takeover: name the coordinator that owns every claim's events."""
    action = data.get("action")
    coordinator = string(data.get("coordinator"), "coordinator", single_line=True)
    current = plan.get("orchestration")
    if action == "start" and current:
        adopting_idle_plan = current.get("implicit") and not compact(plan)["in_progress"]
        if not adopting_idle_plan:
            require_coordinator(plan, coordinator)
        if not current.get("implicit"):
            return mutation_result(plan), False
    if action == "handoff":
        require_coordinator(plan, coordinator)
        require(not compact(plan)["in_progress"], "Drain active claims before changing their event owner.",
                "workers_active")
        coordinator = string(data.get("successor"), "successor", single_line=True)
    if action == "takeover":
        previous = string(data.get("previous"), "previous coordinator", single_line=True)
        require_coordinator(plan, previous)
        require(flag(data, "stopped"), "Confirm that the previous coordinator has stopped.",
                "coordinator_not_stopped")
    mode = choice(data.get("mode", "inline"), {"inline", "delegated"}, "mode")
    run_id = string(data.get("run_id"), "coordinator run ID", single_line=True) if mode == "delegated" else None
    reason = string(data.get("reason"), "coordinator transition reason") if action != "start" else coordinator
    owner = set_coordinator(plan, coordinator, mode, run_id)
    if action == "takeover":
        owner["inherited_workers"] = {task["id"]: task["worker"] for task in plan["tasks"].values()
                                      if task["status"] == "in_progress"}
    audit(plan, f"orchestrate-{action}", reason)
    return mutation_result(plan), True


def claim_task(plan, data):
    """The task a claim action is about, after the coordinator check every claim action shares."""
    require_coordinator(plan, string(data.get("coordinator"), "coordinator", single_line=True))
    return get_task(plan, data)


def track_launch(plan, data):
    task = claim_task(plan, data)
    run_id = string(data.get("run_id"), "worker run ID", single_line=True)
    # The launch names its claim, so a track without worker reads it from the task; launches.named still judges both.
    worker = string(data.get("worker", task.get("worker")), "worker", single_line=True)
    timeout = data.get("timeout_seconds", 900)
    require(type(timeout) is int and 0 < timeout <= 86400, "Provide a task deadline of up to one day.")
    require(task["status"] != "in_progress" or task.get("execution", {}).get("mode") == "delegated",
            "Track an explicitly delegated claim.", "wrong_phase")
    launch, target = launches.named(plan, task, ("orchestrate", "track"), data, worker=worker, run_id=run_id)
    deadline = now() + timedelta(seconds=timeout)
    changed = launches.apply(launch, target, run_id=run_id, deadline_at=deadline.isoformat())
    return mutation_result(plan, task), changed


def request_cancellation(plan, data):
    claim_task(plan, data)
    task = running_task(plan, data)
    launches.named(plan, task, ("orchestrate", "cancel-requested"), data)
    run_id = string(data.get("run_id"), "worker run ID", single_line=True)
    require(launches.run_of(task) == run_id, "The worker run does not match the active claim.", "run_mismatch")
    inherited_workers = plan["orchestration"].get("inherited_workers", {})
    require(inherited_workers.get(task["id"]) != task["worker"],
            "Reconcile the inherited claim with the previous event owner.", "inherited_claim")
    changed = launches.request_cancel(task, run_id)
    return mutation_result(plan, task), changed


def requeue_claim(plan, data):
    claim_task(plan, data)
    coordinator = plan["orchestration"]["id"]
    task = running_task(plan, data, allow_legacy=True)
    launches.named(plan, task, ("orchestrate", "requeue"), data)
    require(flag(data, "stopped"), "Confirm that the worker has stopped before reassigning it.", "worker_not_stopped")
    require(launches.run_of(task) == data.get("run_id"), "The worker run does not match the active claim.",
            "run_mismatch")
    reason = string(data.get("reason"), "requeue reason")
    record_reason(plan, task, coordinator, f"Requeued {task['worker']}", reason)
    task.update(status="pending", reason=reason)
    retire_claim(task)
    audit(plan, "orchestrate-requeue", f"{task['id']} {reason}")
    return mutation_result(plan, task), True


# Every orchestrate action and its handler; plan.HANDLERS lists them for the launch-scope tests.
ACTIONS = {"status": report_status, "start": register, "handoff": register, "takeover": register,
           "track": track_launch, "cancel-requested": request_cancellation, "requeue": requeue_claim}


def approve(plan, data):
    """Record a user approval. Each approval, a drift's included, is accepted only while status names it, so every
    running claim is settled first, as reconcile_phase, resume_inline and await_event say."""
    phase = data.get("phase")
    if phase in {"requirements", "design", "drift"}:
        step = execution_status(plan)["next_action"]
        require(step == f"approve_{phase}", "Settle the plan's next step before this approval.", "wrong_phase",
                next_action=step, hint=f"orchestrate names {step}; follow its next_request, then approve {phase}.")
    return plan_domain.approve(plan, data)
