#!/usr/bin/env python3
"""JSON interface for Quantum Planning. Input is one object on stdin or --json."""
import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.dont_write_bytecode = True

from plan_delegate import ACTIONS as DELEGATE_ACTIONS, claim_and_route, delegate
from plan_domain import (
    check, choice, claim_commands, claim_recovery, close_wave, complete, converge, delegated_claim, dependent_checks,
    discipline, drift, drift_commands, finalize, flag, init, note, obj, pending_warnings, prepare_edd, open_wave, probe_wave,
    progress_result, require, revise, signals, strategy, string, task_status, upgrade_drifts, wave_budget, USER_GATE,
)
from plan_launch import SCOPED, upgrade as upgrade_launches
from plan_orchestrate import (
    ACTION_LISTS, ACTIONS as ORCHESTRATE_ACTIONS, approve, execution_status, next_request, orchestrate,
)
from plan_store import KEY, STORAGE_HELP, PlanError, Store, canonical, now, render

COMMANDS = {
    "classify": {"key", "signals", "unit"},
    "protocol": {"key", "discipline"},
    "init": {"key", "title", "signals", "spec", "tasks"},
    "resume": set(),
    "progress": {"key"},
    "spec": {"key", "section"},
    "next": {"key", "worker", "parallel", "task_id", "coordinator", "delegated", "capabilities", "available"},
    "orchestrate": {"key", "action", "coordinator", "mode", "successor", "previous", "stopped", "reason",
                    "task_id", "worker", "run_id", "launch_id", "timeout_seconds", "bounded_wait"},
    "check": {"key", "task_id", "item_id", "worker", "checked", "launch_id"},
    "complete": {"key", "task_id", "worker", "coordinator", "checked", "evidence", "preserved", "integration", "reason",
                 "launch_id"},
    "prepare-edd": {"key", "task_id", "worker", "baseline", "launch_id"},
    "finalize": {"key", "evidence", "coordinator"},
    "task-status": {"key", "task_id", "worker", "status", "evidence", "reason", "coordinator", "integration", "stopped",
                    "preserved", "launch_id"},
    "note": {"key", "task_id", "worker", "coordinator", "kind", "paths", "text", "launch_id"},
    "drift": {"key", "task_id", "worker", "hard", "reason", "spec", "task", "coordinator", "stopped", "launch_id"},
    "revise": {"key", "task_id", "spec", "tasks", "replace_tasks", "patch_tasks", "hard", "reason",
               "expected_revision"},
    "approve": {"key", "phase", "task_id"},
    "wave-open": {"key", "hypothesis", "criterion"},
    "wave-probe": {"key", "probe", "probe_id", "evidence"},
    "wave-close": {"key", "decision", "evidence"},
    "converge": {"key", "evidence", "tasks"},
    "delegate": {"key", "task_id", "scope", "action", "role", "slots", "available", "capabilities", "supported",
                 "reason", "actual", "implementer", "parallel_candidates",
                 "candidate", "failure", "retry_after_seconds", "launch_id", "coordinator"},
    "gc": set(),
    "render": {"key"},
    "commands": set(),
}
# Every request about one plan may carry the revision it was based on; a plan that moved since refuses it before any
# change (stale_revision). Reads accept it too, so one rule covers every command.
for _command, _fields in COMMANDS.items():
    if "key" in _fields and _command not in {"init", "classify", "protocol"}:
        _fields.add("expected_revision")
del _command, _fields
# The JSON kinds each request field accepts, checked before anything else reads the request. A field not listed here
# is text; evidence is an object for a task or a plan and text for an exploration. No field accepts null: leave an
# optional field out instead. Values below the top level are checked by the operation that parses them.
OBJECT, ARRAY, BOOLEAN, INTEGER, TEXT = ("object",), ("array",), ("boolean",), ("integer",), ("string",)
FIELD_KINDS = {
    **dict.fromkeys(("signals", "unit", "spec", "task", "baseline", "capabilities", "actual", "implementer",
                     "candidate"), OBJECT),
    **dict.fromkeys(("tasks", "replace_tasks", "patch_tasks", "hard", "paths", "preserved", "available",
                     "parallel_candidates"), ARRAY),
    **dict.fromkeys(("parallel", "delegated", "stopped", "bounded_wait", "supported"), BOOLEAN),
    **dict.fromkeys(("timeout_seconds", "expected_revision", "probe_id", "slots", "retry_after_seconds"), INTEGER),
    "checked": ("string", "array"), "integration": ("string", "array"),
}
EVIDENCE_OBJECT = {"complete", "task-status", "finalize"}
# Fields whose kind differs by command: check marks one item true or false; complete takes "all" or item IDs.
COMMAND_KINDS = {("check", "checked"): BOOLEAN}
JSON_KINDS = {"string": str, "boolean": bool, "integer": int, "number": float, "object": dict, "array": list}


