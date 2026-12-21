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

# A red run that failed on one of these never reached an assertion, so it proves nothing about the behavior.
SETUP_FAILURE = re.compile(r"\b(?:ImportError|ModuleNotFoundError|NotImplementedError|SyntaxError|NameError)\b")
HARD = {"public-contract", "migration", "security-or-payments", "irreversible", "requested-spec"}
SOFT = {"three-modules", "multiple-phases", "external-failures", "external-acceptance", "unclear-outcome"}
DISCIPLINES = {"TDD", "EDD", "verify-only"}
NORMAL_TIERS = {"fast", "standard", "deep"}
EFFORTS = ("low", "medium", "high", "xhigh")
TASK_ROLES = {"implement", "validate", "microplan"}
STATUSES = {"pending", "in_progress", "blocked", "done"}
TASK_ID = re.compile(r"T-[0-9]{3,}\Z")
ITEM_ID = re.compile(r"C-[0-9]+\Z")
FINDING_ID = re.compile(r"F-[0-9]{3,}\Z")
# EARS names the system as any subject, so "div(a, b) shall ..." is as valid as "the system shall ...".
# A sentence that opens with an EARS keyword must close that clause with a comma before its subject; the clause and
# the subject each need a letter. Each response after a shall needs two words of two or more letters. TODO, TBD and
# FIXME in any case are placeholders that count as no word unless quoted in a matching pair, as in 'shall flag "TODO"
# comments', where the marker is the subject matter. A pattern slot such as <response> or a blank such as ___ fails.
# The pattern spells letter case out instead of using flags, so schema/plan.schema.json $defs.ears carries the same
# string, anchored.


def any_case(word):
    return "".join(f"[{char.upper()}{char.lower()}]" for char in word)


EARS_KEYWORD = "(?:" + "|".join(map(any_case, ("when", "while", "where", "if"))) + ")"
EARS_MARKER = "(?:" + "|".join(map(any_case, ("todo", "tbd", "fixme"))) + ")"
EARS_LETTER = r"[^\W\d_]"
EARS_SHALL = rf"\s+{any_case('shall')}\s+"
# One character that does not open a shall separator, so a response segment stops at the next shall.
EARS_INSIDE = rf"(?:(?!\s{any_case('shall')}\s).)"
EARS_WORD = rf"(?:\b(?!{EARS_MARKER}\b){EARS_LETTER}{{2,}}|\"{EARS_MARKER}\"|'{EARS_MARKER}'|`{EARS_MARKER}`)"
EARS_RESPONSE = rf"(?={EARS_INSIDE}*?{EARS_WORD}{EARS_INSIDE}*?{EARS_WORD}){EARS_INSIDE}+"
EARS_PATTERN = (
    r"(?!.*<(?:subject|response|trigger|state|feature|condition|unwanted condition)>)"
    r"(?!.*(?<![^\W_])_{2,}(?![^\W_]))"
    rf"(?:{EARS_KEYWORD}\s+(?=[^,]*{EARS_LETTER}).*,\s+(?:{any_case('then')}\s+)?)?"
    rf"(?!{EARS_KEYWORD}\s)(?={EARS_INSIDE}*?\b(?!{EARS_MARKER}\b){EARS_LETTER})\S{EARS_INSIDE}*?"
    rf"{EARS_SHALL}{EARS_RESPONSE}(?:{EARS_SHALL}{EARS_RESPONSE})*"
)
EARS = re.compile(EARS_PATTERN)
EARS_HINT = ("Use one pattern: a subject with a letter, then shall and a concrete response of at least two words. "
             "A placeholder such as TODO, TBD, FIXME, ___ or <response> counts as no word; quote a marker the "
             'requirement is about, such as "TODO".')
EARS_PATTERNS = [
    {"pattern": "<subject> shall <response>.", "example": "The parser shall reject empty input."},
    {"pattern": "When <trigger>, <subject> shall <response>.", "example": "When b is 0, div(a, b) shall raise ZeroDivisionError."},
    {"pattern": "While <state>, <subject> shall <response>.", "example": "While offline, the client shall queue writes."},
    {"pattern": "Where <feature>, <subject> shall <response>.",
     "example": "Where audit logging is enabled, the service shall record each change."},
    {"pattern": "If <unwanted condition>, then <subject> shall <response>.",
     "example": "If the file is missing, then the loader shall return an empty plan."},
]
MAX_WAVES = 3
MAX_PROBES = 3
WAVE_MINUTES = 45
MAX_ROUTE = 8
MAX_SKIP = 16
MAX_FINDING_PATHS = 8
MAX_FINDING_TEXT = 300
MAX_BRIEF_FINDINGS = 15
MAX_VERIFY_SECONDS = 3600
# Above this many pending tasks, agents spend more calls on coordination than on the work itself.
MAX_PENDING = 20
# Claim state and planner policy that a worker never acts on. The brief carries the context route.
WORKER_HIDDEN = {*launches.HISTORY, "execution", "delegation", "evidence", "preserved", "context"}
SPEC_TEXT = {"current_behavior", "outcome", "design", "verification", "rollback"}
# The spec fields each approval covers, as the spec command's requirements and design sections show them. Changing an
# approved field reopens its gate.
REQUIREMENTS_VIEW = ("outcome", "current_behavior", "scope", "non_goals", "requirements", "acceptance")
DESIGN_VIEW = ("design", "components", "assumptions", "risks", "verification", "rollback")
SPEC_LIST = {"scope", "non_goals", "components", "assumptions", "risks", "requirements", "acceptance"}


JSON_KINDS = {"string": str, "boolean": bool, "integer": int, "number": float, "object": dict, "array": list}
NULL_HINT = ("A null in a template is a placeholder: fill it with an observed value, as the fill table in "
             "references/execute.md says, or leave out an optional field you have no value for.")


def json_kind(value):
    return next((name for name, kind in JSON_KINDS.items() if type(value) is kind), "null")


def kind_error(value, name, expected):
    """Refuse a value of the wrong JSON kind at any depth, naming its dotted path, the kinds expected and the kind
    found, as the top-level check in plan.py does."""
    found = json_kind(value)
    kinds = " or ".join(expected)
    hint = NULL_HINT if found == "null" else f"Send {name} as {kinds}."
    raise PlanError("invalid_request", f"{name} must be {kinds}, not {found}.", field=name, expected=list(expected),
                    found=found, hint=hint)


def obj(value, name, allowed=None):
    if not isinstance(value, dict):
        kind_error(value, name, ["object"])
    if allowed is not None:
        require(value.keys() <= allowed, f"Unknown field(s) in {name}.", field=name,
                fields=sorted(value.keys() - allowed), allowed=sorted(allowed))
    return value


def items(value, name):
    if not isinstance(value, list):
        kind_error(value, name, ["array"])
    return value


def string(value, name, *, pattern=None, single_line=False):
    if not isinstance(value, str):
        kind_error(value, name, ["string"])
    require(bool(value.strip()), f"{name} must be nonempty text.", field=name)
    value = value.strip()
    if single_line or pattern:
        require(value.splitlines() == [value], f"{name} must be on one line.", field=name)
    if pattern:
        require(pattern.fullmatch(value), f"{name} has an invalid format.", field=name, value=value)
    return value


def choice(value, options, name):
    if not isinstance(value, str):
        kind_error(value, name, ["string"])
    require(value in options, f"{name} is unsupported.", field=name, allowed=sorted(options))
    return value


def discipline(value, name="discipline"):
    """Accept a discipline in any letter case and return its canonical spelling."""
    canonical = {option.lower(): option for option in DISCIPLINES}
    if not isinstance(value, str):
        kind_error(value, name, ["string"])
    require(value.lower() in canonical, f"{name} is unsupported.", field=name, allowed=sorted(DISCIPLINES))
    return canonical[value.lower()]


def flag(data, key, default=False, name=None):
    value = data.get(key, default)
    if type(value) is not bool:
        kind_error(value, name or key, ["boolean"])
    return value


def enum_list(value, options, name):
    return sorted({choice(item, options, name) for item in items(value, name)})


def ears(value, name="requirements[]"):
    text = string(value, name, single_line=True)
    require(EARS.fullmatch(text), "EARS requirement does not match an accepted pattern.", field=name, value=text,
            patterns=EARS_PATTERNS, hint=EARS_HINT)
    return text


def requirements(value, name="requirements"):
    result = [ears(item, f"{name}[{index}]") for index, item in enumerate(items(value, name))]
    require(result, "Provide at least one EARS requirement.", field=name)
    return result


def distinct(values):
    """The values in order without repeats: a requirement or scenario listed twice says nothing new."""
    return list(dict.fromkeys(values))


def spec_fields(value, name="spec"):
    value = obj(value, name, SPEC_TEXT | SPEC_LIST)
    result = {}
    for field, content in value.items():
        where = f"{name}.{field}"
        if field == "requirements":
            result[field] = distinct(requirements(content, where))
        elif field in SPEC_TEXT:
            result[field] = string(content, where)
        else:
            result[field] = [string(item, f"{where}[{index}]") for index, item in enumerate(items(content, where))]
    if "acceptance" in result:
        result["acceptance"] = distinct(result["acceptance"])
        for scenario in result["acceptance"]:
            require(re.fullmatch(r"Given\s+.+?\s+When\s+.+?\s+Then\s+.+", scenario, re.S | re.I),
                    "Acceptance scenarios must use Given, When, Then.", field=f"{name}.acceptance", value=scenario)
    return result


def signals(data):
    value = obj(data, "signals", {"trivial", "hard", "soft"})
    return {"trivial": flag(value, "trivial", name="signals.trivial"),
            "hard": enum_list(value.get("hard", []), HARD, "signals.hard"),
            "soft": enum_list(value.get("soft", []), SOFT, "signals.soft")}


def strategy(data):
    if data["hard"] or len(data["soft"]) >= 3:
        return "SDD"
    return "micro-plan" if data["trivial"] and not data["soft"] else "ODD"


def project_path(value, name="write path"):
    """A path relative to the project. A trailing slash or a leading ./ is spelling, not meaning: both are dropped."""
    sent = string(value, name, single_line=True)
    value = sent.rstrip("/") or sent
    while value.startswith("./"):
        value = value[2:].lstrip("/") or "."
    path = PurePosixPath(value)
    require(not path.is_absolute() and ".." not in path.parts and value == path.as_posix()
            and not any(ch in value for ch in "*?[\\]"),
            f"Each {name} must be a normalized path relative to the project, without glob patterns.", field=name,
            value=sent, hint="Write it as a/b.py or a/dir: relative, without .., //, \\ or glob characters.")
    return value


