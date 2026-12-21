"""Approval gates, revise rules, ODD escalation and convergence."""


import unittest

from testkit import has_recovery
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_drift import LabCase
from test_guidance_oracle import GuidedState, KEY, LEAD, SPEC, task

RED = {"test": "t", "command": "true", "red": {"exit_code": 1, "result": "AssertionError: 1 != 2"},
       "green": {"exit_code": 0, "result": "OK"}}



class ReviseWhileClaimed(LabCase):
    def test_revise_adds_a_disjoint_task_while_one_task_is_claimed(self):
        self.ready(task("T-001"), gated=False)
        self.claim("T-001", worker="w1")
        response = self.lab.raw("revise", **KEY, tasks=[task("T-003")], reason="Add an independent task")
        self.assertTrue(response["ok"], response)
        self.assertIn("T-003", self.plan()["tasks"])
        self.assertEqual(self.plan()["tasks"]["T-001"]["status"], "in_progress")

    def test_a_revise_validation_error_does_not_recover_through_another_tasks_complete(self):
        self.ready(task("T-001"))
        self.claim("T-001", worker="w1")
        bad = {**task("T-003"), "context": {"route": [{"path": "/abs/file.py", "why": "Read the file"}]}}
        error = self.lab.refuse("invalid_request", "revise", **KEY, tasks=[bad], reason="Add a task")
        if error.get("next_request") is not None:
            self.assertEqual(error["next_request"]["command"], "revise", error)
        else:
            self.assertTrue(error.get("hint"), error)



class OddEscalation(GuidedState):
    """review-r6 odd-keep-escalation: every view of an exhausted exploration marks the escalation gate."""

    def test_a_kept_last_wave_marks_its_escalation_and_explains_hard(self):
        self.send("init", **KEY, title="Explore", spec={"outcome": "Test formats"})
        for _ in range(3):
            self.send("wave-open", **KEY, hypothesis="The format works", criterion="Preserves the tests")
            probe = self.send("wave-probe", **KEY, probe="Check the format")
            self.send("wave-probe", **KEY, probe_id=probe["probe_id"], evidence="Format preserves the record")
            r = self.send("wave-close", **KEY, decision="keep", evidence="Looks valid")
        views = {"close": r, "progress": self.send("progress", **KEY),
                 "wave-open": self.refuse("escalate", "wave-open", **KEY, hypothesis="Again", criterion="Works"),
                 "converge": self.refuse("invalid_request", "converge", **KEY, evidence="No actionable work",
                                         tasks=[])}
        for name, view in views.items():
            with self.subTest(view=name):
                self.assertEqual(view["user_gate"]["action"], "escalate", view)
                self.assertIn("requested-spec", view["hint"], view)
                self.assertIn("hard", view["hint"], view)
                self.assertEqual(view["commands"]["escalate"]["request"]["hard"], None, view)



class EscalationHints(GuidedState):
    """An error's own hint and the escalation hint both reach the reader; the gate names only commands.escalate."""

    def kept_three(self):
        self.send("init", **KEY, title="Explore", spec={"outcome": "Test formats"})
        for _ in range(3):
            self.send("wave-open", **KEY, hypothesis="The format works", criterion="Preserves the tests")
            probe = self.send("wave-probe", **KEY, probe="Check the format")
            self.send("wave-probe", **KEY, probe_id=probe["probe_id"], evidence="Format preserves the record")
            closed = self.send("wave-close", **KEY, decision="keep", evidence="Looks valid")
        return closed

    def test_a_converge_error_keeps_its_ears_hint(self):
        self.kept_three()
        from qp.ears import EARS_HINT
        error = self.refuse("invalid_request", "converge", **KEY, evidence="Kept",
                            tasks=[task("T-001", requirements=["The system persists changes."])])
        self.assertIn(EARS_HINT[:60], error["hint"], error)
        self.assertIn("requested-spec", error["hint"], error)

    def test_the_escalation_gate_does_not_hold_back_converge(self):
        closed = self.kept_three()
        self.assertEqual(closed["next_action"], "converge")
        rule = closed["user_gate"]["rule"]
        self.assertIn("commands.escalate", rule, closed)
        self.assertIn("converge", rule, closed)
        self.assertEqual(self.step(closed, "converge")["next_action"], "dispatch")