def field_kinds(command, field):
    """The JSON kinds a field of command accepts, or None when the command has no such field."""
    if field == "storage" and "key" in COMMANDS[command] and command != "init":
        return TEXT
    if field not in COMMANDS[command]:
        return None
    if field == "evidence":
        return OBJECT if command in EVIDENCE_OBJECT else TEXT
    return COMMAND_KINDS.get((command, field)) or FIELD_KINDS.get(field, TEXT)


def json_kind(value):
    return next((name for name, kind in JSON_KINDS.items() if type(value) is kind), "null")


def check_kinds(command, data):
    """Refuse a top-level field of the wrong JSON kind with its name, before any operation reads it."""
    for field in sorted(data):
        kinds = field_kinds(command, field)
        found = json_kind(data[field])
        if kinds is not None and found not in kinds:
            # A null is usually a template placeholder sent unfilled, so the refusal says to fill it.
            absent = (" A null in a template is a placeholder: fill it with an observed value, as the fill table in "
                      "references/execute.md says, or leave out an optional field you have no value for."
                      if found == "null" else "")
            raise PlanError("invalid_request", f"{field} must be {' or '.join(kinds)}, not {found}.{absent}",
                            field=field, expected=list(kinds), found=found)


# Fields every request of the command needs. Conditional fields are checked by the operation itself.
REQUIRED = {
    "protocol": {"discipline"}, "init": {"key", "title", "spec"}, "spec": {"section"},
    "check": {"task_id", "item_id", "worker"}, "complete": {"task_id", "worker", "evidence"},
    "prepare-edd": {"task_id", "worker", "baseline"}, "finalize": {"evidence"},
    "task-status": {"task_id", "worker", "status"}, "note": {"task_id", "kind", "paths", "text"},
    "drift": {"task_id", "reason"}, "approve": {"phase"}, "wave-open": {"hypothesis", "criterion"},
    "wave-close": {"decision", "evidence"}, "converge": {"evidence", "tasks"},
}
# Fields one variant of a command needs: command -> (selecting field, its default, {value: fields}). stopped
# stays out: leaving it off fails with worker_not_stopped or coordinator_not_stopped, which callers branch on.
VARIANT_REQUIRED = {
    "orchestrate": ("action", "status", {
        "start": {"coordinator"}, "handoff": {"coordinator", "successor", "reason"},
        "takeover": {"coordinator", "previous", "reason"},
        "track": {"coordinator", "task_id", "run_id", "launch_id"},
        "cancel-requested": {"coordinator", "task_id", "worker", "run_id"},
        "requeue": {"coordinator", "task_id", "worker", "reason"},
    }),
    "delegate": ("action", "resolve", {"launch-failed": {"candidate", "failure"},
                                       "defer": {"role", "candidate", "failure"},
                                       "record": {"role"}, "authorize_ultra": {"slots"}}),
    "approve": ("phase", None, {"drift": {"task_id"}}),
}
PURPOSE = {
    "classify": "Route signals to SDD/ODD and a unit to a discipline",
    "protocol": "Evidence JSON schema for a discipline",
    "init": "Create a plan",
    "resume": "List open plans with state and next_action",
    "progress": "Counts, blockers and next_action",
    "spec": "Read a spec section",
    "next": "Claim and brief a task; delegated plus capabilities also routes",
    "orchestrate": "Coordinator status, start, track, requeue, handoff",
    "check": "Mark one checklist item",
    "complete": "Mark checks and finish a task in one call",
    "prepare-edd": "Fix the EDD baseline before work",
    "finalize": "Close a gated SDD plan after acceptance",
    "task-status": "Set done, blocked or pending",
    "note": "Record a finding for later briefs",
    "drift": "Change a task's spec, requirements or checklist",
    "revise": "Change spec or tasks, patch context or verify",
    "approve": "Record user approval of a phase or drift",
    "wave-open": "Open an ODD wave",
    "wave-probe": "Reserve a probe or record its evidence",
    "wave-close": "Close a wave with a decision",
    "converge": "Turn exploration into tasks",
    "delegate": "Resolve, record, defer or report a failed launch",
    "gc": "Remove expired plans",
    "render": "Refresh generated Markdown",
    "commands": "This catalog",
}
MUTATIONS = {
    "approve": approve, "check": check, "complete": complete, "note": note, "prepare-edd": prepare_edd,
    "finalize": finalize, "task-status": task_status, "drift": drift, "revise": revise,
    "wave-open": open_wave, "wave-probe": probe_wave, "wave-close": close_wave, "converge": converge,
}
# Each request's handler by (command, variant): the variant is its action, or its status for task-status.
# plan_launch.SCOPED and UNSCOPED name rows of this table; test_launch_scope proves they cover every handler that
# moves a launch or a claim's execution.
HANDLERS = {
    **{(command, None): handler for command, handler in MUTATIONS.items() if command != "task-status"},
    **{("task-status", status): task_status for status in ("done", "blocked", "pending")},
    ("next", None): claim_and_route,
    **{("orchestrate", action): handler for action, handler in ORCHESTRATE_ACTIONS.items()},
    **{("delegate", action): handler for action, handler in DELEGATE_ACTIONS.items()},
}
# Every key that names a launch, at any depth. Only a top-level launch_id on a SCOPED row can name one.
LAUNCH_FIELD = re.compile(r"(?:.*_)?launch_id\Z")
# An error carries one of these, so its reader knows the next request or that nothing can be sent now.
RECOVERY = ("commands", "next_request", "stop")
OFFERED_ESCALATION = ("A user must approve commands.escalate: send it only when the user approved it or the brief "
                      "explicitly authorizes approvals. next_request, the converge, needs no approval: send it when "
                      "the kept evidence supports tasks.")