def within(path, root):
    return root == "." or path == root or path.startswith(root + "/")


def overlaps(left, right):
    return any(within(x, y) or within(y, x) for x in left for y in right)


def task_context(value, name="context"):
    context = obj(value, name, {"route", "skip"})
    route = []
    for index, entry in enumerate(items(context.get("route"), f"{name}.route")):
        where = f"{name}.route[{index}]"
        step = obj(entry, where, {"path", "symbols", "why"})
        parsed = {"path": project_path(step.get("path"), f"{where}.path")}
        if "symbols" in step:
            parsed["symbols"] = [string(item, f"{where}.symbols[{position}]", single_line=True)
                                 for position, item in enumerate(items(step["symbols"], f"{where}.symbols"))]
        parsed["why"] = string(step.get("why"), f"{where}.why", single_line=True)
        route.append(parsed)
    require(1 <= len(route) <= MAX_ROUTE, f"context.route needs 1 to {MAX_ROUTE} steps.", field=f"{name}.route")
    skip = sorted({project_path(item, f"{name}.skip[{index}]")
                   for index, item in enumerate(items(context.get("skip", []), f"{name}.skip"))})
    require(len(skip) <= MAX_SKIP, f"context.skip allows at most {MAX_SKIP} paths.", field=f"{name}.skip")
    require(not any(within(step["path"], path) for step in route for path in skip),
            "A route step cannot read inside a skipped path.")
    return {"route": route, "skip": skip}


def task_verify(value, name="verify"):
    verify = obj(value, name, {"command", "timeout_seconds"})
    command = string(verify.get("command"), f"{name}.command")
    timeout = verify.get("timeout_seconds")
    if type(timeout) is not int:
        kind_error(timeout, f"{name}.timeout_seconds", ["integer"])
    require(1 <= timeout <= MAX_VERIFY_SECONDS,
            f"verify.timeout_seconds must be an integer from 1 to {MAX_VERIFY_SECONDS}.", field=f"{name}.timeout_seconds")
    return {"command": command, "timeout_seconds": timeout}


def checklist_items(value, name="checklist"):
    checklist = {}
    for position, entry in enumerate(items(value, name), 1):
        where = f"{name}[{position - 1}]"
        # A plain string is shorthand for an item whose ID follows its position.
        item = {"id": f"C-{position}", "text": entry} if isinstance(entry, str) else obj(entry, where, {"id", "text"})
        item_id = string(item.get("id"), f"{where}.id", pattern=ITEM_ID)
        require(item_id not in checklist, "Checklist IDs must be unique within a task.", field=f"{where}.id")
        checklist[item_id] = {"id": item_id, "text": string(item.get("text"), f"{where}.text", single_line=True),
                              "checked": False}
    require(checklist, "Every task needs a nonempty checklist.", field=name)
    return list(checklist.values())


def build_tasks(values, current, labels=None):
    """Parse task objects onto current. labels name each value's dotted path in errors, tasks[i] by default."""
    tasks = dict(current)
    new = {}
    for index, data in enumerate(items(values, "tasks")):
        at = labels[index] if labels else f"tasks[{index}]"
        parsed = parse_task(data, at)
        require(parsed["id"] not in tasks and parsed["id"] not in new, "Task IDs must be unique.", field=f"{at}.id",
                task_id=parsed["id"])
        new[parsed["id"]] = parsed
    tasks.update(new)
    dependencies = {tid: set(task["depends"]) for tid, task in tasks.items()}
    for tid, deps in dependencies.items():
        require(deps <= tasks.keys(), f"{tid} references an unknown dependency.")
    try:
        tuple(TopologicalSorter(dependencies).static_order())
    except CycleError as exc:
        raise PlanError("invalid_request", f"Tasks have a dependency cycle: {exc.args[1]}") from exc
    return tasks


def parse_task(data, at):
    """One task object in its stored shape. Only its own fields are judged here; build_tasks checks IDs and
    dependencies against the plan, so a request's shape can be judged before any state check."""
    task = obj(data, at, {"id", "title", "discipline", "requirements", "checklist",
                          "depends", "files", "delegation", "context", "verify"})
    task_id = string(task.get("id"), f"{at}.id", pattern=TASK_ID)
    checklist = checklist_items(task.get("checklist"), f"{at}.checklist")
    policy = obj(task.get("delegation", {}), f"{at}.delegation",
                 {"context_percent", "context_bound", "unknown_steps", "hard", "modules", "new_agentic_edd", "roles"})
    percent = policy.get("context_percent", 0)
    if type(percent) not in (int, float):
        kind_error(percent, f"{at}.delegation.context_percent", ["integer", "number"])
    require(0 <= percent <= 100, "context_percent must be 0–100.", field=f"{at}.delegation.context_percent")
    modules = policy.get("modules", 0)
    if type(modules) is not int:
        kind_error(modules, f"{at}.delegation.modules", ["integer"])
    require(modules >= 0, "modules must be a nonnegative integer.", field=f"{at}.delegation.modules")
    preferences = {}
    for role, preference in obj(policy.get("roles", {}), f"{at}.delegation.roles", TASK_ROLES).items():
        entry = obj(preference, f"{at}.delegation.roles.{role}", {"tier", "effort"})
        preferences[role] = {"tier": choice(entry.get("tier"), NORMAL_TIERS, f"{at}.delegation.roles.{role}.tier"),
                             "effort": choice(entry.get("effort"), EFFORTS, f"{at}.delegation.roles.{role}.effort")}
    parsed = {
        "id": task_id, "title": string(task.get("title"), f"{at}.title", single_line=True),
        "discipline": discipline(task.get("discipline"), f"{at}.discipline"),
        "requirements": requirements(task.get("requirements"), f"{at}.requirements"), "checklist": checklist,
        "depends": sorted({string(item, f"{at}.depends[{position}]", pattern=TASK_ID)
                           for position, item in enumerate(items(task.get("depends", []), f"{at}.depends"))}),
        "files": sorted({project_path(item, f"{at}.files[{position}]")
                         for position, item in enumerate(items(task.get("files", []), f"{at}.files"))}),
        "context": task_context(task["context"], f"{at}.context") if "context" in task else {"route": [], "skip": []},
        "delegation": {"context_percent": percent, "modules": modules, "roles": preferences,
                       "hard": enum_list(policy.get("hard", []), HARD, f"{at}.delegation.hard"),
                       **{field: flag(policy, field, name=f"{at}.delegation.{field}")
                          for field in ("context_bound", "unknown_steps", "new_agentic_edd")}},
        "status": "pending",
    }
    if "verify" in task:
        parsed["verify"] = task_verify(task["verify"], f"{at}.verify")
    return parsed


def audit(plan, action, reason):
    plan["revision"] += 1
    plan["log"].append({"at": now().isoformat(), "action": action, "reason": reason})


def init(data, classification):
    kind = strategy(classification)
    spec = spec_fields(data.get("spec"))
    require("outcome" in spec, "A substantive plan needs a spec outcome.")
    tasks = items(data.get("tasks", []), "tasks")
    phase = "exploration"
    if kind == "SDD":
        require(spec.get("requirements") and spec.get("acceptance"),
                "SDD needs EARS requirements and Given/When/Then acceptance scenarios.")
        if classification["hard"]:
            require(not tasks and "design" not in spec,
                    "For gated SDD, save requirements first and propose design after approval.", "wrong_phase")
            phase = "requirements"
        else:
            require("design" in spec, "SDD needs a design.")
            phase = "ready" if tasks else "tasks"
    elif tasks:
        phase = "ready"
    plan = {
        "version": 1, "key": string(data.get("key"), "key", pattern=KEY),
        "title": string(data.get("title"), "title", single_line=True), "strategy": kind,
        "phase": phase, "signals": classification, "spec": spec, "tasks": build_tasks(tasks, {}),
        "waves": [], "log": [], "revision": 0, "updated_at": now().isoformat(),
        "drifts": {}, "delegation_records": {}, "ultra_slots": {}, "findings": [],
    }
    audit(plan, "init", f"{kind} plan created")
    return plan


def get_task(plan, data):
    tid = string(data.get("task_id"), "task ID", pattern=TASK_ID)
    require(tid in plan["tasks"], "Task is not in this plan.", "not_found", task_id=tid)
    return plan["tasks"][tid]


def require_current_claim(plan, task):
    coordinator = plan.get("orchestration")
    require(task.get("execution") or not coordinator or coordinator.get("implicit"),
            "Recover this old claim through orchestrate requeue before continuing it.", "legacy_claim")


def claim_hint(plan, task):
    status = task["status"]
    if status == "in_progress":
        return f"{task['worker']} holds this claim. Use that worker ID, or stop it and requeue through orchestrate."
    if status == "done":
        return "The task is already done."
    if status == "blocked":
        return "The task is blocked. Reopen it with revise and task_id."
    if plan["phase"] != "ready":
        return f"The plan is in {plan['phase']}. Follow next_action from progress."
    if waiting := unmet(plan, task):
        return "Finish its dependencies first: " + ", ".join(waiting) + "."
    active = [other for other in plan["tasks"].values() if other["status"] == "in_progress"]
    if task not in runnable_tasks(plan, active, parallel=True):
        return "An active claim overlaps its files. Wait for it to finish."
    return "Claim it with next and this worker, or send complete, which claims inline work."


def running_task(plan, data, *, allow_legacy=False):
    task = get_task(plan, data)
    worker = string(data.get("worker"), "worker", single_line=True)
    if task["status"] != "in_progress" or task.get("worker") != worker:
        raise PlanError("not_claimed", "The worker must claim this task via next.",
                        claimed_by=task["worker"] if task["status"] == "in_progress" else None,
                        status=task["status"], hint=claim_hint(plan, task))
    if not allow_legacy:
        require_current_claim(plan, task)
    return task


def compact(plan):
    tasks = plan["tasks"]
    return {
        "key": plan["key"], "strategy": plan["strategy"], "phase": plan["phase"], "revision": plan["revision"],
        "done": sum(task["status"] == "done" for task in tasks.values()),
        "total": len(tasks),
        "blocked": [{"id": tid, "reason": task["reason"]} for tid, task in tasks.items() if task["status"] == "blocked"],
        "waiting": [{"id": tid, "depends": waiting} for tid, task in tasks.items()
                    if task["status"] == "pending" and (waiting := unmet(plan, task))],
        "in_progress": [tid for tid, task in tasks.items() if task["status"] == "in_progress"],
    }


