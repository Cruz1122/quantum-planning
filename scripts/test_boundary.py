"""The JSON boundary: type errors, nested parsers, malformed input and recovery hints."""
import json
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from testkit import BASELINE, Lab, SCRIPTS, VERIFIED, has_recovery
from testkit import concurrent_load_tests as load_tests  # noqa: F401
import test_guidance_oracle as oracle_tests
from test_drift import LabCase
from test_guidance_oracle import CAP, KEY, LEAD, NEW_REQ, NEW_SPEC, SPEC, task

DRIVER = r"""
import contextlib, io, json, sys, traceback
sys.path.insert(0, sys.argv[1])
import plan
results = []
for command, payload in json.load(sys.stdin):
    sys.argv = ["plan.py", command, "--json", json.dumps(payload)]
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            plan.main()
        results.append({"stdout": out.getvalue()})
    except BaseException:
        results.append({"traceback": traceback.format_exc()})
print(json.dumps(results))
"""


# One value of every JSON kind, plus nested shapes that reach the parsers below the top level.
KINDS = {"null": None, "boolean": True, "integer": 7, "number": 0.5, "string": "x", "array": [1, "x"],
         "object": {"x": [1]}}


NESTED = [None, True, -1, 2.5, "", "x", [], [None], [{"id": []}], {}, {"id": {"x": 1}}, {"providers": 5},
          {"providers": [{"providerInstanceId": "p", "canRunChildTask": True, "models": 5}]},
          {"providers": [{"providerInstanceId": "p", "canRunChildTask": True,
                          "models": [{"id": "m", "options": [{"id": ["effort"], "values": ["low"]}]}]}]}]


def every_substitution(value, path=()):
    """value with each nested position, in turn, replaced by each NESTED value."""
    positions = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in list(positions):
        for replacement in NESTED:
            copy = json.loads(json.dumps(value))
            copy[key] = replacement
            yield copy
        for nested in every_substitution(item, (*path, key)):
            copy = json.loads(json.dumps(value))
            copy[key] = nested
            yield copy


def substitute(value, rand):
    """A copy of value with one random nested position replaced by a random value."""
    value = json.loads(json.dumps(value))
    node = value
    while True:
        keys = list(node) if isinstance(node, dict) else list(range(len(node)))
        if not keys:
            return value
        key = rand.choice(keys)
        if isinstance(node[key], (dict, list)) and node[key] and rand.random() < 0.6:
            node = node[key]
            continue
        node[key] = rand.choice(NESTED)
        return value


ONE = {"task_id": "T-001"}



class RecoveryHints(LabCase):
    def test_revise_in_validation_recovers_through_drift_not_finalize(self):
        self.ready(task("T-001"))
        self.assertTrue(self.complete(self.claim("T-001"), VERIFIED)["ok"])
        self.assertEqual(self.plan()["phase"], "validation")
        error = self.lab.refuse("wrong_phase", "revise", **KEY, spec=NEW_SPEC, reason="Acceptance failed")
        recovery = list(error.get("commands") or {})
        if error.get("next_request"):
            recovery.append(error["next_request"]["command"])
        self.assertIn("drift", recovery, error)
        self.assertNotIn("finalize", recovery, error)

    def test_drift_dropping_a_requirement_another_task_lists_warns_naming_that_task(self):
        self.ready(task("T-001"), task("T-002"), gated=False)
        response = self.lab.raw("drift", **KEY, task_id="T-001", reason="Drop requirement", spec=NEW_SPEC,
                                task={"requirements": [NEW_REQ]})
        self.assertTrue(response["ok"], response)
        self.assertEqual(self.plan()["tasks"]["T-002"]["requirements"], [SPEC["requirements"][0]])
        notes = [str(text) for text in (*response.get("warnings", []), response.get("hint") or "")]
        self.assertTrue(any("T-002" in text for text in notes), response)

    def test_invalid_json_returns_a_hint_or_example_showing_a_valid_request(self):
        proc = subprocess.run([sys.executable, "-B", str(self.lab.cli), "progress", "--json", "{"],
                              cwd=self.lab.cwd, env=self.lab.env, text=True, capture_output=True, timeout=60)
        self.assertTrue(proc.stdout, proc.stderr)
        response = json.loads(proc.stdout)
        self.assertFalse(response["ok"], response)
        error = response["error"]
        self.assertEqual(error["code"], "invalid_json")
        shown = str(error.get("hint") or error.get("example") or "")
        self.assertTrue(shown, response)
        self.assertIn("{", shown, response)



