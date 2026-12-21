"""Round eight: the eighth review's findings (review-r8) and the eighth dogfood round, as expected failures.

Each test drives the real CLI through a Lab and asserts the behavior the finding asks for. Every test is marked as an
expected failure because the CLI does not behave this way yet.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from testkit import BASELINE, VERIFIED, Filler, Lab
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_guidance_oracle import KEY, LEAD, NEW_REQ, NEW_SPEC, NEW_TASK, SPEC, task

MET = {"test": "t", "command": "true", "already_met": {"exit_code": 0, "result": "passed", "reason": "already does"},
       "green": {"exit_code": 0, "result": "OK"}}


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.lab = Lab(Path(directory.name))

    def plan(self):
        return json.loads(self.lab.plan_path.read_text())

    def ready(self, *tasks, gated=True):
        if gated:
            self.lab.send("init", **KEY, title="Gated", signals={"hard": ["requested-spec"]}, spec=SPEC)
            self.lab.send("approve", **KEY, phase="requirements")
            self.lab.send("revise", **KEY, spec={"design": "Store each change."}, reason="Design")
            self.lab.send("approve", **KEY, phase="design")
            self.lab.send("revise", **KEY, tasks=list(tasks), reason="Tasks")
        else:
            self.lab.send("init", **KEY, title="Ungated", spec=SPEC, tasks=list(tasks))
        return self.lab.send("orchestrate", **LEAD, action="start")

    def claim(self, task_id="T-001", worker=None):
        return self.lab.send("next", **LEAD, task_id=task_id, worker=worker or f"w-{task_id}-{len(self.lab.trace)}",
                             parallel=True)

    def complete(self, hold, evidence=None, **extra):
        request = Filler()("complete", hold["brief"]["commands"]["complete"])
        if evidence is not None:
            request["evidence"] = evidence
        return self.lab.raw("complete", **{**request, **extra})

    def drift(self, task_id="T-001", **values):
        return self.lab.send("drift", **KEY, task_id=task_id, reason="Changed behavior", **values)

    def through_gates(self, result):
        """Approve each gate a drift reopened, as the user would, until the plan dispatches again."""
        fill = Filler()
        for _ in range(12):
            if result["next_action"] == "dispatch":
                return result
            step = result["next_request"]
            result = self.lab.send(step["command"], **fill(step["command"], step["request"]))
        self.fail(self.lab.trace[-12:])


class P1(Base):
    @unittest.expectedFailure
    def test_p1_revise_replace_tasks_keeps_a_claimed_tasks_drift_so_already_met_is_refused(self):
        self.ready(task("T-001", "TDD"), task("T-002"), gated=False)
        hold = self.claim(worker="w1")
        self.drift("T-001", worker=hold["worker"], task={"title": "Renamed"})
        revised = self.lab.send("revise", **KEY, reason="reword",
                                replace_tasks=[{**task("T-001", "TDD"), "title": "Reworded"}])
        self.assertTrue(revised["ok"], revised)
        hold = self.claim(worker="w2")
        refused = self.complete(hold, {**MET, "revision": 2})
        self.assertFalse(refused["ok"], refused)
        self.assertNotEqual(self.plan()["tasks"]["T-001"]["status"], "done")


class P2Edd(Base):
    @unittest.expectedFailure
    def test_p2_prepare_edd_refuses_a_baseline_identical_to_the_pre_drift_one(self):
        self.ready(task("T-001", "EDD"), task("T-009"), gated=False)
        hold = self.claim(worker="w1")
        prep = self.lab.send("prepare-edd", **Filler()("prepare-edd", hold["brief"]["commands"]["prepare_edd"]))
        old_base = self.plan()["tasks"]["T-001"]["eval_baseline"]
        first = self.lab.raw("complete", **Filler()("complete", prep["commands"]["complete"]))
        self.assertTrue(first["ok"], first)
        self.drift("T-001", task=NEW_TASK, spec=NEW_SPEC)
        self.claim(worker="w2")
        again = self.lab.raw("prepare-edd", **KEY, task_id="T-001", worker="w2", baseline=old_base)
        self.assertFalse(again["ok"], again)
        self.assertNotIn("eval_baseline", self.plan()["tasks"]["T-001"], again)


class P2ReviseAfterDone(Base):
    @unittest.expectedFailure
    def test_p2_revise_changing_requirements_does_not_leave_a_done_task_silently_done(self):
        self.ready(task("T-001"), task("T-002"))
        self.assertTrue(self.complete(self.claim("T-001"), VERIFIED)["ok"])
        responses = []
        response = self.lab.raw("revise", **KEY, spec=NEW_SPEC, reason="changed requirements")
        responses.append(response)
        while response["ok"] and response.get("next_action") not in ("dispatch", "finalize", "complete", None):
            step = response["next_request"]
            response = self.lab.send(step["command"], **Filler()(step["command"], step["request"]))
            responses.append(response)
        self.assertTrue(response["ok"], response)
        responses.append(self.lab.send("orchestrate", **KEY))
        task1 = self.plan()["tasks"]["T-001"]
        checks = {entry["id"] for result in responses for entry in result.get("dependent_checks") or []}
        warnings = [text for result in responses for text in (*result.get("warnings", []), result.get("hint") or "")]
        reopened = task1["status"] != "done"
        listed = "T-001" in checks
        warned = any("T-001" in str(text) for text in warnings)
        self.assertTrue(reopened or listed or warned,
                        {"task": task1, "dependent_checks": sorted(checks), "warnings": warnings})


class P2DependentChecks(Base):
    @unittest.expectedFailure
    def test_p2_dependent_checks_can_be_acknowledged_and_finalize_waits_for_them(self):
        self.ready(task("T-001"), task("T-002", depends=["T-001"]))
        self.assertTrue(self.complete(self.claim("T-001"), VERIFIED)["ok"])
        self.assertTrue(self.complete(self.claim("T-002"), VERIFIED)["ok"])
        drifted = self.drift("T-001", task={"checklist": ["Verify again"]})
        self.assertTrue(drifted["ok"], drifted)
        self.through_gates(drifted)
        hold = self.claim("T-001", worker="w2")
        evidence = {"commands": [{"command": "true", "result": "Checked again", "exit_code": 0}], "revision": 2}
        self.assertTrue(self.complete(hold, evidence)["ok"])
        status = self.lab.send("orchestrate", **KEY)
        self.assertEqual([entry["id"] for entry in status.get("dependent_checks") or []], ["T-002"])
        final = {"commands": [{"command": "true", "result": "Accepted", "exit_code": 0}], "revision": 2}
        refused = self.lab.raw("finalize", **LEAD, evidence=final)
        self.assertFalse(refused["ok"], refused)
        acknowledged = self.lab.raw("revise", **KEY, acknowledge=["T-002"], reason="Checked T-002 against the change")
        self.assertTrue(acknowledged["ok"], acknowledged)
        self.assertNotIn("dependent_checks", self.plan())
        closed = self.lab.send("finalize", **LEAD, evidence=final)
        self.assertEqual(closed["next_action"], "complete")


class Minor(Base):
    @unittest.expectedFailure
    def test_minor_digest_refuses_reordered_commands_and_paths_refuse_nul_and_agree_on_double_slash(self):
        self.ready(task("T-001"), task("T-002"), gated=False)
        hold = self.claim("T-001")
        evidence = {"commands": [{"command": "true", "result": "Verified", "exit_code": 0},
                                 {"command": "make", "result": "ok", "exit_code": 0}]}
        self.assertTrue(self.complete(hold, evidence)["ok"])
        self.drift("T-001", task={"checklist": ["Verify again"]})
        hold = self.claim("T-001", worker="w2")
        reordered = {"commands": evidence["commands"][::-1]}
        refused = self.complete(hold, {**reordered, "revision": 2})
        self.assertFalse(refused["ok"], refused)
        outcomes = {}
        for index, path in enumerate(("a\x00b", ".//etc/passwd", "a//b")):
            response = self.lab.raw("init", key=f"paths-{index}", title="p", spec=SPEC,
                                    tasks=[{**task("T-001"), "files": [path]}])
            outcomes[path] = response["ok"]
        self.assertFalse(outcomes["a\x00b"], outcomes)
        self.assertEqual(outcomes[".//etc/passwd"], outcomes["a//b"], outcomes)


class Dogfood(Base):
    @unittest.expectedFailure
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

    @unittest.expectedFailure
    def test_drift_dropping_a_requirement_another_task_lists_warns_naming_that_task(self):
        self.ready(task("T-001"), task("T-002"), gated=False)
        response = self.lab.raw("drift", **KEY, task_id="T-001", reason="Drop requirement", spec=NEW_SPEC,
                                task={"requirements": [NEW_REQ]})
        self.assertTrue(response["ok"], response)
        self.assertEqual(self.plan()["tasks"]["T-002"]["requirements"], [SPEC["requirements"][0]])
        notes = [str(text) for text in (*response.get("warnings", []), response.get("hint") or "")]
        self.assertTrue(any("T-002" in text for text in notes), response)

    @unittest.expectedFailure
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


class Coordinator(Base):
    @unittest.expectedFailure
    def test_revise_adds_a_disjoint_task_while_one_task_is_claimed(self):
        self.ready(task("T-001"), gated=False)
        self.claim("T-001", worker="w1")
        response = self.lab.raw("revise", **KEY, tasks=[task("T-003")], reason="Add an independent task")
        self.assertTrue(response["ok"], response)
        self.assertIn("T-003", self.plan()["tasks"])
        self.assertEqual(self.plan()["tasks"]["T-001"]["status"], "in_progress")

    @unittest.expectedFailure
    def test_a_revise_validation_error_does_not_recover_through_another_tasks_complete(self):
        self.ready(task("T-001"))
        self.claim("T-001", worker="w1")
        bad = {**task("T-003"), "context": {"route": [{"path": "/abs/file.py", "why": "Read the file"}]}}
        error = self.lab.refuse("invalid_request", "revise", **KEY, tasks=[bad], reason="Add a task")
        if error.get("next_request") is not None:
            self.assertEqual(error["next_request"]["command"], "revise", error)
        else:
            self.assertTrue(error.get("hint"), error)


if __name__ == "__main__":
    unittest.main()