def progress_view(plan):
    tasks = plan["tasks"].values()
    return {"phase": plan["phase"], "done": sum(task["status"] == "done" for task in tasks), "total": len(tasks)}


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


def spec_view(spec, fields):
    return {field: spec.get(field) for field in fields}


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


def plan_action(plan):
    """Name the one step that moves the plan forward, and the blocked tasks that need an owner.

    Every action names a request the CLI accepts in this state; next_request in plan_orchestrate builds it.
    """
    tasks = plan["tasks"].values()
    blocked = [task["id"] for task in tasks if task["status"] == "blocked"]
    claimed = [task for task in tasks if task["status"] == "in_progress"]
    phase = plan["phase"]
    if phase == "exploration":
        waves = plan["waves"]
        if waves and "decision" not in waves[-1]:
            wave = waves[-1]
            if not wave_exhausted(wave):
                action = "explore"
            else:
                # wave-close refuses a wave with reserved probes that have no recorded result.
                action = "record_probes" if unrecorded_probes(wave) else "close_wave"
        elif waves and waves[-1]["decision"] == "keep":
            action = "converge"
        else:
            action = "escalate" if len(waves) >= MAX_WAVES else "explore"
    elif phase == "ready":
        if runnable_tasks(plan, claimed, parallel=True):
            action = "dispatch"
        elif any(approvable_drift(plan, task_id) for task_id in blocked):
            action = "approve_drift"
        elif any(task_id not in plan["drifts"] for task_id in blocked):
            action = "revise_blocked"
        elif unrevised(plan, "change"):
            # A drift sent without its change gets one through drift again, which other claims never block.
            action = "revise_spec"
        else:
            action = "wait"
    elif phase == "design":
        action = "approve_design" if plan["spec"].get("design") else ("wait" if claimed else "propose_design")
    elif phase == "requirements":
        # A plan promoted from ODD can reach this phase before it has requirements to approve, and a hard drift of an
        # approved spec reopens requirements that must change before they are approved again.
        ready = plan["spec"].get("requirements") and plan["spec"].get("acceptance") and not unrevised(plan, "requirements")
        action = "approve_requirements" if ready else ("wait" if claimed else "propose_requirements")
    else:
        action = {"tasks": "add_tasks", "validation": "finalize", "complete": "complete"}[phase]
    return action, blocked


def task_result(plan, task, **extra):
    return {"task_id": task["id"], "status": task["status"], **extra, "progress": progress_view(plan)}


def progress_result(plan):
    return compact(plan)


def pending_warnings(plan):
    pending = sum(task["status"] == "pending" for task in plan["tasks"].values())
    if pending <= MAX_PENDING:
        return {}
    return {"warnings": [f"{pending} pending tasks. Group related tasks by module to keep at most {MAX_PENDING}."]}


def unmet(plan, task):
    return [tid for tid in task["depends"] if plan["tasks"][tid]["status"] != "done"]


def disjoint(left, right):
    a, b = left["files"], right["files"]
    return bool(a and b) and not overlaps(a, b)


def finding_view(finding):
    return {field: finding[field] for field in ("id", "kind", "paths", "text")}


def invariants_to_preserve(plan, task):
    # An undeclared write set can touch any path, matching how disjoint() treats it.
    scope = task["files"] or ["."]
    return [finding for finding in plan.get("findings", [])
            if finding["kind"] == "invariant" and overlaps(finding["paths"], scope)]


def task_view(task):
    return {field: value for field, value in task.items() if field not in WORKER_HIDDEN}


def task_revision(task):
    """The task's requirement revision: 1, plus one for each drift of it."""
    return (task.get("reopened") or task.get("revised") or {}).get("revision", 1)


def drifted(task):
    """A drift changed the task: reopened once it was done before, revised otherwise."""
    return "reopened" in task or "revised" in task


def evidence_digest(evidence):
    """The SHA-256 of an evidence body without its revision, to recognise evidence a drift discarded."""
    body = {field: value for field, value in evidence.items() if field != "revision"} \
        if isinstance(evidence, dict) else evidence
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def evidence_template(task):
    # Null marks every value the worker must observe; an unfilled template fails evidence validation. Once a drift
    # reopened the task, the template also names the revision its evidence verifies (current_evidence).
    command = task.get("verify", {}).get("command")
    marker = {"revision": task_revision(task)} if drifted(task) else {}
    if task["discipline"] == "TDD":
        return {"test": None, "command": command, "red": {"exit_code": None, "result": None},
                "green": {"exit_code": None, "result": None}, **marker}
    if task["discipline"] == "EDD":
        fields = dict.fromkeys(("dataset", "graders", "baseline", "threshold", "runs"))
        return {**fields, **task.get("eval_baseline", {}), "pass_rate": None, **marker}
    return {"commands": [{"command": command, "result": None, "exit_code": None}], **marker}


def drift_view(task):
    """What a brief says about the drift that changed its task: reopened for a task that was done before it, with the
    one way to finish without a forced red, or revised for one that was not done, which records a red run."""
    marker = "reopened" if "reopened" in task else "revised"
    revision = task_revision(task)
    reason = task[marker]["reason"]
    done = "reopened this task, which was done," if marker == "reopened" else "changed this task"
    hint = (f"A drift {done} at revision {revision}: {reason} Evidence recorded before it is refused; complete sends "
            f"evidence with \"revision\": {revision}, as commands.complete has it.")
    if task[marker].get("discarded"):
        hint += (" A copy of the discarded evidence is refused even with the new revision: each result says what you "
                 "observed against the changed requirement.")
    if task["discipline"] == "TDD" and marker == "reopened":
        hint += (" Write a test of the changed behavior and run it on the unchanged code. If it fails an assertion, "
                 "record that run as red. If it already passes because the code meets the reopened requirement, "
                 "record that run as already_met {exit_code: 0, result, reason} in place of red; never break the "
                 "code to force a red.")
    elif task["discipline"] == "TDD":
        hint += (" The task was not done before the drift: write the test of the changed behavior, run it before "
                 "your change, and record that failing run as red.")
    if task["discipline"] == "EDD":
        hint += (" The drift dropped the EDD baseline recorded before it: measure a new baseline for the changed "
                 "requirement and save it with commands.prepare_edd before the change.")
    return marker, {"revision": revision, "reason": reason, "hint": hint}


def delegated_claim(task):
    """A delegated claim is completed for its coordinator, with integration and the launch the brief was issued for."""
    return task.get("execution", {}).get("mode") == "delegated"


def explicit_record(record, task):
    """Whether a role record speaks for the task's current attempt. A record stored before attempts were numbered does."""
    number = launches.attempt_number(task)
    return record.get("attempt", number) == number


def worker_commands(plan, task, preserve):
    request = {"key": plan["key"], "task_id": task["id"], "worker": task["worker"]}
    owner = plan.get("orchestration")
    delegated = delegated_claim(task)
    complete = dict(request)
    if owner and (delegated or not owner.get("implicit")):
        complete["coordinator"] = owner["id"]
    complete.update(checked="all", evidence=evidence_template(task), preserved=[finding["id"] for finding in preserve])
    launch = {}
    if delegated:
        complete["integration"] = None
        if launch_id := launches.current_id(task):
            # Every request the brief offers names its launch, so one from a replaced launch is refused (SCOPED).
            launch = {"launch_id": launch_id}
    complete.update(launch)
    note = {**request, **launch, "kind": None, "paths": task["files"][:MAX_FINDING_PATHS] or ["."], "text": None}
    commands = {"complete": complete, "note": note}
    if task["discipline"] == "EDD" and "eval_baseline" not in task:
        # complete refuses EDD work without a baseline, so the brief names that step first.
        commands["prepare_edd"] = {**request, **launch, "baseline": None}
    return commands


def claim_commands(plan, task):
    """The held claim's remaining steps in order: prepare_edd while the EDD baseline is missing, then complete."""
    commands = worker_commands(plan, task, invariants_to_preserve(plan, task))
    return {name: commands[name] for name in ("prepare_edd", "complete") if name in commands}


def claim_step(plan, task):
    """The request that moves a held claim forward: save the EDD baseline, or complete it."""
    name, request = next(iter(claim_commands(plan, task).items()))
    return {"command": name.replace("_", "-"), "request": request}


def claim_recovery(plan, task):
    """The steps that move a delegated claim on after a refusal: its current launch's worker steps, or, once no route
    remains, the requeue that releases it, since a worker template without a live launch cannot run."""
    if launches.current(task):
        return claim_commands(plan, task), (" commands holds the current launch's steps: send commands.prepare_edd "
                                            "first while it is present, then commands.complete.")
    requeue = {"key": plan["key"], "action": "requeue", "coordinator": plan["orchestration"]["id"],
               "task_id": task["id"], "worker": task["worker"], "stopped": None, "reason": None}
    return {"orchestrate": requeue}, (" No route remains: stop the worker, then send commands.orchestrate to requeue "
                                      "the claim and run it inline.")


def claim_launch(plan, task, request, data, **guards):
    """Judge the launch a worker's request names (plan_launch.named). A refusal carries the claim's current steps."""
    try:
        return launches.named(plan, task, request, data, **guards)
    except PlanError as exc:
        if task["status"] == "in_progress" and delegated_claim(task):
            exc.details["commands"], hint = claim_recovery(plan, task)
            exc.details["hint"] = exc.details.get("hint", "") + hint
        raise


def task_brief(plan, task, *, commands=False):
    context = task.get("context", {"route": [], "skip": []})
    preserve = invariants_to_preserve(plan, task)
    preserved = {finding["id"] for finding in preserve}
    scope = [*task["files"], *(step["path"] for step in context["route"])]
    sources = {task["id"], *task["depends"]}
    relevant = [finding for finding in reversed(plan.get("findings", []))
                if finding["id"] not in preserved and (finding["task_id"] in sources or overlaps(finding["paths"], scope))]
    brief = {"route": context["route"], "skip": context["skip"],
             "findings": [finding_view(finding) for finding in relevant[:MAX_BRIEF_FINDINGS]],
             "preserve": [finding_view(finding) for finding in preserve],
             "evidence_schema_hint": task["discipline"]}
    if "verify" in task:
        brief["verify"] = task["verify"]
    if drifted(task):
        marker, view = drift_view(task)
        brief[marker] = view
    if commands:
        brief["commands"] = worker_commands(plan, task, preserve)
    return brief


