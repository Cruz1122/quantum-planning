"""Every request that can name a launch is a row of plan_launch.SCOPED, and every row judges it before any write.

The behavioral test fires each row at one delegated claim with three launch IDs that are no longer the claim's:
a superseded launch of the same attempt, a launch of the requeued previous attempt, and another task's launch.
Each must be refused with plan.json and the model deferrals byte-identical. The current launch must pass the same
check. The structural tests read the scripts' syntax trees: every handler that moves a launch or a claim's execution
is classified, every SCOPED handler reaches plan_launch.named, and nothing outside plan_launch calls judge.
"""
import ast
import tempfile
import unittest
from pathlib import Path

import plan
from testkit import concurrent_load_tests as load_tests
from plan_launch import SCOPED, UNSCOPED
from test_guidance_walks import CAP, Lab

SCRIPTS = Path(__file__).parent
BASELINE = {"dataset": "cases.jsonl", "graders": "exact", "baseline": 0.5, "threshold": 0.8, "runs": 2}
EDD_EVIDENCE = {**BASELINE, "pass_rate": 0.9}
REQ = "When the user saves changes, the system shall persist them."
SPEC = {"outcome": "Save changes", "requirements": [REQ], "acceptance": ["Given a change, When saved, Then it persists"]}
STALE = {"stale_launch", "stale_brief"}


def task(tid, discipline="verify-only"):
    return {"id": tid, "title": tid, "discipline": discipline, "requirements": [REQ],
            "checklist": [{"id": "C-1", "text": "Verify"}], "files": [tid + ".txt"]}


def requests(worker, launch_id, route):
    """One request per SCOPED row about T-001, naming launch_id; every other field is valid for the current claim."""
    claim = {"key": "sample", "task_id": "T-001", "launch_id": launch_id}
    owner = {**claim, "coordinator": "lead", "worker": worker}
    done = {**owner, "evidence": EDD_EVIDENCE, "integration": "T-001.txt"}
    actual = {field: route[field] for field in ("provider", "model", "effort")}
    return {
        ("complete", None): ("complete", {**done, "checked": "all"}),
        ("task-status", "done"): ("task-status", {**done, "status": "done"}),
        ("task-status", "blocked"): ("task-status", {**owner, "status": "blocked", "stopped": True, "reason": "Stop"}),
        ("task-status", "pending"): ("task-status", {**owner, "status": "pending", "stopped": True, "reason": "Stop"}),
        ("prepare-edd", None): ("prepare-edd", {**claim, "worker": worker, "baseline": BASELINE}),
        ("check", None): ("check", {**claim, "worker": worker, "item_id": "C-1", "checked": False}),
        ("note", None): ("note", {**claim, "worker": worker, "kind": "fact", "paths": ["T-001.txt"], "text": "Seen"}),
        ("drift", None): ("drift", {**owner, "stopped": True, "reason": "Scope changed"}),
        ("delegate", "record"): ("delegate", {**claim, "action": "record", "role": "implement", "actual": actual}),
        ("delegate", "launch-failed"): ("delegate", {**claim, "action": "launch-failed", "candidate": route,
                                                     "failure": "quota"}),
        ("orchestrate", "track"): ("orchestrate", {**owner, "action": "track", "run_id": "run-2"}),
        ("orchestrate", "requeue"): ("orchestrate", {**owner, "action": "requeue", "run_id": "run-2", "stopped": True,
                                                     "reason": "Stop"}),
        ("orchestrate", "cancel-requested"): ("orchestrate", {**owner, "action": "cancel-requested", "run_id": "run-2"}),
    }


# What the current launch gets for each row: success, or a refusal that is not about the launch.
CURRENT = {("delegate", "launch-failed"): "launch_tracked", ("task-status", "pending"): "wrong_phase"}


