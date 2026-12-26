"""The references and SKILL.md state the rules the CLI enforces."""
import json
import tempfile
import unittest
from pathlib import Path

from testkit import Filler, Lab, SCRIPTS
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_guidance_oracle import KEY, LEAD, SPEC, task

SKILL = SCRIPTS.parent


ONE = {"task_id": "T-001"}



class DocumentedRules(unittest.TestCase):
    """dogfood-r6 questions the docs must answer."""

    def setUp(self):
        self.skill = (SKILL / "SKILL.md").read_text()
        self.execute = (SKILL / "references/execute.md").read_text()
        self.delegation = (SKILL / "references/delegation.md").read_text()
        self.tdd = (SKILL / "references/tdd.md").read_text()
        self.odd = (SKILL / "references/odd.md").read_text()

    def test_finalize_is_only_for_gated_sdd(self):
        for text in (self.skill, self.execute):
            self.assertRegex(text, r"ODD or ungated (?:SDD )?plan[^.]*`next_action: complete`")
        self.assertRegex(self.skill, r"\| `finalize` \|[^|]*\|[^|]*only[^|]*gated SDD")

    def test_a_full_two_provider_capabilities_example(self):
        block = json.loads(next(part for part in self.delegation.split("```json")[1:]
                                if "providerInstanceId" in part).split("```")[0])
        providers = block["providers"]
        self.assertEqual(len(providers), 2)
        for provider in providers:
            self.assertTrue({"providerInstanceId", "canRunChildTask", "models"} <= provider.keys())
            self.assertTrue({"id", "options"} <= provider["models"][0].keys())
        # The example routes as written: a delegated claim with it launches on one of its two providers.
        with tempfile.TemporaryDirectory() as directory:
            lab = Lab(Path(directory))
            lab.send("init", **KEY, title="Docs", spec=SPEC, tasks=[task("T-001")])
            lab.send("orchestrate", **LEAD, action="start")
            claim = lab.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=block)
            self.assertTrue(claim["dispatch"], claim)
            self.assertIn(claim["route"]["provider"], {"claudeAgent", "codex"})

    def test_run_id_timeout_resume_and_revision_rules(self):
        self.assertRegex(self.execute, r"`run_id`[^.]*`taskId`[^.]*opaque")
        self.assertRegex(self.execute, r"`timeout_seconds`[^.]*1 to 86400[^.]*default 900")
        self.assertRegex(self.skill, r"`resume` lists only open plans[^.]*`progress` with its `key`")
        self.assertRegex(self.execute, r"orchestrate`? `start`[^.]*revision")

    def test_the_revision_rule_matches_the_cli(self):
        # Only plan-shaping writes raise the plan revision; the doc lists them and says what leaves it unchanged.
        self.assertNotIn("Every accepted write raises", self.execute)
        self.assertRegex(self.execute, r"(?i)claims, tracks, completions[^.]*leave it unchanged")
        with tempfile.TemporaryDirectory() as directory:
            lab = Lab(Path(directory))
            lab.send("init", **KEY, title="Revision", spec=SPEC, tasks=[task("T-001"), task("T-002")])
            revision = lambda: json.loads(lab.plan_path.read_text())["revision"]  # noqa: E731
            self.assertEqual(revision(), 1)
            lab.send("orchestrate", **LEAD, action="start")
            self.assertEqual(revision(), 2)
            claim = lab.send("next", **LEAD, **ONE, worker="w1", parallel=True)
            lab.send("complete", **Filler()("complete", claim["brief"]["commands"]["complete"]))
            self.assertEqual(revision(), 2)
            lab.send("drift", **KEY, task_id="T-002", reason="Changed", task={"checklist": ["Redo"]})
            self.assertEqual(revision(), 3)

    def test_revise_blocked_differs_from_a_drifted_task(self):
        self.assertRegex(self.execute, r"`revise_blocked`[^.]*`task-status`[^.]*\. A drifted task")

    def test_tdd_documents_the_already_met_path_and_the_red_rule(self):
        self.assertIn("already_met", self.tdd)
        self.assertRegex(self.tdd, r"nonzero[^.]*failing assertion")
        self.assertIn("revision", self.execute)

    def test_odd_escalation_names_the_hard_value(self):
        self.assertRegex(self.odd, r"`hard`[^.]*`requested-spec`")

    def test_approvals_and_dependents_are_documented(self):
        self.assertRegex(self.execute, r"`approve_drift`[^.]*no claim runs")
        self.assertRegex(self.skill + self.execute, r"done dependent stays done")



if __name__ == "__main__":
    unittest.main()