def set_coordinator(plan, coordinator, mode="inline", run_id=None, *, implicit=False):
    record = {"id": coordinator, "mode": mode, "started_at": now().isoformat()}
    if implicit:
        record["implicit"] = True
    if run_id:
        record["run_id"] = run_id
    plan["orchestration"] = record
    return record


def ensure_coordinator(plan, worker="inline"):
    if "orchestration" not in plan:
        set_coordinator(plan, worker, implicit=True)


def require_coordinator(plan, value):
    owner = plan.get("orchestration", {}).get("id")
    if owner is None:
        hint = 'Register a coordinator first: orchestrate with "action": "start" and "coordinator".'
    elif value is None:
        hint = f'Resend this request with "coordinator": "{owner}".'
    else:
        hint = f'Only coordinator "{owner}" can do this. A new coordinator replaces it with orchestrate "takeover".'
    require(value is not None, "Supply the current coordinator ID.", "not_coordinator", coordinator=owner, hint=hint)
    coordinator = string(value, "coordinator", single_line=True)
    require(owner == coordinator, "Only the current coordinator can perform this operation.", "not_coordinator",
            coordinator=owner, hint=hint)
    return coordinator


def reset_checklist(task):
    for item in task["checklist"]:
        item["checked"] = False


def retire_claim(task):
    launches.retire(task)
    if worker := task.pop("worker", None):
        task.setdefault("retired_workers", []).append(worker)
    task.pop("execution", None)
    reset_checklist(task)


def runnable_tasks(plan, active, *, parallel):
    return [task for task in plan["tasks"].values()
            if task["status"] == "pending" and not unmet(plan, task)
            and (not active or parallel and all(disjoint(task, existing) for existing in active))]


def wave_expired(wave):
    return now() >= datetime.fromisoformat(wave["opened_at"]) + timedelta(minutes=WAVE_MINUTES)


def wave_exhausted(wave):
    return len(wave["probes"]) >= MAX_PROBES or wave_expired(wave)


def unrecorded_probes(wave):
    return [probe for probe in wave["probes"] if "evidence" not in probe]


def fresh_worker(plan, task):
    """Mint an attempt ID that no other plan shares and this plan never used, so it can key a native launch."""
    used = {worker for other in plan["tasks"].values()
            for worker in [other.get("worker"), *other.get("retired_workers", [])] if worker}
    attempt = len(task.get("retired_workers", [])) + 1
    while (worker := f"{plan['key']}-{task['id']}-w{attempt}-{secrets.token_hex(3)}") in used:
        pass
    return worker


def suggested_worker(plan, task):
    """The worker ID every view suggests for the task's next inline attempt: deterministic, and never one used."""
    owner = (plan.get("orchestration") or {}).get("id", "inline")
    used = {worker for other in plan["tasks"].values()
            for worker in [other.get("worker"), *other.get("retired_workers", [])] if worker}
    attempt = len(task.get("retired_workers", [])) + 1
    while (worker := f"{owner}-{task['id']}-a{attempt}") in used:
        attempt += 1
    return worker


def retry_with_worker(command, data, worker):
    """The same request with a usable worker; a delegated claim omits it, so next mints a launch-safe one."""
    request = {field: value for field, value in data.items() if field not in {"worker", "storage"}}
    if not (command == "next" and data.get("delegated") is True):
        request["worker"] = worker
    return {"command": command, "request": request}


def require_claim_coordinator(plan, data, delegated):
    """A claim, first or replayed, names the registered coordinator; an implicit one needs no ID."""
    coordinator = plan.get("orchestration")
    if delegated or (coordinator and not coordinator.get("implicit")):
        require_coordinator(plan, data.get("coordinator"))


def next_task(plan, data):
    worker = string(data["worker"], "worker", single_line=True) if "worker" in data else None
    task_id = string(data["task_id"], "task ID", pattern=TASK_ID) if "task_id" in data else None
    delegated = flag(data, "delegated")
    if delegated:
        require(task_id, "A delegated claim needs a specific task ID.", missing=["task_id"])
        held = get_task(plan, {"task_id": task_id})
        # Omitting worker replays the task's held claim; a new attempt gets its ID once a task is selected.
        worker = worker or (held["worker"] if held["status"] == "in_progress" else None)
    active = [task for task in plan["tasks"].values() if task["status"] == "in_progress"]
    owned = next((task for task in active if worker and task.get("worker") == worker), None)
    if owned:
        # The holder keeps its brief in every phase, so it can finish while the plan awaits an approval.
        require_current_claim(plan, owned)
        require_claim_coordinator(plan, data, delegated)
        require(task_id in (None, owned["id"]), "This worker already holds a different task.", "worker_busy")
        return {"state": "ready", "worker": worker, "task": task_view(owned),
                "brief": task_brief(plan, owned, commands=True)}, False
    if delegated:
        # A delegated request can return a held claim's route and launch ID, which only the coordinator may use.
        require_coordinator(plan, data.get("coordinator"))
    if waiting := phase_state(plan):
        return waiting, False

    parallel = flag(data, "parallel")
    available = runnable_tasks(plan, active, parallel=parallel)
    batch = []
    for task in available:
        if all(disjoint(task, selected) for selected in batch) and task["files"] and not (len(task["files"]) <= 3 and task["delegation"]["context_bound"]):
            batch.append(task)
    selected = next((task for task in available if task_id in (None, task["id"])), None)
    if not selected:
        state = "busy" if active else "blocked"
        result = {"state": state, "progress": progress_view(plan)}
        if not parallel and any(task["id"] == task_id for task in runnable_tasks(plan, active, parallel=True)):
            # Its files are disjoint from every running claim, so only the missing parallel flag held it back.
            request = {field: value for field, value in data.items() if field != "storage"}
            result.update(next_request={"command": "next", "request": {"key": plan["key"], **request, "parallel": True}},
                          hint=f"{task_id} can run beside the running claims: send next_request, the same request "
                               "with parallel: true.")
        return result, False
    if delegated and not worker:
        worker = fresh_worker(plan, selected)
    if worker:
        if worker in selected.get("retired_workers", []):
            suggestion = suggested_worker(plan, selected)
            raise PlanError("retired_worker", "Use a new worker ID for this task attempt.", claimed_by=None,
                            next_request=retry_with_worker("next", {"key": plan["key"], **data}, suggestion),
                            hint=f"{worker} ended an earlier attempt. Send next_request, which claims the task as "
                                 f"{suggestion}. Omit worker on a delegated claim to get a fresh ID.")
        require_claim_coordinator(plan, data, delegated)
        ensure_coordinator(plan, worker)
        selected.update(status="in_progress", worker=worker,
                        execution={"mode": "delegated" if delegated else "inline", "claimed_at": now().isoformat()})
    claim = {"worker": worker} if worker else {}
    return {"state": "ready", **claim, "task": task_view(selected), "brief": task_brief(plan, selected, commands=bool(worker)),
            "parallel_candidates": [entry["id"] for entry in batch] if len(batch) >= 2 else []}, bool(worker)


def phase_state(plan):
    """What next returns outside the ready phase, where nothing can be claimed; None in ready."""
    phase = plan["phase"]
    if phase == "exploration":
        if plan["waves"] and "decision" not in (wave := plan["waves"][-1]):
            state = "budget_exceeded" if wave_exhausted(wave) else "explore"
            return {"state": state, "wave": wave}
        return {"state": "escalate" if len(plan["waves"]) >= MAX_WAVES else "wave_required"}
    if phase in {"requirements", "design"}:
        awaiting = plan_action(plan)[0].startswith("approve_")
        return {"state": "awaiting_approval" if awaiting else "planning_required", "phase": phase}
    if phase in {"tasks", "validation", "complete"}:
        state = {"tasks": "planning_required", "validation": "final_validation", "complete": "complete"}[phase]
        return {"state": state, "phase": phase}
    return None


def prepare_edd(plan, data):
    task = running_task(plan, data)
    claim_launch(plan, task, ("prepare-edd", None), data)
    require(task["discipline"] == "EDD", "Eval baselines apply only to EDD tasks.")
    try:
        baseline = obj(data.get("baseline"), "baseline", {"dataset", "graders", "baseline", "threshold", "runs"})
        for field in ("dataset", "graders"):
            string(baseline.get(field), f"baseline.{field}")
        for field in ("baseline", "threshold"):
            rate(baseline.get(field), f"baseline.{field}")
        count(baseline.get("runs"), "baseline.runs", "Record at least two runs of the same baseline suite.")
        if "eval_baseline" in task:
            require(task["eval_baseline"] == baseline, "The baseline is already fixed for this task.")
            return {"task_id": task["id"], "baseline": baseline,
                    "commands": {"complete": claim_step(plan, task)["request"]}}, False
        require(not any(item["checked"] for item in task["checklist"]),
                "Fix the eval baseline before recording completed work.")
    except PlanError as exc:
        raise PlanError("invalid_evidence", str(exc), **exc.details) from exc
    task["eval_baseline"] = baseline
    return {"task_id": task["id"], "baseline": baseline,
            "commands": {"complete": claim_step(plan, task)["request"]}}, True


def require_eval_baseline(task):
    require(task["discipline"] != "EDD" or "eval_baseline" in task,
            "Save an EDD baseline before checking off completed work.", "invalid_evidence")


def check(plan, data):
    task = running_task(plan, data)
    claim_launch(plan, task, ("check", None), data)
    item_id = string(data.get("item_id"), "checklist ID", pattern=ITEM_ID)
    item = next((item for item in task["checklist"] if item["id"] == item_id), None)
    require(item is not None, "Unknown checklist item.", "not_found")
    mark = flag(data, "checked", True)
    if mark:
        require_eval_baseline(task)
    changed = item["checked"] != mark
    item["checked"] = mark
    return task_result(plan, task, remaining=[entry["id"] for entry in task["checklist"] if not entry["checked"]]), changed


def mark_checked(task, value):
    if value == "all":
        ids = [item["id"] for item in task["checklist"]]
    else:
        ids = [string(item, "checklist ID", pattern=ITEM_ID) for item in items(value, "checked")]
    by_id = {item["id"]: item for item in task["checklist"]}
    unknown = sorted(set(ids) - by_id.keys())
    require(not unknown, "Unknown checklist item.", "not_found", unknown=unknown)
    if ids:
        require_eval_baseline(task)
    for item_id in ids:
        by_id[item_id]["checked"] = True


