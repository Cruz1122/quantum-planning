"""Shared test support: a concurrent test suite and the guidance oracle.

Every CLI call in the tests runs the real plan.py in a subprocess with its own HOME, TMPDIR and project, so test
methods share no process state and the concurrent suite can run them in threads. Tests with class fixtures stay in a
sequential suite.
"""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent


def _share_bytecode():
    """Cache the CLI's bytecode once in a temporary pycache prefix that every test subprocess inherits.

    plan.py never writes bytecode, so each of the suite's thousands of CLI calls would otherwise recompile its modules.
    A prefix also hides the interpreter's own caches, so the standard library is compiled into it too (about two
    seconds). The skill root stays free of __pycache__ and the prefix is removed when the test process exits.
    """
    import atexit
    import shutil
    import subprocess
    import sys
    import sysconfig
    import tempfile
    if os.environ.get("PYTHONPYCACHEPREFIX"):
        return
    prefix = tempfile.mkdtemp(prefix="qp-pycache-")
    atexit.register(shutil.rmtree, prefix, True)
    skip = r"/(test|tests|idlelib|tkinter|turtledemo|site-packages|dist-packages|ensurepip)/"
    # The qp package holds most of the CLI's code since the split: leaving it out recompiled it on every call.
    subprocess.run([sys.executable, "-m", "compileall", "-q", "-j0", "-x", skip, sysconfig.get_paths()["stdlib"],
                    *map(str, SCRIPTS.glob("plan*.py")), str(SCRIPTS / "qp")],
                   env=dict(os.environ, PYTHONPYCACHEPREFIX=prefix), stdout=subprocess.DEVNULL, check=False)
    os.environ["PYTHONPYCACHEPREFIX"] = prefix


_share_bytecode()


class _Recorder(unittest.TestResult):
    """Record a test's result calls so they replay, in order, into the runner's own result."""

    def __init__(self):
        super().__init__()
        self.events = []

    def _record(name):
        def method(self, test, *args):
            self.events.append((name, args))
        return method

    for _name in ("addSuccess", "addFailure", "addError", "addSkip", "addExpectedFailure", "addUnexpectedSuccess",
                  "addSubTest", "addDuration"):
        locals()[_name] = _record(_name)
    del _name, _record


class ConcurrentSuite(unittest.TestSuite):
    """Run plain TestCase methods concurrently. Tests with class or module fixtures stay in a sequential suite."""

    workers = min(8, os.cpu_count() or 2)

    def run(self, result, debug=False):
        tests = list(self)

        def run_one(test):
            recorder = _Recorder()
            test(recorder)
            return recorder.events

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for test, events in zip(tests, pool.map(run_one, tests)):
                if result.shouldStop:
                    break
                result.startTest(test)
                for name, args in events:
                    if hasattr(result, name):
                        getattr(result, name)(test, *args)
                result.stopTest(test)
        return result


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def concurrent_load_tests(loader, standard_tests, pattern):
    """A load_tests hook: every test of a class without class fixtures runs in the concurrent suite."""
    concurrent, sequential = ConcurrentSuite(), unittest.TestSuite()
    for test in flatten(standard_tests):
        cls = type(test)
        fixtures = cls.setUpClass.__func__ is not unittest.TestCase.setUpClass.__func__
        (sequential if fixtures else concurrent).addTest(test)
    return unittest.TestSuite([sequential, concurrent])


# The value a test sends for each null a template carries. references/execute.md documents the same field names in
# its fill table; test_fill_table_matches_the_docs keeps the two in step.
FILL = {
    "worker": None,  # a fresh stable ID per claim, minted by Filler
    "coordinator": "lead", "reason": "Observed reason", "stopped": True, "run_id": None,  # run_id: fresh per launch
    "integration": ["T-001.txt"], "kind": "fact", "text": "Observed fact",
    "test": "test_fixture", "command": "true", "result": "Observed expected result", "exit_code": 0,
    "dataset": "fixture set", "graders": "accuracy", "baseline": None, "threshold": 0.8, "runs": 2, "pass_rate": 0.95,
    "hypothesis": "The input is recoverable", "criterion": "Reload exact bytes", "probe": "Inspect the saved fixture",
    "decision": "keep", "evidence": "Observed the expected result",
    "requirements": ["The system shall persist each saved change."],
    "acceptance": ["Given a change, When saved, Then it persists"],
    "checklist": ["Write a failing test for the change", "Make the test pass"], "design": "Store each change before returning.",
    "spec": {"design": "Store each change before returning."}, "tasks": None, "hard": ["migration"],
    # The raw T3 orchestrator_capabilities result, as references/delegation.md shows it.
    "capabilities": {"providers": [
        {"providerInstanceId": "claudeAgent", "canRunChildTask": True, "models": [
            {"id": "claude-sonnet-5-5", "options": [{"id": "effort", "values": ["low", "medium", "high"]}]}]},
        {"providerInstanceId": "codex", "canRunChildTask": True, "models": [
            {"id": "gpt-6.2-sol", "options": [{"id": "reasoningEffort", "values": ["low", "medium", "high"]}]}]},
    ]},
}
BASELINE = {"dataset": "fixture set", "graders": "accuracy", "baseline": 0.4, "threshold": 0.8, "runs": 2}
VERIFIED = {"commands": [{"command": "true", "result": "Verified", "exit_code": 0}]}