class ScopedRequests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        lab = cls.lab = Lab(Path(cls.directory.name))
        c = lab.send
        created = c("init", key="sample", title="Scope", spec=SPEC,
                    tasks=[task("T-001", "EDD"), task("T-002"), task("T-003")])
        cls.plan_path = Path(created["path"]) / "plan.json"
        cls.deferrals = lab.home / ".local/state/plans/.model-deferrals.json"
        c("orchestrate", key="sample", action="start", coordinator="lead")
        claim = {"key": "sample", "task_id": "T-001", "delegated": True, "coordinator": "lead", "parallel": True,
                 "capabilities": CAP}
        first = c("next", **claim)
        c("orchestrate", key="sample", action="requeue", coordinator="lead", task_id="T-001", worker=first["worker"],
          stopped=True, reason="Native run stopped")
        second = c("next", **claim)
        current = c("delegate", key="sample", action="launch-failed", task_id="T-001", launch_id=second["launch_id"],
                    candidate=second["route"], failure="quota")
        c("orchestrate", key="sample", action="track", coordinator="lead", task_id="T-001", worker=current["worker"],
          launch_id=current["launch_id"], run_id="run-2")
        c("prepare-edd", **{**current["brief"]["commands"]["prepare_edd"], "baseline": BASELINE})
        c("check", key="sample", task_id="T-001", worker=current["worker"], item_id="C-1")
        peer = c("next", **{**claim, "task_id": "T-002"})
        cls.worker, cls.route, cls.current = current["worker"], current["route"], current["launch_id"]
        cls.stale = {"superseded in this attempt": second["launch_id"], "previous attempt": first["launch_id"],
                     "another task": peer["launch_id"]}

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def state(self):
        return self.plan_path.read_bytes(), self.deferrals.read_bytes()

    def restore(self, state):
        self.plan_path.write_bytes(state[0])
        self.deferrals.write_bytes(state[1])

    def test_every_handler_row_has_a_request(self):
        self.assertEqual(set(requests(self.worker, None, self.route)), set(SCOPED))

    def test_each_row_refuses_a_launch_that_is_not_the_claims_before_any_write(self):
        before = self.state()
        for row in SCOPED:
            for kind, launch_id in self.stale.items():
                command, request = requests(self.worker, launch_id, self.route)[row]
                with self.subTest(row=row, stale=kind):
                    try:
                        response = self.lab.raw(command, **request)
                        self.assertFalse(response["ok"], response)
                        self.assertIn(response["error"]["code"], STALE, response)
                        self.assertEqual(self.state(), before, "a refused request must not write")
                    finally:
                        self.restore(before)

    def test_the_current_launch_passes_each_rows_check(self):
        before = self.state()
        for row in SCOPED:
            command, request = requests(self.worker, self.current, self.route)[row]
            with self.subTest(row=row):
                try:
                    response = self.lab.raw(command, **request)
                    outcome = "ok" if response["ok"] else response["error"]["code"]
                    self.assertEqual(outcome, CURRENT.get(row, "ok"), response)
                finally:
                    self.restore(before)

    def test_a_delegated_claim_must_name_its_launch_where_the_row_requires_it(self):
        before = self.state()
        for row, (_, need) in SCOPED.items():
            command, request = requests(self.worker, None, self.route)[row]
            request.pop("launch_id")
            if need == "optional":
                continue
            with self.subTest(row=row):
                try:
                    response = self.lab.raw(command, **request)
                    self.assertFalse(response["ok"], response)
                    self.assertEqual(response["error"].get("missing"), ["launch_id"], response)
                    self.assertEqual(self.state(), before)
                finally:
                    self.restore(before)


def module_graph():
    """Top-level functions of the plan scripts by (module, name), with every known function each one references."""
    paths = sorted(SCRIPTS.glob("plan*.py")) + sorted((SCRIPTS / "qp").glob("*.py"))
    reexports = {}
    for path in paths:
        if path.name != "plan_domain.py":
            continue
        for node in ast.parse(path.read_text(), str(path)).body:
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("qp."):
                for alias in node.names:
                    reexports[alias.asname or alias.name] = (node.module, alias.name)
    functions, references = {}, {}
    for path in paths:
        tree = ast.parse(path.read_text(), str(path))
        module = "qp." + path.stem if path.parent.name == "qp" else path.stem
        aliases, imported = {}, {}
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    aliases[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom):
                if node.module == "qp":
                    for alias in node.names:
                        aliases[alias.asname or alias.name] = "qp." + alias.name
                    continue
                for alias in node.names:
                    imported[alias.asname or alias.name] = (node.module, alias.name)
            elif isinstance(node, ast.FunctionDef):
                functions[(module, node.name)] = node
        local = {name for (owner, name) in functions if owner == module}
        for (owner, name), node in list(functions.items()):
            if owner != module:
                continue
            found = set()
            for child in ast.walk(node):
                if isinstance(child, ast.Name):
                    if child.id in local:
                        found.add((module, child.id))
                    elif child.id in imported:
                        found.add(imported[child.id])
                elif isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name) and child.value.id in aliases:
                    found.add((aliases[child.value.id], child.attr))
            references[(owner, name)] = found
    for owner, found in references.items():
        references[owner] = {reexports.get(ref, ref) if ref[0] == "plan_domain" else ref for ref in found}
    return functions, references