def complete(plan, data):
    """Mark the listed checks and finish the task in one transition. A failure leaves the plan unchanged."""
    task = get_task(plan, data)
    worker = string(data.get("worker"), "worker", single_line=True)
    if task["status"] == "done" and task.get("worker") == worker:
        return repeated_completion(plan, task, data)
    if task["status"] == "pending":
        claim = {"task_id": task["id"], "worker": worker, "parallel": True}
        if "coordinator" in data:
            claim["coordinator"] = data["coordinator"]
        try:
            next_task(plan, claim)
        except PlanError as exc:
            if exc.code == "retired_worker":
                # The retired attempt's evidence and launch never speak for the next one: the retry observes anew.
                sent = {field: value for field, value in data.items() if field not in {"launch_id", "integration"}}
                retry = retry_with_worker("complete", {"key": plan["key"], **sent}, suggested_worker(plan, task))
                retry["request"]["evidence"] = evidence_template(task)
                exc.details.update(next_request=retry, hint="Run the task's verification again with the new worker, "
                                                            "fill next_request's evidence with what you observed, and "
                                                            "send it.")
            raise
    task = running_task(plan, data)
    if delegated_claim(task):
        # A stale brief learns that before any check on its evidence; task_status judges the launch again, unchanged.
        require_coordinator(plan, data.get("coordinator"))
    completing_launch(plan, task, ("complete", None), data)
    mark_checked(task, data.get("checked", []))
    result, _ = task_status(plan, {**data, "status": "done"})
    if "reason" in data:
        task["reason"] = string(data["reason"], "completion reason")
    return result, True


def add_finding(plan, task_id, worker, kind, paths, text):
    findings = plan.setdefault("findings", [])
    for finding in findings:
        if (finding["task_id"], finding["kind"], finding["paths"], finding["text"]) == (task_id, kind, paths, text):
            return finding, False
    finding = {"id": f"F-{len(findings) + 1:03d}", "task_id": task_id, "worker": worker, "kind": kind,
               "paths": paths, "text": text, "at": now().isoformat()}
    findings.append(finding)
    return finding, True


def record_reason(plan, task, worker, label, reason):
    """Keep a retry or block reason as a gotcha so the next brief for the task carries it."""
    text = " ".join(f"{label}: {reason}".split())
    if len(text) > MAX_FINDING_TEXT:
        text = text[:MAX_FINDING_TEXT - 3].rstrip() + "..."
    add_finding(plan, task["id"], worker, "gotcha", task["files"][:MAX_FINDING_PATHS] or ["."], text)


def note(plan, data):
    if "coordinator" in data:
        actor = require_coordinator(plan, data["coordinator"])
        task = get_task(plan, data)
        worker = string(data["worker"], "worker", single_line=True) if "worker" in data else actor
    else:
        task = running_task(plan, data)
        worker = task["worker"]
    claim_launch(plan, task, ("note", None), data)
    kind = choice(data.get("kind"), FINDING_KINDS, "kind")
    paths = sorted({project_path(item, "finding path") for item in items(data.get("paths"), "paths")})
    require(1 <= len(paths) <= MAX_FINDING_PATHS, f"A finding needs 1 to {MAX_FINDING_PATHS} paths.")
    text = string(data.get("text"), "finding text", single_line=True)
    require(len(text) <= MAX_FINDING_TEXT, f"Finding text allows at most {MAX_FINDING_TEXT} characters.")
    finding, created = add_finding(plan, task["id"], worker, kind, paths, text)
    result = task_result(plan, task, finding=finding, created=created)
    preserve = invariants_to_preserve(plan, task) if task["status"] == "in_progress" else []
    if finding in preserve:
        step = claim_step(plan, task)
        if step["command"] == "prepare-edd":
            result["commands"] = {"prepare_edd": step["request"]}
            result["hint"] = (f"Save the EDD baseline with commands.prepare_edd first. Its result returns "
                              f"commands.complete with {finding['id']} in preserved.")
        else:
            result["commands"] = {"complete": step["request"]}
            result["hint"] = (f"complete now needs {finding['id']} in preserved, and so does any edit after this note. "
                              "commands.complete lists it; send it once the invariant still holds.")
    return result, created


def finding_ids(plan, value):
    ids = sorted({string(item, "finding ID", pattern=FINDING_ID) for item in items(value, "preserved")})
    known = {finding["id"] for finding in plan.get("findings", [])}
    unknown = [finding_id for finding_id in ids if finding_id not in known]
    require(not unknown, "preserved lists unknown finding IDs.", unknown=unknown)
    return ids


def rate(value, name):
    if type(value) not in (int, float):
        kind_error(value, name, ["number"])
    require(0 <= value <= 1, f"{name} must be in [0, 1].", field=name)
    return value


def count(value, name, message):
    if type(value) is not int:
        kind_error(value, name, ["integer"])
    require(value >= 2, message, field=name)
    return value


def evidence_for(discipline, data, *, reopened=False):
    """Validate a task's evidence. A task that was done before a drift reopened it may record already_met in place
    of a TDD red run."""
    def exit_result(result, passed, name):
        result = obj(result, name, {"command", "exit_code", "result"})
        exit_code = result.get("exit_code")
        if type(exit_code) is not int:
            kind_error(exit_code, f"{name}.exit_code", ["integer"])
        require(exit_code == 0 if passed else exit_code != 0,
                "Provide the actual exit code for the specified outcome.", field=f"{name}.exit_code")
        string(result.get("result"), f"{name}.result")

    try:
        if discipline == "TDD":
            value = obj(data, "evidence", {"test", "command", "red", "green", "already_met", "revision"})
            string(value.get("test"), "evidence.test")
            string(value.get("command"), "evidence.command")
            if "already_met" in value:
                require(reopened, "already_met applies only to a task that was done before a drift reopened it, "
                                  "whose brief carries reopened. Record the red run: the new test failing an "
                                  "assertion against the code before your change.", field="evidence.already_met")
                require("red" not in value, "Send red or already_met, not both.", field="evidence.red")
                met = obj(value["already_met"], "evidence.already_met", {"command", "exit_code", "result", "reason"})
                if type(met.get("exit_code")) is not int:
                    kind_error(met.get("exit_code"), "evidence.already_met.exit_code", ["integer"])
                require(met["exit_code"] == 0,
                        "already_met records the new test passing on the unchanged code: exit_code 0.",
                        field="evidence.already_met.exit_code")
                string(met.get("result"), "evidence.already_met.result")
                string(met.get("reason"), "evidence.already_met.reason")
            else:
                red = value.get("red")
                if isinstance(red, dict) and red.get("exit_code") == 0 and type(red["exit_code"]) is int:
                    raise PlanError("invalid_evidence", "A red run needs a nonzero exit code from a failing "
                                    "assertion; exit_code 0 means the test passed.",
                                    hint=("If the new test already passes on the unchanged code because it meets the "
                                          "reopened requirement, send already_met {exit_code: 0, result, reason} in "
                                          "place of red." if reopened else
                                          "Run the new test against the original implementation first and record "
                                          "the run in which it fails an assertion."))
                exit_result(red, False, "evidence.red")
            exit_result(value.get("green"), True, "evidence.green")
            if "red" in value and (setup := SETUP_FAILURE.search(value["red"]["result"])):
                raise PlanError("invalid_evidence", f"The red run failed on {setup.group(0)}, before any assertion ran.",
                                hint="Red must fail an assertion: first add a stub that imports and runs but returns "
                                     "a wrong value (for example return 0), run the test, and record that failure.")
        elif discipline == "EDD":
            value = obj(data, "evidence", {"dataset", "graders", "pass_rate", "baseline", "threshold", "runs",
                                           "revision"})
            for field in ("dataset", "graders"):
                string(value.get(field), f"evidence.{field}")
            for field in ("pass_rate", "baseline", "threshold"):
                rate(value.get(field), f"evidence.{field}")
            require(value["pass_rate"] >= value["threshold"] and value["pass_rate"] >= value["baseline"],
                    "Pass rate must meet the threshold and baseline.", field="evidence.pass_rate")
            count(value.get("runs"), "evidence.runs", "Record at least two runs for variance.")
        else:
            value = obj(data, "evidence", {"commands", "revision"})
            commands = items(value.get("commands"), "evidence.commands")
            require(commands, "Provide at least one verification result.", field="evidence.commands")
            for index, command in enumerate(commands):
                exit_result(command, True, f"evidence.commands[{index}]")
                string(command.get("command"), f"evidence.commands[{index}].command")
    except PlanError as exc:
        raise PlanError("invalid_evidence", str(exc), **exc.details) from exc
    return value


def current_evidence(plan, task, data, template):
    """Refuse evidence that does not name the revision it verifies, once a drift reopened the task or the plan.

    Evidence observed before a drift cannot speak for the changed requirement: the refusal carries the template
    with the current revision, which the worker fills from a new run.
    """
    sent = data.get("evidence")
    marked = isinstance(sent, dict) and "revision" in sent
    revision = task_revision(task) if task else plan_requirement_revision(plan)
    expects = bool(task and drifted(task)) or (task is None and revision > 1)
    subject = "the task" if task else "the plan"
    # EDD evidence repeats its new baseline's fields and a rate, so an honest rerun can match the old body; its
    # baseline was dropped at the drift and saved anew, which already ties it to the changed requirement.
    if task and task["discipline"] != "EDD" and evidence_digest(sent) in task.get("reopened", {}).get("discarded", []):
        raise PlanError("stale_evidence", "This evidence repeats the evidence a drift discarded, so it predates the "
                        "change.", revision=revision, commands=template,
                        hint=f"Verify {subject} again against the changed requirement, then send the template in "
                             f"commands with what you observed; it carries \"revision\": {revision}. A body identical "
                             "to the discarded one is refused again: say in each result what you checked against the "
                             "changed requirement.")
    if not (marked or expects):
        return
    if marked and sent["revision"] == revision and type(sent["revision"]) is int:
        return
    if not expects:
        # Only a drifted task names a revision: the template the refusal carries has none, and 1 is the only value.
        raise PlanError("stale_evidence", f"{task['id']} was never drifted, so its evidence names no revision other "
                        "than 1.", revision=revision, commands=template,
                        hint="Send the template in commands with what you observed; its evidence has no revision "
                             "field, so leave revision out.")
    what = f"revision {revision} of {task['id']}" if task else f"revision {revision} of the plan's requirements"
    raise PlanError("stale_evidence", f"This evidence does not name {what}, so it may predate a drift.",
                    revision=revision, commands=template,
                    hint=f"Verify {subject} again, then send the template in commands with what you observed; it "
                         f"already carries \"revision\": {revision}.")