def default_task(task_id="T-090"):
    return {"id": task_id, "title": task_id, "discipline": "verify-only",
            "requirements": ["When the user saves changes, the system shall persist them."],
            "checklist": [{"id": "C-1", "text": "Verify"}], "files": [task_id + ".txt"]}


class Filler:
    """Replace each null in a request template as the documented fill table says. Overrides win over FILL."""

    def __init__(self, **overrides):
        self.overrides = overrides
        self.serial = 0

    def fresh(self, prefix):
        self.serial += 1
        return f"{prefix}-{self.serial}"

    def __call__(self, command, request):
        evidence = request.get("evidence") if isinstance(request, dict) else None
        # A worker redoing a drifted task observes the changed requirement, so its result differs from the evidence
        # the drift discarded, which the CLI refuses verbatim.
        revision = evidence.get("revision") if isinstance(evidence, dict) else None

        def fill(item, field=None, path=()):
            if isinstance(item, dict):
                return {key: fill(value, key, (*path, key)) for key, value in item.items()}
            if isinstance(item, list):
                return [fill(value, field, path) for value in item]
            if item is not None:
                return item
            if field in self.overrides:
                return self.overrides[field]
            if field == "result" and revision is not None and path[:1] == ("evidence",):
                return f"{FILL['result']} at revision {revision}"
            if len(path) > 1 and path[0] == "evidence" and field in BASELINE:
                return BASELINE[field]
            if field == "exit_code":
                return 1 if "red" in path else 0
            if field == "evidence":
                return VERIFIED if command in {"finalize", "complete", "task-status"} else FILL["evidence"]
            if field == "baseline":
                return BASELINE
            if field == "worker":
                return self.fresh("oracle-worker")
            if field == "run_id":
                return self.fresh("oracle-run")
            if field == "tasks":
                return [default_task()]
            return FILL[field]
        return fill(request)


# An error must carry one of these, so its reader always knows the next request or that it must stop.
RECOVERY = ("commands", "next_request", "stop")
# Codes that mean the CLI emitted a request it does not accept.
UNGUIDED = {"invalid_request", "wrong_phase"}


def emitted_steps(response):
    """Every request a CLI response tells its reader to send, as (label, command, request)."""
    body = response if response.get("ok", True) else response["error"]
    steps = []

    def add(label, step):
        if isinstance(step, dict) and set(step) == {"command", "request"}:
            steps.append((label, step["command"], step["request"]))

    add("next_request", body.get("next_request"))
    for source, commands in (("brief", body.get("brief", {}).get("commands", {})), ("commands", body.get("commands", {}))):
        for name, request in (commands or {}).items():
            if isinstance(request, dict) and set(request) == {"command", "request"}:
                add(f"{source}.{name}", request)
            elif isinstance(request, dict):
                steps.append((f"{source}.{name}", name.replace("_", "-"), request))
    for index, entry in enumerate(body.get("plans", []) if isinstance(body.get("plans"), list) else []):
        add(f"plans[{index}].next_request", entry.get("next_request"))
    return steps


def has_recovery(error):
    return any(error.get(field) for field in RECOVERY)


# next_action values whose result carries no request: the turn ends, or the plan is closed.
WAITS = {"await_event", "complete", "wait"}
# The reads the CLI emits on purpose: resume and the catalog recover a request no plan can answer. A brief's note is
# optional and may repeat a finding already recorded. Any other step that runs must move the plan.
READS = {"resume", "commands", "note"}