class ReviseGates(LabCase):
    """P1-2: revise is no side door around an approved spec or an approved task."""

    def test_changing_the_approved_outcome_reopens_requirements(self):
        self.ready(task("T-001"), task("T-002"))
        result = self.lab.send("revise", **KEY, spec={"outcome": "Delete all records instead"}, reason="Widen")
        self.assertEqual(result["next_action"], "approve_requirements")
        self.assertEqual(result["user_gate"]["action"], "approve_requirements")
        self.assertEqual(self.lab.send("next", **LEAD, task_id="T-001", worker="w1", parallel=True)["state"],
                         "awaiting_approval")

    def test_changing_the_approved_rollback_reopens_design(self):
        self.ready(task("T-001"))
        result = self.lab.send("revise", **KEY, spec={"rollback": "none", "verification": "none"}, reason="Loosen")
        self.assertEqual(result["next_action"], "approve_design")
        self.assertEqual(self.plan()["spec"]["design"], "Store each change.")

    def test_an_unchanged_value_reopens_nothing(self):
        self.ready(task("T-001"))
        result = self.lab.send("revise", **KEY, spec={"outcome": SPEC["outcome"]}, reason="Same")
        self.assertEqual(result["next_action"], "dispatch")

    def test_replace_tasks_cannot_weaken_an_approved_task(self):
        self.ready(task("T-001", "TDD"), task("T-002"))
        weaker = task("T-001", "verify-only", checklist=["Anything"])
        error = self.lab.refuse("invalid_request", "revise", **KEY, replace_tasks=[weaker], reason="Weaken")
        self.assertIn("drift", error["commands"])
        self.assertEqual(sorted(error["fields"]), ["checklist", "discipline"])
        self.assertEqual(self.plan()["tasks"]["T-001"]["discipline"], "TDD")
        renamed = self.lab.send("revise", **KEY, replace_tasks=[task("T-001", "TDD", title="Renamed")], reason="r")
        self.assertEqual(renamed["next_action"], "dispatch")

    def test_replace_tasks_cannot_change_a_reopened_task_on_an_ungated_plan(self):
        self.ready(task("T-001", "TDD"), task("T-002"), gated=False)
        self.assertTrue(self.complete(self.claim(), RED)["ok"])
        self.drift(task={"checklist": ["Write a failing test v2", "Pass"]})
        error = self.lab.refuse("invalid_request", "revise", **KEY, reason="Downgrade",
                                replace_tasks=[task("T-001", "verify-only", checklist=["Looks fine"])])
        self.assertIn("drift", error["commands"])

    def test_replace_tasks_cannot_change_a_task_awaiting_drift_approval(self):
        self.ready(task("T-001", "TDD"), task("T-002"))
        self.drift(task={"checklist": ["Write a failing test v2", "Pass"]})
        error = self.lab.refuse("invalid_request", "revise", **KEY, reason="Swap",
                                replace_tasks=[task("T-001", "TDD", checklist=["Looks fine"])])
        self.assertTrue(has_recovery(error))



class ConvergeAfterEscalation(LabCase):
    """P1-3: once the waves are spent without a kept wave, converge waits for the user's escalation decision."""

    def test_converge_after_three_killed_waves_is_refused_with_the_escalation(self):
        self.lab.send("init", **KEY, title="ODD", spec={"outcome": "Find the cause"})
        for _ in range(3):
            self.lab.send("wave-open", **KEY, hypothesis="The cache is stale", criterion="Reproduce once")
            self.lab.send("wave-close", **KEY, decision="kill", evidence="No reproduction")
        error = self.lab.refuse("escalate", "converge", **KEY, evidence="Guess", tasks=[task("T-001")])
        self.assertEqual(error["user_gate"]["action"], "escalate")
        self.assertEqual(error["next_request"]["request"]["hard"], None)
        self.assertEqual(self.plan()["phase"], "exploration")

    def test_converge_after_a_kept_last_wave_still_runs(self):
        self.lab.send("init", **KEY, title="ODD", spec={"outcome": "Find the cause"})
        for decision in ("kill", "kill", "keep"):
            self.lab.send("wave-open", **KEY, hypothesis="The cache is stale", criterion="Reproduce once")
            self.lab.send("wave-close", **KEY, decision=decision, evidence="Observed")
        self.assertEqual(self.lab.send("converge", **KEY, evidence="Kept", tasks=[task("T-001")])["phase"], "ready")



if __name__ == "__main__":
    unittest.main()