def plan_requirement_revision(plan):
    """1 plus the plan's drifts: the marker final evidence names, which writes other than a drift never move."""
    return 1 + sum(entry["action"] == "drift" for entry in plan["log"])


def integration_text(value):
    """Integration evidence as text. A list of changed files reads as one comma-separated line."""
    if isinstance(value, list):
        require(value, "integration must be nonempty text or a nonempty list of changed files.")
        return ", ".join(string(item, "integration entry", single_line=True) for item in value)
    return string(value, "integration evidence")


def repeated_completion(plan, task, data):
    # A launch_id that is sent is judged even for an inline task: only a launch the task issued may repeat it.
    if delegated_claim(task) or "launch_id" in data:
        completing_launch(plan, task, ("task-status", "done"), data)
    require(task.get("evidence") == data.get("evidence"), "Task already completed with different evidence.",
            "already_done")
    return task_result(plan, task), False


def completing_launch(plan, task, request, data):
    """Judge the launch a completion names: for a delegated claim, the one its brief was issued for, still current."""
    if delegated_claim(task) and not launches.current(task) and task["status"] != "done":
        raise PlanError("routes_exhausted", "Every route of this attempt failed, so no launch can complete it.",
                        commands=claim_recovery(plan, task)[0],
                        hint="Stop the worker, then send commands.orchestrate to requeue the claim; claim and complete "
                             "it inline.")
    return claim_launch(plan, task, request, data)


def task_status(plan, data):
    status = choice(data.get("status"), STATUSES - {"in_progress"}, "status")
    task = get_task(plan, data)
    if status == "done" and task["status"] == "done" and task.get("worker") == data.get("worker"):
        return repeated_completion(plan, task, data)
    task = running_task(plan, data)
    preserved = finding_ids(plan, data.get("preserved", []))
    require(status == "done" or not preserved, "Send preserved only with status done.")
    execution = task.get("execution", {})
    if delegated_claim(task):
        require_coordinator(plan, data.get("coordinator"))
    launch, target = completing_launch(plan, task, ("task-status", status), data)
    if delegated_claim(task):
        if status == "done":
            execution["integration"] = integration_text(data.get("integration"))
        else:
            require(status == "blocked", "Use orchestrate requeue to release a delegated claim.", "wrong_phase")
            require(flag(data, "stopped"), "Confirm that the worker has stopped.", "worker_not_stopped")
    if status == "pending":
        require(flag(data, "stopped"), "Confirm that the previous attempt has stopped.", "worker_not_stopped")
    ensure_coordinator(plan, task["worker"])
    if status == "done":
        # Sent evidence is judged first, so a malformed field is named before the checklist state.
        if "evidence" in data:
            evidence_for(task["discipline"], data["evidence"], reopened="reopened" in task)
        missing = [item["id"] for item in task["checklist"] if not item["checked"]]
        require(not missing, "Complete the checklist before marking done.", "checklist_incomplete", missing=missing)
        # Recording an invariant never confirms it: the recorder may have broken it since, so every one is listed.
        unacknowledged = [finding["id"] for finding in invariants_to_preserve(plan, task) if finding["id"] not in preserved]
        require(not unacknowledged, "Confirm that each overlapping invariant still holds and list its ID in preserved.",
                "invariants_unacknowledged", missing=unacknowledged,
                hint="Send the commands.complete from the note that recorded it, or from next with the same worker "
                     "and coordinator, which lists every invariant to confirm.")
        evidence = evidence_for(task["discipline"], data.get("evidence"), reopened="reopened" in task)
        current_evidence(plan, task, data, claim_recovery(plan, task)[0] if delegated_claim(task)
                         else claim_commands(plan, task))
        if task["discipline"] == "EDD":
            baseline = task.get("eval_baseline")
            require(baseline and all(evidence[field] == baseline[field] for field in baseline),
                    "Use the same suite, metrics and run count as the recorded baseline.", "invalid_evidence")
        task["evidence"] = evidence
        if preserved:
            task["preserved"] = preserved
        if launch is not None and (actual := launches.finish(launch, target)):
            # The completing launch's route ran the task, unless a record names that same launch with another route.
            records = plan.setdefault("delegation_records", {})
            record = records.get(f"{task['id']}/implement")
            if not (record and record.get("launch_id") == launch["id"]):
                records[f"{task['id']}/implement"] = {"actual": actual, "delegation_fallback": None, "reason": None,
                                                      "attempt": launches.attempt_number(task),
                                                      "launch_id": launch["id"]}
    else:
        task["reason"] = string(data.get("reason"), "reason")
        record_reason(plan, task, task["worker"], "Blocked" if status == "blocked" else "Released", task["reason"])
        retire_claim(task)
    task["status"] = status
    if all(item["status"] == "done" for item in plan["tasks"].values()):
        plan["phase"] = "validation" if plan["signals"]["hard"] else "complete"
    return task_result(plan, task), True


def finalize(plan, data):
    require(plan["phase"] == "validation", "Final validation follows completion of all gated SDD tasks.",
            "wrong_phase")
    coordinator = plan.get("orchestration")
    if coordinator and not coordinator.get("implicit"):
        require_coordinator(plan, data.get("coordinator"))
    evidence = evidence_for("verify-only", data.get("evidence"))
    current_evidence(plan, None, data, {"finalize": {"key": plan["key"], "evidence": finalize_evidence(plan),
                                                     **({"coordinator": coordinator["id"]} if coordinator
                                                        and not coordinator.get("implicit") else {})}})
    ensure_coordinator(plan)
    plan["final_evidence"] = evidence
    plan["phase"] = "complete"
    audit(plan, "finalize", "Validated gated SDD acceptance")
    return progress_result(plan), True


def finalize_evidence(plan):
    """The final validation template; once the plan drifted, it names the plan revision it validates."""
    revision = plan_requirement_revision(plan)
    marker = {"revision": revision} if revision > 1 else {}
    return {"commands": [{"command": None, "exit_code": None, "result": None}], **marker}


def approve(plan, data):
    phase = choice(data.get("phase"), {"requirements", "design", "drift"}, "phase")
    if phase == "drift":
        task = get_task(plan, data)
        require(approvable_drift(plan, task["id"]) and plan["phase"] in {"tasks", "ready"},
                "Approve a drift once its owed revision is recorded and the requirements and design gates it "
                "reopened are approved.", "wrong_phase")
        resume_drift(plan, task)
    else:
        require(plan["phase"] == phase, "This approval does not match the current phase.", "wrong_phase")
        field = phase if phase == "design" else "requirements"
        require(plan["spec"].get(field) and (phase == "design" or plan["spec"].get("acceptance")),
                "Provide the phase deliverables before requesting approval.", "wrong_phase")
        plan["phase"] = "design" if phase == "requirements" else ("ready" if plan["tasks"] else "tasks")
    audit(plan, "approve", phase if phase != "drift" else f"drift {data['task_id']}")
    return progress_result(plan), True


def promote(plan, hard):
    plan["strategy"] = "SDD"
    plan["signals"]["hard"] = sorted(set(plan["signals"]["hard"]) | set(hard))
    plan["spec"].pop("design", None)
    plan["phase"] = "requirements"


# Fields a drift may change on its task. Its discipline, dependencies and delegation stay: a different kind of work
# is a separate task, added with revise.
DRIFT_TASK = {"title", "requirements", "checklist", "files", "context", "verify"}


def drift_task(value):
    patch = obj(value, "task", DRIFT_TASK)
    require(patch, "Send the task fields the drift changes, or leave task out.", field="task", allowed=sorted(DRIFT_TASK))
    parse = {"title": lambda item, name: string(item, name, single_line=True), "requirements": requirements,
             "checklist": checklist_items, "context": task_context, "verify": task_verify,
             "files": lambda item, name: sorted({project_path(path, f"{name}[{index}]")
                                                 for index, path in enumerate(items(item, name))})}
    return {field: parse[field](content, f"task.{field}") for field, content in patch.items()}


def drift_request(plan, task, data):
    """The drift request a refusal names: the caller's fields plus the actor fields this task's state needs."""
    request = {"key": plan["key"], "task_id": task["id"], "reason": data.get("reason")}
    request.update({field: data[field] for field in ("hard", "spec", "task") if field in data})
    if task["status"] == "in_progress":
        if delegated_claim(task):
            request.update(coordinator=plan["orchestration"]["id"], stopped=None)
            if launch_id := launches.current_id(task):
                request["launch_id"] = launch_id
        else:
            request["worker"] = task["worker"]
    return {"command": "drift", "request": request}


def drift_template(plan, task):
    """A drift request with every change field a caller fills, for errors that point a spec change at drift."""
    step = drift_request(plan, task, {"spec": {"requirements": None, "acceptance": None},
                                      "task": {"requirements": None, "checklist": None}})
    return step["request"]


def drift_actor(plan, task, data):
    """Only the holder of a claim, or its coordinator once a delegated worker stopped, may change its task. A sent
    launch_id is judged first in every task state: only a running claim's live launch can name one."""
    try:
        launches.named(plan, task, ("drift", None), data)
        if task["status"] != "in_progress":
            return
        if delegated_claim(task):
            require(flag(data, "stopped"), "Confirm that the worker has stopped.", "worker_not_stopped",
                    hint="Stop the delegated worker, then resend next_request with stopped: true.")
            require_coordinator(plan, data.get("coordinator"))
        elif "coordinator" in data:
            require_coordinator(plan, data["coordinator"])
        else:
            running_task(plan, data)
    except PlanError as exc:
        exc.details.setdefault("next_request", drift_request(plan, task, data))
        raise