STALE_AFTER = timedelta(hours=48)
STATES = {"finalize": "awaiting_finalize", "approve_requirements": "awaiting_approval",
          "approve_design": "awaiting_approval", "approve_drift": "awaiting_approval", "escalate": "awaiting_approval"}
# Actions that only a plan owner can take, so a plan with nothing running is blocked on them.
OWNER_REPAIRS = {"revise_blocked", "revise_spec"}


def describe(path, plan, storage):
    return {"key": plan["key"], "title": plan["title"], "storage": storage, "path": str(path),
            "strategy": plan["strategy"], "phase": plan["phase"], "revision": plan["revision"],
            **({"coordinator": plan["orchestration"]} if "orchestration" in plan else {})}


def command_catalog():
    commands = {name: {"required": sorted(REQUIRED.get(name, set())),
                       "optional": sorted(fields - REQUIRED.get(name, set()) - {"key", "expected_revision"}),
                       "purpose": PURPOSE[name]}
                for name, fields in COMMANDS.items()}
    return {"usage": "plan.py COMMAND --json OBJECT, or OBJECT on stdin. Plan commands take key; all but init take "
                     "storage and expected_revision.", "commands": commands}


def upgrade(plan, project):
    """Read state stored by an earlier version as the current shape; any write saves it that way."""
    return upgrade_drifts(upgrade_launches(plan, project))


def user_gate(action):
    return {"user_gate": {"action": action, "rule": USER_GATE}} if action in STATES and action != "finalize" else {}


def plan_state(plan, storage):
    status = execution_status(plan)
    action = status["next_action"]
    if now() - datetime.fromisoformat(plan["updated_at"]) > STALE_AFTER:
        state = "stale"
    elif action in OWNER_REPAIRS and not any(task["status"] == "in_progress" for task in plan["tasks"].values()):
        state = "blocked"
    else:
        state = STATES.get(action, "active")
    lists = {field: status[field] for field in (*ACTION_LISTS, "await", "dependent_checks") if status.get(field)}
    return bind_storage(with_budget({"state": state, "next_action": action, **lists,
                                     "next_request": next_request(plan, action), **user_gate(action)}, plan), storage)


def required_fields(command, data):
    fields = REQUIRED.get(command, set())
    if command in VARIANT_REQUIRED:
        field, default, variants = VARIANT_REQUIRED[command]
        variant = data.get(field, default)
        fields = fields | (variants.get(variant, set()) if isinstance(variant, str) else set())
    if command == "wave-probe":
        # A probe is reserved by its description and recorded by its ID with evidence.
        fields = fields | ({"evidence"} if "probe_id" in data else {"probe"})
    return fields