def problem(where, command, request, code, message):
    """One oracle finding; its last element names the defect, as a CLI error's code does."""
    return (where, command, request, {"code": code, "message": message})


def static_problems(lab, response, label="response"):
    """What is wrong with a response before any of its steps runs: a non-terminal result without a next step, a
    payload the CLI's field table refuses, or a next_request aimed at another task, worker, run or launch than the
    stored plan calls for. Placeholders (null) are the caller's to fill and are not judged here."""
    import plan
    problems = []
    body = response if response.get("ok", True) else response["error"]
    action = body.get("next_action")
    if response.get("ok", True) and action is not None and action not in WAITS and body.get("next_request") is None:
        problems.append(problem(label, None, None, "no_next_step", f"next_action {action} names no next_request"))
    for name, command, request in emitted_steps(response):
        where = f"{label} -> {name}"
        if command not in plan.COMMANDS:
            problems.append(problem(where, command, request, "invalid_payload", f"unknown command {command}"))
            continue
        for field, value in request.items():
            kinds = plan.field_kinds(command, field)
            if kinds is None:
                problems.append(problem(where, command, request, "invalid_payload", f"{command} has no field {field}"))
            elif value is not None and plan.json_kind(value) not in kinds:
                problems.append(problem(where, command, request, "invalid_payload",
                                        f"{field} is {plan.json_kind(value)}, not {' or '.join(kinds)}"))
        if name == "next_request" and (reason := wrong_target(lab, action, command, request)):
            problems.append(problem(where, command, request, "wrong_target", reason))
    return problems


def wrong_target(lab, action, command, request):
    """Why a next_request names another target than the stored plan calls for, or None when it names the right one.

    The expected target comes from plan.json through the domain's own definitions (runnable tasks, live launch,
    approvable drift), not from the request builder that emitted the step.
    """
    import json
    from qp import claims, drift_state, launches, migrate
    if lab.plan_path is None or not lab.plan_path.exists():
        return None
    state = json.loads(lab.plan_path.read_text())
    if request.get("key") != state["key"]:
        return None
    tasks = state["tasks"]
    if any("launches" not in entry and any(field in entry.get("execution", {}) for field in migrate.LEGACY_FIELDS)
           for entry in tasks.values()):
        # Claims stored before the launch ledger get their launch IDs when the CLI reads them, not on disk.
        return None
    task_id = request.get("task_id")
    task = tasks.get(task_id) if isinstance(task_id, str) else None
    try:
        if command == "next" and action == "dispatch":
            claimed = [entry for entry in tasks.values() if entry["status"] == "in_progress"]
            runnable = claims.runnable_tasks(state, claimed, parallel=True)
            if runnable and task_id != runnable[0]["id"]:
                return f"dispatch claims {runnable[0]['id']}, the first runnable task, not {task_id}"
        if command == "orchestrate" and request.get("action") in {"track", "requeue", "cancel-requested"}:
            if task is None or task["status"] != "in_progress":
                return f"{request['action']} names {task_id}, which holds no claim"
            if request.get("worker") != task["worker"]:
                return f"{task_id} is held by {task['worker']}, not {request.get('worker')}"
            for field, expected in (("launch_id", launches.current_id(task)), ("run_id", launches.run_of(task))):
                if request.get(field) is not None and request[field] != expected:
                    return f"{task_id}'s {field} is {expected}, not {request[field]}"
        if action == "resume_inline" and task is not None and request.get("worker") != task.get("worker"):
            return f"{task_id} is held by {task.get('worker')}, not {request.get('worker')}"
        if command == "approve" and request.get("phase") == "drift" and not drift_state.approvable_drift(state, task_id):
            return f"the drift of {task_id} is not approvable"
        if action == "revise_blocked" and command == "revise" and (
                task is None or task["status"] != "blocked" or task_id in state["drifts"]):
            return f"{task_id} is not a blocked task outside a drift"
        if action == "revise_spec" and command == "drift" and "change" not in state["drifts"][task_id]["unrevised"]:
            return f"{task_id}'s drift owes no change"
    except (KeyError, TypeError):
        # A plan stored by an earlier version reads in another shape; the CLI upgrades it, the oracle does not.
        return None
    return None