def drift(plan, data):
    """Change a task's spec or definition in one step, whatever its state, and gate the change as its plan requires.

    A claimed task loses its claim and a done task its evidence, so no earlier work speaks for the changed task. An
    ungated plan resumes the task at once. A gated plan re-approves what changed: requirements, then design, then the
    drift itself. A hard drift of an approved spec owes new requirements before their approval (owed).
    """
    require(plan["phase"] != "complete", "A completed plan is read-only.", "wrong_phase")
    task = get_task(plan, data)
    reason = string(data.get("reason"), "drift reason")
    hard = enum_list(data.get("hard", []), HARD, "hard")
    spec = spec_fields(data.get("spec", {}))
    patch = drift_task(data["task"]) if "task" in data else {}
    drift_actor(plan, task, data)
    before = dict(plan["spec"])
    previous = plan["drifts"].get(task["id"])
    reopened = requirements_at(plan)
    task_requirements_changed = "requirements" in patch and patch["requirements"] != task["requirements"]
    was_done = task["status"] == "done"
    discarded = task.get("evidence")
    if task["status"] in {"in_progress", "done"}:
        retire_claim(task)
        for field in ("evidence", "preserved"):
            task.pop(field, None)
    # A baseline measured before the change cannot speak for the changed requirement: the next attempt measures anew.
    task.pop("eval_baseline", None)
    task.update(patch)
    reset_checklist(task)
    mark_drift(task, reason, was_done, discarded)
    task.update(status="blocked", reason=reason)
    if plan["phase"] == "validation":
        plan["phase"] = "ready"
    plan["spec"].update(spec)
    was_gated = bool(plan["signals"]["hard"])
    requirements_changed = spec_view(plan["spec"], REQUIREMENTS_VIEW) != spec_view(before, REQUIREMENTS_VIEW)
    if hard and not was_gated:
        # Promotion gates the whole spec anew: the user approves requirements and design before the drift.
        promote(plan, hard)
    elif hard:
        plan["signals"]["hard"] = sorted(set(plan["signals"]["hard"]) | set(hard))
    owes = []
    # A gated spec must cover what changed: a hard drift or new task requirements owe changed spec requirements.
    if was_gated and not requirements_changed and (hard or task_requirements_changed
                                                   or previous and "requirements" in owed(plan, previous)):
        owes.append("requirements")
    elif plan["spec"] == before and not patch and not (hard and not was_gated):
        owes.append("change")
    if was_gated and (requirements_changed or owes == ["requirements"]):
        plan["phase"] = "requirements"
        if "design" not in spec:
            plan["spec"].pop("design", None)
    elif was_gated and spec_view(plan["spec"], DESIGN_VIEW) != spec_view(before, DESIGN_VIEW) \
            and plan["phase"] in {"tasks", "ready"}:
        plan["phase"] = "design"
    change = {"reason": reason, "hard": sorted(set(hard) | set(previous["hard"] if previous else [])),
              "gated": bool(plan["signals"]["hard"]), "unrevised": owes}
    if owes == ["requirements"]:
        # The requirements as this drift found them. An earlier drift's older snapshot would let the requirements
        # that drift asked for answer this one too; while it still owes, both snapshots are the same.
        change["requirements_at"] = reopened
    plan["drifts"][task["id"]] = change
    if not change["gated"] and not owes:
        resume_drift(plan, task)
    audit(plan, "drift", f"{task['id']} {reason}")
    dependents = sorted(other["id"] for other in plan["tasks"].values() if task["id"] in other["depends"])
    result = {**progress_result(plan), **({"dependents": dependents} if dependents else {})}
    started = record_dependent_checks(plan, task, dependents)
    if started:
        # A done dependent stays done: its evidence verified its own requirements, which this drift did not change.
        # A running one keeps its claim. Both stay listed in dependent_checks until each is drifted.
        done = [tid for tid in started if plan["tasks"][tid]["status"] == "done"]
        running = [tid for tid in started if tid not in done]
        parts = []
        if done:
            parts.append(f"{', '.join(done)} {'is' if len(done) == 1 else 'are'} done")
        if running:
            parts.append(f"{', '.join(running)} {'is' if len(running) == 1 else 'are'} in progress on the old "
                         f"{task['id']}")
        result["hint"] = (f"{' and '.join(parts)}: check each against this change, and drift each one it breaks, so "
                          "it is redone at a new revision. dependent_checks in status lists them until then.")
    return result, True


def mark_drift(task, reason, was_done, discarded):
    """Raise the task's revision. A task done before, or already reopened, reads as reopened and keeps a digest of
    each evidence body a drift discarded; any other reads as revised and must record a red run."""
    revision = task_revision(task) + 1
    if was_done or "reopened" in task:
        digests = list(task.get("reopened", {}).get("discarded", []))
        if discarded is not None:
            digests.append(evidence_digest(discarded))
        task.pop("revised", None)
        task["reopened"] = {"revision": revision, "reason": reason, **({"discarded": digests} if digests else {})}
    else:
        task["revised"] = {"revision": revision, "reason": reason}


def record_dependent_checks(plan, task, dependents):
    """Keep the done and running dependents of a drifted task until each is drifted itself; return those of this
    drift. A drifted task is redone, so it no longer needs a check of its own."""
    checks = plan.setdefault("dependent_checks", {})
    checks.pop(task["id"], None)
    started = [tid for tid in dependents if plan["tasks"][tid]["status"] in {"done", "in_progress"}]
    for tid in started:
        checks[tid] = sorted(set(checks.get(tid, [])) | {task["id"]})
    if not checks:
        plan.pop("dependent_checks")
    return started


def dependent_checks(plan):
    """The dependents still to check against a drift, for every plan result while any remain."""
    checks = []
    for tid, sources in sorted(plan.get("dependent_checks", {}).items()):
        status = plan["tasks"][tid]["status"]
        checks.append({"id": tid, "status": status, "drifted": sources,
                       "check": f"{tid} was {'done' if status == 'done' else 'started'} before {', '.join(sources)} "
                                f"drifted. Check it against that change; drift {tid} if the change breaks it."})
    return checks


def resume_drift(plan, task):
    del plan["drifts"][task["id"]]
    task["status"] = "pending"
    task.pop("reason", None)
    reset_checklist(task)


PATCH_ONLY = {"key", "storage", "patch_tasks", "reason", "expected_revision"}


def drift_commands(plan, data):
    """The drift request for the task a revise names, so a change of that task's definition goes through drift.
    A request that names no task gets none: guessing one could end an unrelated claim."""
    named = data.get("task_id") if isinstance(data, dict) else None
    task = plan["tasks"].get(named) if isinstance(named, str) else None
    return {"drift": drift_template(plan, task)} if task and plan["phase"] != "complete" else {}


def to_drift(plan, data, message, code="invalid_request", **details):
    offered = drift_commands(plan, data)
    hint = ("Change this task's requirements or checklist, or its spec while it is claimed, with drift: fill "
            "commands.drift and send it." if offered else
            "To change one task's spec, requirements or checklist, send drift with its task_id.")
    return PlanError(code, message, **({"commands": offered} if offered else {}), hint=hint, **details)


def task_patches(plan, value):
    patches = {}
    for index, entry in enumerate(items(value, "patch_tasks")):
        at = f"patch_tasks[{index}]"
        extra = sorted(entry.keys() - {"id", "context", "verify"}) if isinstance(entry, dict) else []
        if extra:
            raise to_drift(plan, {"task_id": entry.get("id")}, "patch_tasks changes only context and verify.",
                           fields=extra)
        patch = obj(entry, at, {"id", "context", "verify"})
        task_id = string(patch.get("id"), f"{at}.id", pattern=TASK_ID)
        require(task_id in plan["tasks"] and plan["tasks"][task_id]["status"] != "done",
                "Patch only existing unfinished tasks.", task_id=task_id)
        require(task_id not in patches, "Patch each task once per revision.", task_id=task_id)
        require(patch.keys() & {"context", "verify"}, "Send context or verify in each task patch.", task_id=task_id)
        patches[task_id] = {**({"context": task_context(patch["context"], f"{at}.context")} if "context" in patch else {}),
                            **({"verify": task_verify(patch["verify"], f"{at}.verify")} if "verify" in patch else {})}
    return patches


def apply_patches(plan, value):
    for task_id, fields in task_patches(plan, value).items():
        plan["tasks"][task_id].update(fields)