def bind_storage(result, storage):
    """Name the selected backend in every request template, so a key present in both stores stays unambiguous."""
    templates = [*result.get("brief", {}).get("commands", {}).values(), *(result.get("commands") or {}).values()]
    if isinstance(result.get("request"), dict):
        templates.append(result["request"])
    if result.get("next_request"):
        templates.append(result["next_request"])
    for template in templates:
        # A template is a request, or a {command, request} step whose request takes the storage.
        if set(template) == {"command", "request"} and isinstance(template["request"], dict):
            template = template["request"]
        template["storage"] = storage
    return result


def guided(command, result, plan):
    """Name the next step and the request that takes it. Runs before the transition is saved.

    Every plan result takes its step from execution_status, the precedence orchestrate reports, so a mutation never
    names a step that status would not.
    """
    if "next_action" not in result:
        status = execution_status(plan)
        result = {**result, "next_action": status["next_action"],
                  **{field: status[field] for field in ("blocked_ids", "await") if field in status}}
    if checks := dependent_checks(plan):
        result = {**result, "dependent_checks": checks}
    if "next_request" not in result:
        result["next_request"] = next_request(plan, result["next_action"])
    return with_budget({**result, **user_gate(result["next_action"])}, plan)


def with_budget(result, plan):
    """Add the exploration wave budget, merging its commands and hint with any the result already offers. An
    offered escalation is a user gate even while next_action is converge."""
    budget = wave_budget(plan)
    commands = {**budget.pop("commands", {}), **(result.get("commands") or {})}
    hint = budget.pop("hint", None)
    merged = {**result, **budget, **({"commands": commands} if commands else {})}
    if hint and hint not in merged.get("hint", ""):
        merged["hint"] = f"{merged['hint']} {hint}" if merged.get("hint") else hint
    if "escalate" in commands and "user_gate" not in merged:
        # Only the offered escalation needs the user; next_request, a converge, does not wait for them.
        merged["user_gate"] = {"action": "escalate", "rule": OFFERED_ESCALATION}
    return merged


def classify(data):
    output = {}
    if "signals" in data:
        output["strategy"] = strategy(signals(data["signals"]))
    if "unit" in data:
        unit = obj(data["unit"], "unit", {"disposable_spike", "model_output", "deterministic_change"})
        model, deterministic = flag(unit, "model_output"), flag(unit, "deterministic_change")
        if flag(unit, "disposable_spike"):
            output["discipline"] = "verify-only"
        elif model and deterministic:
            output["split"] = ["TDD", "EDD"]
        else:
            output["discipline"] = "EDD" if model else ("TDD" if deterministic else "verify-only")
    if not output:
        raise PlanError("invalid_request", "Provide planning signals or unit facts.")
    return output


def launch_fields(value, path=()):
    """The dotted path of every key in a request that names a launch, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and LAUNCH_FIELD.fullmatch(key):
                yield ".".join((*path, key))
            yield from launch_fields(item, (*path, str(key)))
    elif isinstance(value, list):
        for item in value:
            yield from launch_fields(item, path)


def scope_launch(command, data):
    """Refuse a launch ID that no launch can answer before anything is read, written, collected or deferred.

    Only a top-level launch_id on a plan_launch.SCOPED row names a launch; its handler judges it through
    plan_launch.named before any write. A launch-failed report for another role than implement names none.
    """
    fields = sorted(launch_fields(data))
    if not fields:
        return
    variant = {"task-status": data.get("status"), "orchestrate": data.get("action", "status"),
               "delegate": data.get("action", "resolve")}.get(command)
    applies = (fields == ["launch_id"] and (command, variant) in SCOPED
               and not (command == "delegate" and "task_id" not in data)
               and not (variant == "launch-failed" and data.get("role", "implement") != "implement"))
    require(applies, "launch_id does not apply to this request.", fields=fields,
            hint="Send launch_id only at the top level of a request its brief or claim names it for: complete, "
                 "task-status, prepare-edd, check, note, drift, orchestrate track/requeue/cancel-requested, delegate "
                 "record and implement launch-failed. Drop it here.")


def collect(store):
    """Remove expired plans after a request succeeded, so a refused request never deletes anything."""
    expired, skipped = store.gc()
    return {"gc": {"removed": expired, "skipped": skipped}} if expired or skipped else {}


def recovery(command, data, store, exc):
    """What an error names when its operation named nothing: the plan's next step, or stop when nothing can be sent.

    A request whose plan cannot be read falls back to resume, which lists every plan with its next_request. A revise
    with an unknown field, such as drift, also names the drift request that changes a task.
    """
    key = data.get("key") if isinstance(data, dict) else None
    if command in {"init", "resume", "commands", "classify", "protocol", "gc"} or not isinstance(key, str) \
            or not KEY.fullmatch(key):
        return {"next_request": {"command": "resume", "request": {}}}
    backend = data["storage"] if isinstance(data.get("storage"), str) and data["storage"] in store.roots else None
    try:
        with store.selected(key, backend=backend) as (_, plan, storage):
            upgrade(plan, store.key)
            if (steps := worker_steps(command, data, plan)) is not None:
                return bind_storage({"commands": steps}, storage)
            status = execution_status(plan)
            action = status["next_action"]
            step = next_request(plan, action)
            found = {"next_action": action, **user_gate(action)}
            if step:
                found["next_request"] = step
            elif action == "await_event":
                found["stop"] = {"reason": "Workers are running and nothing else can start. " + status["await"]["hint"]}
            elif action == "complete":
                found["stop"] = {"reason": "The plan is complete and read-only. Start a new plan with init for new work."}
            else:
                found["stop"] = {"reason": f"next_action is {action}: wait for the running claim to finish."}
            if command == "revise" and exc.details.get("fields") and (offered := drift_commands(plan, data)):
                found["commands"] = offered
            return bind_storage(with_budget(found, plan), storage)
    except (PlanError, OSError):
        return {"next_request": {"command": "resume", "request": {}}}


# Requests a claim's worker sends from its brief. Their errors recover with the claim's own steps.
WORKER_COMMANDS = {"complete", "prepare-edd", "check", "note"}


def worker_steps(command, data, plan):
    """The held claim's own steps when its worker's request failed, or None when the request is no worker's."""
    task = plan["tasks"].get(data.get("task_id")) if isinstance(data.get("task_id"), str) else None
    if command not in WORKER_COMMANDS or not task or task["status"] != "in_progress" \
            or data.get("worker") != task.get("worker"):
        return None
    return claim_recovery(plan, task)[0] if delegated_claim(task) else claim_commands(plan, task)