class TypeBoundary(unittest.TestCase):
    """review-r6 bad-storage, bad-variant and bad-approve: wrong JSON types are refused at the boundary."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def run_cli(self, lab, command, payload):
        proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "plan.py"), command, "--json", json.dumps(payload)],
                              cwd=lab.cwd, env=lab.env, capture_output=True, text=True, timeout=60)
        return proc

    def test_the_reviewed_type_errors_name_the_field_in_json(self):
        lab = Lab(self.root)
        lab.send("init", **KEY, title="Types", spec=SPEC, tasks=[task("T-001")])
        for command, payload, field in (("progress", {**KEY, "storage": []}, "storage"),
                                        ("orchestrate", {**KEY, "action": [], "launch_id": "unknown"}, "action"),
                                        ("approve", {**KEY, "phase": []}, "phase")):
            with self.subTest(command=command):
                proc = self.run_cli(lab, command, payload)
                self.assertEqual(proc.stderr, "")
                error = json.loads(proc.stdout)["error"]
                self.assertEqual((error["code"], error["field"]), ("invalid_request", field), error)
                self.assertTrue(has_recovery(error), error)

    def test_an_unfilled_null_says_to_fill_it(self):
        lab = Lab(self.root)
        lab.send("init", **KEY, title="Types", spec=SPEC, tasks=[task("T-001")])
        error = lab.refuse("invalid_request", "orchestrate", **LEAD, action="requeue", task_id="T-001", worker="w",
                           stopped=None, reason=None)
        self.assertEqual(error["field"], "reason", error)
        self.assertIn("fill", error["message"].lower(), error)

    def test_random_type_substitution_never_escapes_the_json_contract(self):
        import plan
        lab, _, current, _ = oracle_tests.LaunchIdFuzz.build(self.root / "fuzz")
        rand = random.Random(6)
        typed = {(command, field) for command, fields in plan.COMMANDS.items() for field in fields}
        self.assertEqual({entry for entry in typed if plan.field_kinds(*entry) is None}, set(),
                         "every request field needs a JSON type")
        cases, expect = [], []
        bodies = oracle_tests.LaunchIdFuzz.requests(None, current)
        for command, fields in plan.COMMANDS.items():
            base = dict(next((body for name, body in bodies if name == command), {}))
            storage = {"storage"} if "key" in fields and command != "init" else set()
            for field in sorted(fields | storage):
                for kind, value in KINDS.items():
                    cases.append((command, {**base, field: value}))
                    allowed = plan.field_kinds(command, field) or ("string",)
                    expect.append(field if kind not in allowed else None)
        for command, body in bodies:
            # Nested substitution: one random value at a random path below each object or array field.
            for field, value in body.items():
                if isinstance(value, (dict, list)) and value:
                    for _ in range(3):
                        cases.append((command, {**body, field: substitute(value, rand)}))
                        expect.append(None)
        proc = subprocess.run([sys.executable, "-B", "-c", DRIVER, str(SCRIPTS)], input=json.dumps(cases),
                              cwd=lab.cwd, env=lab.env, capture_output=True, text=True, timeout=600)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        results = json.loads(proc.stdout)
        failures = []
        for (command, payload), field, result in zip(cases, expect, results):
            if "traceback" in result:
                failures.append((command, payload, result["traceback"].splitlines()[-1]))
                continue
            response = json.loads(result["stdout"])
            error = response.get("error")
            if error is not None and not has_recovery(error):
                failures.append((command, payload, "error without recovery", error))
            if field is not None and (error is None or (error["code"], error.get("field")) != ("invalid_request", field)):
                failures.append((command, payload, "expected invalid_request naming " + field, response))
        self.assertEqual(failures[:10], [], f"{len(failures)} of {len(cases)} substitutions broke the contract")


    def test_every_nested_capabilities_substitution_parses_or_refuses(self):
        # The random walk above rarely reaches a claim that routes, so the capabilities parser gets every position.
        from qp.routing import runtime_catalog
        from qp.store import PlanError
        failures = []
        for value in every_substitution(CAP):
            for data in ({"capabilities": value}, {"available": value.get("providers", []) if isinstance(value, dict)
                                                   else value}):
                try:
                    runtime_catalog(data)
                except PlanError:
                    pass
                except Exception as exc:  # noqa: BLE001 - any other exception is the defect under test
                    failures.append((json.dumps(data)[:160], repr(exc)))
        self.assertEqual(failures[:10], [], f"{len(failures)} capability shapes raised a traceback")



class NestedParsers(unittest.TestCase):
    """Each parser below the top level refuses a wrong nested value with PlanError, never a traceback."""

    def test_every_nested_substitution_parses_or_refuses(self):
        from qp import build, delegate_actions, drift, ears, evidence, signals
        from qp.store import PlanError
        tdd = {"test": "t", "command": "c", "red": {"exit_code": 1, "result": "Assertion failed"},
               "green": {"exit_code": 0, "result": "OK"}, "revision": 2}
        met = {**{k: v for k, v in tdd.items() if k != "red"}, "already_met": {"exit_code": 0, "result": "OK",
                                                                               "reason": "Already met"}}
        edd = {**BASELINE, "pass_rate": 0.9}
        full_task = {**task("T-001"), "context": {"route": [{"path": "a.py", "symbols": ["f"], "why": "Change"}],
                                                  "skip": ["b"]}, "verify": {"command": "true", "timeout_seconds": 60},
                     "depends": []}
        parsers = [
            ("tdd evidence", tdd, lambda v: evidence.evidence_for("TDD", v, reopened=True)),
            ("already_met", met, lambda v: evidence.evidence_for("TDD", v, reopened=True)),
            ("edd evidence", edd, lambda v: evidence.evidence_for("EDD", v)),
            ("verify evidence", VERIFIED, lambda v: evidence.evidence_for("verify-only", v)),
            ("spec", {**SPEC, "design": "D", "scope": ["s"]}, ears.spec_fields),
            ("drift task", {"requirements": [NEW_REQ], "checklist": ["Do"], "title": "T", "files": ["a.py"],
                            "context": full_task["context"], "verify": full_task["verify"]}, drift.drift_task),
            ("tasks", [full_task], lambda v: build.build_tasks(v, {})),
            ("signals", {"hard": ["migration"], "soft": ["three-modules"]}, signals.signals),
            ("candidate", {"candidate": {"provider": "p", "model": "m"}, "failure": "quota"},
             lambda v: delegate_actions.failure_report(v, "implement", {"quota", "rate_limit", "other"})),
        ]
        failures = []
        for name, sample, parse in parsers:
            for value in every_substitution(sample):
                try:
                    parse(value)
                except PlanError:
                    pass
                except Exception as exc:  # noqa: BLE001 - any other exception is the defect under test
                    failures.append((name, json.dumps(value)[:160], repr(exc)))
        self.assertEqual(failures[:10], [], f"{len(failures)} nested shapes raised a traceback")



class NestedKinds(LabCase):
    """P2-6: a nested null or wrong kind names its dotted path, the kinds expected, the kind found, and a hint."""

    def test_nested_null_in_a_drift_spec(self):
        self.ready(task("T-001"), task("T-002"))
        error = self.lab.refuse("invalid_request", "drift", **KEY, **ONE, reason="Now",
                                spec={"requirements": [NEW_REQ], "acceptance": None})
        self.assertEqual((error["field"], error["expected"], error["found"]), ("spec.acceptance", ["array"], "null"))
        self.assertIn("placeholder", error["hint"])

    def test_nested_wrong_kind_in_a_task(self):
        self.lab.send("init", **KEY, title="t", spec=SPEC, tasks=[task("T-001")])
        error = self.lab.refuse("invalid_request", "revise", **KEY, reason="r",
                                tasks=[{**task("T-002"), "checklist": "Verify"}])
        self.assertEqual((error["field"], error["expected"], error["found"]), ("tasks[0].checklist", ["array"], "string"))
        self.assertTrue(error["hint"])



if __name__ == "__main__":
    unittest.main()