def oracle(lab, response, filler=None, *, depth=1, label="response"):
    """Check a response statically (static_problems), then execute every step it emits, each from the same saved
    state, and list the ones the CLI refuses without guidance (invalid_request, wrong_phase, or an error that carries
    no recovery), a refused next_request even with recovery, or a step that runs but moves nothing. A refusal's own
    recovery steps are executed too, down to depth."""
    filler = filler or Filler()
    problems = static_problems(lab, response, label)
    if not response.get("ok", True) and not has_recovery(response["error"]):
        problems.append((label, "error without recovery", response["error"]))
    for name, command, request in emitted_steps(response):
        saved = lab.snapshot()
        try:
            before = lab.tree()
            sent = filler(command, request)
            result = lab.raw(command, **sent)
            where = f"{label} -> {name}"
            if not result["ok"]:
                error = result["error"]
                if error["code"] in UNGUIDED:
                    problems.append((where, command, sent, error))
                elif name.endswith("next_request"):
                    # The step a response leads with must run as filled: a refusal, even one with recovery, is a
                    # detour a small model reads as a failure.
                    problems.append(problem(where, command, sent, "refused_next_step", error["code"]))
                elif not has_recovery(error):
                    problems.append((where, "error without recovery", command, sent, error))
                elif depth > 0:
                    problems += oracle(lab, result, filler, depth=depth - 1, label=where)
            elif command not in READS and lab.tree() == before:
                problems.append(problem(where, command, sent, "no_transition", "the step ran and changed nothing"))
        finally:
            lab.restore(saved)
    return problems


class Lab:
    """One disposable HOME, TMPDIR and git project. Every request goes through the real CLI in a subprocess."""

    def __init__(self, root, cli=SCRIPTS / "plan.py"):
        import subprocess
        self.root = root
        self.cli = cli
        self.home, self.cwd, self.tmp = (root / name for name in ("home", "git", "tmp"))
        for path in (self.home, self.cwd, self.tmp):
            path.mkdir(parents=True)
        self.env = dict(os.environ, HOME=str(self.home), TMPDIR=str(self.tmp))
        for variable in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
            self.env.pop(variable, None)
        subprocess.run(["git", "init", "-q"], cwd=self.cwd, env=self.env, check=True)
        self.trace = []
        self.plan_path = None

    def raw(self, command, **data):
        import json
        import subprocess
        import sys
        proc = subprocess.run([sys.executable, "-B", str(self.cli), command, "--json", json.dumps(data)],
                              cwd=self.cwd, env=self.env, text=True, capture_output=True, timeout=60)
        if not proc.stdout:
            raise AssertionError(("no output", command, proc.stderr))
        response = json.loads(proc.stdout)
        self.trace.append((command, data.get("action"), data.get("task_id"),
                           "ok" if response["ok"] else response["error"]["code"]))
        if command == "init" and response.get("ok") and response.get("path"):
            self.plan_path = Path(response["path"]) / "plan.json"
        return response

    def send(self, command, **data):
        response = self.raw(command, **data)
        if not response["ok"]:
            raise AssertionError(("rejected", command, data, response["error"], self.trace[-12:]))
        return response

    def refuse(self, code, command, **data):
        response = self.raw(command, **data)
        if response["ok"] or response["error"]["code"] != code:
            raise AssertionError(("expected " + code, command, data, response, self.trace[-12:]))
        return response["error"]

    def config(self, **tiers):
        import json
        path = self.home / ".config/quantum-planning/models.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "tiers": {tier: {"primary": pool} for tier, pool in tiers.items()}}))

    def deferrals(self):
        path = self.home / ".local/state/plans/.model-deferrals.json"
        return path.read_text() if path.exists() else ""

    def tree(self):
        """Every file under HOME and TMPDIR with its bytes, so a test can assert that nothing changed."""
        return {str(path.relative_to(self.root)): path.read_bytes()
                for base in (self.home, self.tmp) for path in sorted(base.rglob("*")) if path.is_file()}

    def snapshot(self):
        import shutil
        import tempfile
        saved = Path(tempfile.mkdtemp(prefix="snapshot-", dir=self.root))
        for name in ("home", "tmp"):
            shutil.copytree(self.root / name, saved / name, symlinks=True)
        return saved

    def restore(self, saved):
        import shutil
        for name in ("home", "tmp"):
            shutil.rmtree(self.root / name)
            shutil.copytree(saved / name, self.root / name, symlinks=True)
        shutil.rmtree(saved)