def dispatch(command, data):
    """Run one request. An error that names no recovery gets the plan's next step from recovery."""
    store = None
    try:
        store = Store() if command not in {"commands", "classify", "protocol"} else None
        return execute(command, data, store)
    except PlanError as exc:
        if not any(exc.details.get(field) for field in RECOVERY):
            # A request about no plan recovers through the catalog, which lists every command's fields.
            found = (recovery(command, data, store, exc) if store is not None
                     else {"next_request": {"command": "commands", "request": {}}})
            if exc.details.get("hint") and found.get("hint"):
                # The error's own hint says how to fix this request; the plan's hint, such as escalation, follows.
                found["hint"] = f"{exc.details['hint']} {found['hint']}"
            exc.details.update(found)
        raise


def execute(command, data, store):
    selected_command = "key" in COMMANDS[command] and command != "init"
    allowed = COMMANDS[command] | ({"storage"} if selected_command else set())
    obj(data, "request")
    check_kinds(command, data)
    scope_launch(command, data)
    require(data.keys() <= allowed, "Unknown field(s) in request.", fields=sorted(data.keys() - allowed),
            allowed=sorted(allowed))
    if command == "commands":
        return command_catalog()
    if command == "init":
        classification = signals(data.get("signals", {}))
        if strategy(classification) == "micro-plan":
            return {"strategy": "micro-plan", "storage": None}
    missing = sorted(required_fields(command, data) - data.keys())
    require(not missing, f"Missing required field(s): {', '.join(missing)}.", missing=missing)
    if command == "classify":
        return classify(data)
    if command == "protocol":
        name = discipline(data.get("discipline"))
        definitions = json.loads((Path(__file__).resolve().parents[1] / "schema/plan.schema.json").read_text())["$defs"]
        fields = {"TDD": "tdd", "EDD": "edd", "verify-only": "verify"}
        protocol = {"discipline": name, "evidence": definitions[fields[name]]}
        if name == "EDD":
            protocol["baseline"] = definitions["baseline"]
        return protocol
    if command == "gc":
        expired, skipped = store.gc(wait=True)
        return {"removed": expired, "skipped": skipped}
    if command == "init":
        plan = init(data, classification)
        result = guided(command, {"project_key": store.key, **pending_warnings(plan)}, plan)
        path, storage = store.init(plan)
        return {**bind_storage({**describe(path, plan, storage), **result}, storage), **collect(store)}
    if command == "resume":
        entries, issues = store.entries()
        entries.sort(key=lambda entry: entry[1]["updated_at"], reverse=True)
        plans = [{**describe(*entry), **plan_state(upgrade(entry[1], store.key), entry[2])} for entry in entries
                 if entry[1]["phase"] != "complete"]
        active = [plan for plan in plans if plan["state"] == "active"]
        return {"project_key": store.key, "plans": plans, "selected": active[0] if len(active) == 1 else None,
                "issues": issues, **collect(store)}

    key = string(data.get("key"), "key", pattern=KEY) if "key" in data else None
    write = (
        command in MUTATIONS or command in {"delegate", "render"}
        or (command == "orchestrate" and data.get("action", "status") != "status")
        or (command == "next" and ("worker" in data or data.get("delegated") is True))
    )
    storage_request = choice(data["storage"], set(store.roots), "storage") if "storage" in data else None
    with store.selected(key, write=write, backend=storage_request) as (path, plan, storage):
        # State stored by an earlier version reads in the current shape; any write saves it that way.
        upgrade(plan, store.key)
        if "expected_revision" in data:
            require(data["expected_revision"] == plan["revision"],
                    f"The plan is at revision {plan['revision']}, not {data['expected_revision']}: it changed since "
                    "the result you read.", "stale_revision", revision=plan["revision"],
                    hint="Read the current state with progress or orchestrate, then resend with its revision as "
                         "expected_revision, or leave expected_revision out.")
        changed = False
        if command == "progress":
            result = progress_result(plan)
        elif command == "spec":
            sections = {
                "requirements": ("outcome", "current_behavior", "scope", "non_goals", "requirements", "acceptance"),
                "design": ("design", "components", "assumptions", "risks", "verification", "rollback"),
                "acceptance": ("outcome", "acceptance", "verification", "rollback"),
            }
            section = choice(data.get("section"), sections, "section")
            result = {"section": section, "spec": {k: plan["spec"][k] for k in sections[section] if k in plan["spec"]},
                      "phase": plan["phase"], "revision": plan["revision"]}
        elif command == "render":
            render(path, plan)
            result = {"path": str(path / "spec.md"), "revision": plan["revision"]}
        else:
            try:
                if command == "delegate":
                    result, changed = delegate(plan, data, store=store)
                elif command == "next":
                    result, changed = claim_and_route(plan, data, store=store)
                else:
                    operation = {"orchestrate": orchestrate, **MUTATIONS}[command]
                    result, changed = operation(plan, data)
            except PlanError as exc:
                bind_storage(exc.details, storage)
                raise
        # Stamp guidance before saving, so a fault in it cannot follow a committed transition.
        result = bind_storage(guided(command, result, plan), storage)
        if changed:
                plan["updated_at"] = now().isoformat()
                try:
                    store.save(path, plan)
                except OSError as exc:
                    # Report whether the canonical transition reached disk before a view failed.
                    if canonical(path, plan["key"]) == plan:
                        raise PlanError("views_pending", "State committed. Run render to refresh the views.",
                                        key=plan["key"], storage=storage) from exc
                    raise
    # A request that changed nothing, such as a resent report, collects nothing either: only reads and transitions do.
    return {**result, "storage": storage, **(collect(store) if changed or not write else {})}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise PlanError("invalid_request", message)