# A floor for the derivation below, which must find at least the ledger's known writers.
KNOWN_WRITERS = {("plan_launch", name) for name in (
    "apply", "mint", "retire", "advance", "reroute", "record_failure", "finish", "request_cancel")}
MUTATORS = {"update", "pop", "setdefault", "clear", "append", "extend", "insert", "remove"}
LEDGER_KEYS = {"execution", "launches"}
FRESH = (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)


def changes(node):
    """Each object a function body stores into or mutates in place, with the key a mutator call names."""
    for child in ast.walk(node):
        if isinstance(child, (ast.Assign, ast.AugAssign, ast.Delete)):
            targets = [child.target] if isinstance(child, ast.AugAssign) else child.targets
            for target in targets:
                if isinstance(target, ast.Subscript):
                    yield target, None
        elif isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr in MUTATORS:
            key = child.args[0].value if child.args and isinstance(child.args[0], ast.Constant) else None
            yield child.func.value, key


def chain(target):
    """The receivers from a changed object down to the name it starts from."""
    while True:
        yield target
        if isinstance(target, (ast.Subscript, ast.Attribute)):
            target = target.value
        elif isinstance(target, ast.Call):
            target = target.func
        else:
            return


def writes_execution(node):
    """Whether a function body stores into a claim's execution record or the task's launch history."""
    for target, key in changes(node):
        if key in LEDGER_KEYS or any(
                isinstance(link, ast.Name) and link.id in LEDGER_KEYS
                or isinstance(link, ast.Subscript) and isinstance(link.slice, ast.Constant)
                and link.slice.value in LEDGER_KEYS for link in chain(target)):
            return True
    for child in ast.walk(node):
        if isinstance(child, ast.Call) and any(keyword.arg == "execution" for keyword in child.keywords):
            return True
        if isinstance(child, ast.Attribute) and child.attr == "HISTORY":
            return True
    return False


def mutates_state(node):
    """Whether a plan_launch function changes an object it did not build itself: in that module, the ledger."""
    fresh = {target.id for child in ast.walk(node) if isinstance(child, ast.Assign) and isinstance(child.value, FRESH)
             for target in child.targets if isinstance(target, ast.Name)}
    for target, _ in changes(node):
        start = list(chain(target))[-1]
        if not (isinstance(start, ast.Name) and start.id in fresh):
            return True
    return False


class ScopeIsStructural(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.functions, cls.references = module_graph()

    def reach(self, start):
        seen, stack = set(), [start]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(self.references.get(current, ()))
        return seen

    def handler_key(self, function):
        return function.__module__, function.__name__

    def test_rows_name_real_handlers(self):
        self.assertLessEqual(set(SCOPED) | set(UNSCOPED), set(plan.HANDLERS))
        self.assertFalse(set(SCOPED) & set(UNSCOPED))

    def writers(self):
        """Functions that change the launch ledger or a claim's execution, derived from the syntax trees."""
        direct = {key for key, node in self.functions.items()
                  if (mutates_state(node) if key[0] == "plan_launch" else writes_execution(node))}
        return {key for key in self.functions if self.reach(key) & direct}

    def test_every_handler_that_moves_a_launch_or_execution_is_classified(self):
        writers = self.writers()
        self.assertLessEqual(KNOWN_WRITERS, writers, "the detector must see the ledger's own writers")
        self.assertIn(("qp.claims", "next_task"), writers, "the detector must see a claim's execution being set")
        for request, function in plan.HANDLERS.items():
            touched = self.reach(self.handler_key(function)) & writers
            with self.subTest(request=request):
                if touched:
                    self.assertIn(request, {**SCOPED, **UNSCOPED}, sorted(touched))

    def test_every_scoped_handler_judges_through_named(self):
        for request in SCOPED:
            with self.subTest(request=request):
                self.assertIn(("plan_launch", "named"), self.reach(self.handler_key(plan.HANDLERS[request])))

    def test_only_plan_launch_calls_judge(self):
        for key, found in self.references.items():
            with self.subTest(function=key):
                if key[0] != "plan_launch":
                    self.assertNotIn(("plan_launch", "judge"), found)


if __name__ == "__main__":
    unittest.main()