def revise(plan, data):
    require(plan["phase"] != "complete", "A completed plan is read-only.", "wrong_phase")
    reason = string(data.get("reason", "Updated plan"), "reason")
    if "patch_tasks" in data and data.keys() <= PATCH_ONLY:
        # Context and verify hints never change claims, phases, or dependencies, so they skip those gates.
        require(data["patch_tasks"], "Provide at least one task patch.")
        apply_patches(plan, data["patch_tasks"])
        audit(plan, "revise", reason)
        return {**progress_result(plan), **pending_warnings(plan)}, True
    patch = spec_fields(data.get("spec", {}))
    promote_for = enum_list(data.get("hard", []), HARD, "hard")
    values = items(data.get("tasks", []), "tasks")
    updates = items(data.get("replace_tasks", []), "replace_tasks")
    # Judge every task object's shape first, so a malformed field is named before a state check such as busy.
    for field, entries in (("tasks", values), ("replace_tasks", updates)):
        for index, entry in enumerate(entries):
            parse_task(entry, f"{field}[{index}]")
    if "patch_tasks" in data:
        task_patches(plan, data["patch_tasks"])
    tid = data.get("task_id")
    if plan["phase"] == "validation":
        require(values and data.get("reason"), "Add corrective tasks and the observed validation failure.", "wrong_phase")
        plan["phase"] = "ready"
    require(patch or values or updates or tid or promote_for or data.get("patch_tasks"),
            "Provide a spec or task revision.")
    scoped_repair = (tid and not (patch or values or promote_for)
                     and get_task(plan, data)["status"] == "blocked" and tid not in plan["drifts"]
                     and all(obj(entry, "replacement task").get("id") == tid for entry in updates))
    if not scoped_repair and any(t["status"] == "in_progress" for t in plan["tasks"].values()):
        raise to_drift(plan, data, "Release or finish claimed work before revising the whole plan.", "busy")
    if promote_for:
        if plan["strategy"] != "ODD":
            raise to_drift(plan, data, "Explicit promotion applies to ODD plans. A hard change of a task goes "
                                       "through drift with hard.", "wrong_phase")
        if plan["waves"]:
            require("decision" in plan["waves"][-1], "Close the wave with evidence before promoting the plan.", "wrong_phase")
        promote(plan, promote_for)
    unchanged_requirements(plan, patch)
    changed = {field for field, value in patch.items() if plan["spec"].get(field) != value}
    if plan["signals"]["hard"]:
        # Each approval covers its section of the spec: changing an approved field reopens that gate.
        if changed & set(REQUIREMENTS_VIEW) and plan["phase"] != "requirements":
            plan["spec"].pop("design", None)
            plan["phase"] = "requirements"
        if "design" in patch:
            require(plan["phase"] in {"design", "tasks", "ready"},
                    "Approve requirements before proposing a design.", "wrong_phase")
            plan["phase"] = "design"
        elif changed & set(DESIGN_VIEW) and plan["phase"] in {"tasks", "ready"}:
            plan["phase"] = "design"
        if values or updates:
            require(plan["phase"] in {"tasks", "ready"}, "Approve the design before writing tasks.", "wrong_phase")
    require(not (plan["phase"] == "exploration" and (values or updates)),
            "Use converge to turn exploration into tasks.", "wrong_phase")
    task = get_task(plan, data) if tid else None
    if task and task["id"] in plan["drifts"]:
        if not patch:
            raise to_drift(plan, data, "A drifted task resumes once its change is recorded. Send the change with drift.")
    elif task and task["status"] != "blocked":
        raise to_drift(plan, data, "Only a blocked task can be reopened. Change a pending, claimed or done task with "
                                   "drift.", "wrong_phase")
    elif task:
        task["status"] = "pending"
        task.pop("reason", None)
        reset_checklist(task)
    plan["spec"].update(patch)
    if patch:
        # A spec revision is the change every open drift that owes one was waiting for.
        for task_id, change in list(plan["drifts"].items()):
            change["unrevised"] = [section for section in change["unrevised"] if section != "change"]
            if not change["gated"] and not owed(plan, change):
                resume_drift(plan, plan["tasks"][task_id])
    if updates:
        existing = dict(plan["tasks"])
        for index, entry in enumerate(updates):
            task_id = string(obj(entry, f"replace_tasks[{index}]").get("id"), f"replace_tasks[{index}].id",
                             pattern=TASK_ID)
            require(task_id in existing and existing[task_id]["status"] != "done",
                    "Replace only existing unfinished tasks.", field=f"replace_tasks[{index}].id", task_id=task_id)
            guard_replacement(plan, existing[task_id], entry, f"replace_tasks[{index}]")
            del existing[task_id]
        labels = [f"replace_tasks[{index}]" for index in range(len(updates))] + \
                 [f"tasks[{index}]" for index in range(len(values))]
        updated = build_tasks([*updates, *values], existing, labels)
        for entry in updates:
            task_id = entry["id"]
            old = plan["tasks"][task_id]
            for field in (*launches.HISTORY, "reopened"):
                if field in old:
                    updated[task_id][field] = old[field]
            if "eval_baseline" in old:
                require(updated[task_id]["discipline"] == "EDD",
                        "Keep the fixed EDD baseline and discipline. Define a separate task for a different evaluation.")
                updated[task_id]["eval_baseline"] = old["eval_baseline"]
        for task_id in plan["drifts"].keys() & updated.keys():
            updated[task_id].update(status="blocked", reason=plan["drifts"][task_id]["reason"])
        original_order = dict.fromkeys([*plan["tasks"], *updated])
        plan["tasks"] = {task_id: updated[task_id] for task_id in original_order}
    elif values:
        plan["tasks"] = build_tasks(values, plan["tasks"])
    if (values or updates) and plan["phase"] == "tasks":
        plan["phase"] = "ready"
    apply_patches(plan, data.get("patch_tasks", []))
    audit(plan, "revise", reason)
    return {**progress_result(plan), **pending_warnings(plan)}, True


def unchanged_requirements(plan, patch):
    """Refuse requirements that leave a drift owing them: the drift waits for requirements that differ from the ones
    it reopened, so resending those would only repeat the same proposal."""
    if not patch.keys() & {"requirements", "acceptance"}:
        return
    after = {field: patch.get(field, plan["spec"].get(field)) for field in ("requirements", "acceptance")}
    owing = sorted(task_id for task_id, change in plan["drifts"].items() if "requirements" in owed(plan, change)
                   and same_requirements(after, change.get("requirements_at")))
    if owing:
        found = plan["drifts"][owing[0]].get("requirements_at") or {}
        raise PlanError("requirements_unchanged",
                        f"The requirements must differ from the ones the drift of {', '.join(owing)} reopened; these "
                        "say the same, repeats and order aside.", tasks=owing, reopened_requirements=found,
                        next_request={"command": "revise", "request": {"key": plan["key"], "spec": {
                            "requirements": None, "acceptance": None}, "reason": None}},
                        hint="Write requirements and acceptance that cover the change the drift reported: add or "
                             "reword at least one requirement or scenario. reopened_requirements shows the old ones.")


def guard_replacement(plan, task, entry, at):
    """replace_tasks may reword an unapproved, undrifted task. On a gated plan, or for a task a drift changed or is
    changing, its requirements and checklist change only through drift, which re-gates them, and its discipline stays:
    a different kind of work is a separate task."""
    if not (plan["signals"]["hard"] or task["id"] in plan["drifts"] or drifted(task)):
        return
    changed = []
    if "requirements" in entry and requirements(entry["requirements"], f"{at}.requirements") != task["requirements"]:
        changed.append("requirements")
    if "checklist" in entry and [(item["id"], item["text"]) for item in checklist_items(entry["checklist"], f"{at}.checklist")] \
            != [(item["id"], item["text"]) for item in task["checklist"]]:
        changed.append("checklist")
    if "discipline" in entry and discipline(entry["discipline"], f"{at}.discipline") != task["discipline"]:
        changed.append("discipline")
    if changed:
        raise to_drift(plan, {"task_id": task["id"]},
                       f"{task['id']} is approved or drifted: change its requirements or checklist with drift, which "
                       "re-gates them; its discipline stays, so add a separate task for another kind of work.",
                       fields=sorted(changed))


def open_wave(plan, data):
    require(plan["phase"] == "exploration", "Waves require an ODD plan in exploration.", "wrong_phase")
    if plan["waves"]:
        require("decision" in plan["waves"][-1], "Close the current wave first.", "wrong_phase")
    require(len(plan["waves"]) < MAX_WAVES, "Ask the user how to proceed or promote to SDD.", "escalate")
    wave = {
        "number": len(plan["waves"]) + 1, "opened_at": now().isoformat(), "probes": [],
        "hypothesis": string(data.get("hypothesis"), "hypothesis"),
        "criterion": string(data.get("criterion"), "observable confirmation or rejection criterion"),
    }
    ensure_coordinator(plan)
    plan["waves"].append(wave)
    return {"wave": wave}, True


USER_GATE = ("A user must approve this step. Send it only when the user approved it or the brief explicitly "
             "authorizes approvals; otherwise stop and report the pending gate.")
ESCALATE_HINT = ('Escalating needs the user: ask how to proceed. With their approval, send the escalate revise with '
                 '"hard": ["requested-spec"], plus any other hard signal that applies, and their decision as "reason"; '
                 'the plan becomes a gated SDD plan at requirements.')


def wave_budget(plan):
    """How many more waves exploration accepts; once none remain, how to escalate, and after a kept wave the
    escalation it also offers, for evidence that supports no task. Every view of the state carries it, refusals
    included."""
    if plan["phase"] != "exploration":
        return {}
    remaining = MAX_WAVES - len(plan["waves"])
    budget = {"waves_remaining": remaining}
    if remaining == 0 and "decision" in plan["waves"][-1]:
        budget["hint"] = ESCALATE_HINT
    if remaining == 0 and plan["waves"][-1].get("decision") == "keep":
        budget["commands"] = {"escalate": {"command": "revise", "request": {"key": plan["key"], "hard": None,
                                                                            "reason": None}}}
    return budget


def active_wave(plan):
    require(plan["phase"] == "exploration" and plan["waves"] and "decision" not in plan["waves"][-1],
            "There is no open wave.", "wrong_phase")
    return plan["waves"][-1]


def probe_wave(plan, data):
    wave = active_wave(plan)
    if "probe_id" in data:
        number = data["probe_id"]
        require(type(number) is int and 1 <= number <= len(wave["probes"]), "Unknown probe.", "not_found")
        probe = wave["probes"][number - 1]
        require("evidence" not in probe, "This probe already has evidence.")
        probe["evidence"] = string(data.get("evidence"), "probe evidence")
    else:
        require(len(wave["probes"]) < MAX_PROBES and not wave_expired(wave),
                "Close the wave with evidence and a decision.", "budget_exceeded")
        number = len(wave["probes"]) + 1
        wave["probes"].append({"id": number, "probe": string(data.get("probe"), "probe")})
    ensure_coordinator(plan)
    return {"probe_id": number, "remaining": MAX_PROBES - len(wave["probes"])}, True


def close_wave(plan, data):
    wave = active_wave(plan)
    evidence = string(data.get("evidence"), "wave evidence")
    decision = choice(data.get("decision"), {"keep", "kill", "pivot"}, "decision")
    require(all("evidence" in probe for probe in wave["probes"]),
            "Record the outcome of each reserved probe, including failed or interrupted probes.")
    ensure_coordinator(plan)
    wave.update(decision=decision, evidence=evidence, closed_at=now().isoformat())
    audit(plan, "wave-close", f"Wave {wave['number']} {decision}")
    result = {"wave": wave, **wave_budget(plan)}
    remaining = result["waves_remaining"]
    if remaining == 0 and decision == "keep":
        # A kept last wave either converges to tasks or, without actionable work, escalates like a killed one.
        result["hint"] = ("No waves remain. Send next_request (converge) with the tasks the kept evidence supports. "
                          "If it supports none, escalate with commands.escalate. " + ESCALATE_HINT)
    elif remaining == 0:
        result["hint"] = "No waves remain. Escalate with next_request. " + ESCALATE_HINT
    return result, True


def converge(plan, data):
    require(plan["phase"] == "exploration", "Only an exploring ODD plan can converge.", "wrong_phase")
    require(not plan["waves"] or "decision" in plan["waves"][-1],
            "Close the current wave with evidence first.", "wrong_phase")
    # Spent waves without a kept one leave no evidence for tasks: the user decides through the escalation (odd.md).
    require(len(plan["waves"]) < MAX_WAVES or plan["waves"][-1]["decision"] == "keep",
            "No waves remain and the last wave was not kept, so nothing supports tasks yet: stop and ask the user.",
            "escalate", next_request={"command": "revise", "request": {"key": plan["key"], "hard": None, "reason": None}},
            user_gate={"action": "escalate", "rule": USER_GATE}, waves_remaining=0, hint=ESCALATE_HINT)
    evidence = string(data.get("evidence"), "convergence evidence")
    tasks = build_tasks(data.get("tasks"), plan["tasks"])
    require(tasks, "Converge to at least one actionable task.")
    plan["tasks"] = tasks
    plan["phase"] = "ready"
    audit(plan, "converge", evidence)
    return {**progress_result(plan), **pending_warnings(plan)}, True