def reject_constant(value):
    raise ValueError(f"{value} is not JSON")


def main():
    parser = Parser(description=__doc__, add_help=False)
    parser.add_argument("command", nargs="?")
    parser.add_argument("--json", dest="payload")
    parser.add_argument("-h", "--help", action="store_true")
    try:
        args = parser.parse_args()
        if not args.command or args.help:
            result = command_catalog()
        else:
            require(args.command in COMMANDS, f"Unknown command {args.command}.", allowed=sorted(COMMANDS))
            # A command without fields never reads stdin, so an inherited open pipe cannot block it.
            reads_stdin = COMMANDS[args.command] and not sys.stdin.isatty()
            raw = args.payload if args.payload is not None else (sys.stdin.read() if reads_stdin else "")
            data = json.loads(raw or "{}", parse_constant=reject_constant)
            result = dispatch(args.command, data)
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, allow_nan=False))
        return 0
    except PlanError as exc:
        error = {"code": exc.code, "message": str(exc), **exc.details}
    except (ValueError, RecursionError) as exc:
        error = {"code": "invalid_json", "message": str(exc)}
    except OSError as exc:
        error = {"code": "storage_error", "message": str(exc), "help": STORAGE_HELP}
    print(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
    return 1


if __name__ == "__main__":
    sys.exit(main())
