"""Guidance the oracle checks: its own strength, recoveries and replays of model runs."""
import json
import tempfile
import unittest
from pathlib import Path

from testkit import BASELINE, Filler, Lab, VERIFIED, oracle
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_guidance_oracle import CAP, GuidedState, KEY, LEAD, NEW_REQ, NEW_SPEC, NEW_TASK, SPEC, task
from test_guidance_walks import guided

ONE = {"task_id": "T-001"}



class OracleStrength(unittest.TestCase):
    """review-r6 oracle-accepts-wrong-task and oracle-skips-invalid-payload."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.lab = Lab(Path(directory.name))
        self.lab.send("init", **KEY, title="Oracle", spec=SPEC, tasks=[task("T-001"), task("T-002")])
        self.lab.send("orchestrate", **LEAD, action="start")
        self.status = self.lab.send("progress", **KEY)

    def codes(self, problems):
        return {entry[-1]["code"] for entry in problems}

    def test_a_step_for_another_runnable_task_is_flagged(self):
        real = self.status["next_request"]["request"]
        wrong = {**real, "task_id": "T-002", "worker": "inline-T-002"}
        before = self.lab.tree()
        problems = oracle(self.lab, {**self.status, "next_request": {"command": "next", "request": wrong}})
        self.assertIn("wrong_target", self.codes(problems), problems)
        self.assertEqual(self.lab.tree(), before)

    def test_a_step_that_moves_nothing_is_flagged(self):
        problems = oracle(self.lab, {**self.status, "next_request": {"command": "progress", "request": KEY}})
        self.assertIn("no_transition", self.codes(problems), problems)

    def test_an_invalid_payload_is_flagged_even_when_its_signature_was_seen(self):
        step = self.status["next_request"]
        bad = {**self.status, "next_request": {**step, "request": {**step["request"], "worker": []}}}
        problems = []
        guided(self.lab, "oracle-dedup", self.status, problems)
        self.assertEqual(problems, [])
        guided(self.lab, "oracle-dedup", bad, problems)
        self.assertIn("invalid_payload", self.codes(problems), problems)

    def test_a_refused_next_request_is_flagged_even_with_recovery(self):
        # The CLI refuses this complete with a recovery next_request (not_coordinator), so only the stricter rule
        # catches a response that leads its reader into it.
        refused = {"command": "complete", "request": {**KEY, **ONE, "worker": "inline-T-001", "evidence": VERIFIED}}
        problems = oracle(self.lab, {**self.status, "next_request": refused})
        self.assertIn("refused_next_step", self.codes(problems), problems)

    def test_a_nonterminal_result_without_a_step_is_flagged(self):
        problems = oracle(self.lab, {**self.status, "next_action": "cancellation_pending", "next_request": None})
        self.assertIn("no_next_step", self.codes(problems), problems)



class Recovery(GuidedState):
    """dogfood-r6 DeepSeek and Haiku: each recovery step names every field it needs, in the mode the task ran in."""

    def delegated_claim(self, tasks):
        created = self.send("init", **KEY, title="Recovery", spec=SPEC, tasks=tasks)
        self.step(created, "dispatch")
        claim = self.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=CAP)
        # A fresh launch's step is to track it, and next_action says so.
        self.assertEqual((claim["next_action"], claim["next_request"]["request"]["action"]),
                         ("track_launch", "track"), claim)
        self.assertEqual(claim["next_request"]["request"]["launch_id"], claim["launch_id"])
        return claim

    def age(self, task_id):
        state = self.plan()
        state["tasks"][task_id]["launches"][-1]["deadline_at"] = "2000-01-01T00:00:00+00:00"
        self.lab.plan_path.write_text(json.dumps(state))

    def test_cancellation_pending_names_the_requeue_and_redispatch_stays_delegated(self):
        claim = self.delegated_claim([task("T-001"), task("T-002", depends=["T-001"])])
        self.step(claim, "track_launch")
        self.age("T-001")
        cancelled = self.step(self.send("orchestrate", **KEY), "recover_overdue")
        self.assertEqual(cancelled["next_action"], "cancellation_pending", cancelled)
        requeue = cancelled["next_request"]["request"]
        self.assertEqual((cancelled["next_request"]["command"], requeue["action"]), ("orchestrate", "requeue"))
        self.assertTrue({"coordinator", "task_id", "worker", "run_id", "launch_id", "stopped", "reason",
                         "storage"} <= requeue.keys(), requeue)
        self.assertEqual((requeue["stopped"], requeue["reason"]), (None, None))
        released = self.step(cancelled, "cancellation_pending")
        redispatch = released["next_request"]["request"]
        self.assertEqual((released["next_action"], redispatch.get("delegated"), redispatch.get("capabilities")),
                         ("dispatch", True, None), released)
        self.assertNotIn("worker", redispatch)
        again = self.step(released, "dispatch")
        self.assertTrue(again["dispatch"], again)

    def test_an_exhausted_claim_is_redispatched_inline(self):
        created = self.send("init", **KEY, title="Recovery", spec=SPEC, tasks=[task("T-001")])
        self.step(created, "dispatch")
        single = {"providers": CAP["providers"][:1]}
        claim = self.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=single)
        failed = self.send("delegate", **KEY, **ONE, action="launch-failed", launch_id=claim["launch_id"],
                           candidate=claim["route"], failure="quota")
        released = self.step(failed, "reconcile_launch")
        request = released["next_request"]["request"]
        self.assertEqual(released["next_action"], "dispatch")
        self.assertIn("worker", request)
        self.assertNotIn("delegated", request)



class ModelReplays(GuidedState):
    """dogfood-r6 Haiku, DeepSeek and Luna runs replayed: the agent sends only what the CLI emits or a brief holds."""

    TWO = {"providers": [
        {"providerInstanceId": "claudeAgent", "canRunChildTask": True,
         "models": [{"id": "claude-sonnet-5-5", "options": [{"id": "effort", "values": ["low", "medium", "high"]}]}]},
        {"providerInstanceId": "codex", "canRunChildTask": True,
         "models": [{"id": "gpt-6.2-sol", "options": [{"id": "reasoningEffort", "values": ["low", "medium", "high"]}]}]},
    ]}

    def worker_completes(self, brief, **evidence):
        """A delegated worker's completion event: it fills its brief's template with what it observed."""
        request = Filler(integration=["changed.py"])("complete", brief["commands"]["complete"])
        request["evidence"].update(evidence)
        return self.send("complete", **request)

    def test_haiku_replay(self):
        tdd = [task("T-001", "TDD", files=["slugify.py"]), task("T-002", "TDD", files=["text_utils.py"])]
        created = self.send("init", **KEY, title="Internal text helpers", spec=SPEC, tasks=tdd)
        self.step(created, "dispatch")
        first = self.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=self.TWO)
        # Another task is runnable, so the coordinator claims it before tracking the first launch.
        self.assertEqual(first["next_action"], "dispatch", first)
        second = self.send("next", **LEAD, task_id="T-002", delegated=True, parallel=True, capabilities=self.TWO)
        self.step(second, "track_launch")
        failed = self.send("delegate", **KEY, task_id="T-002", action="launch-failed",
                           launch_id=second["launch_id"], candidate=second["route"], failure="quota")
        tracked = self.step(failed, "track_launch")
        self.assertEqual(tracked["next_action"], "await_event")
        # The run timed out; the coordinator stops it and requeues with the template status gives.
        self.age_and_recover("T-002")
        r = self.send("orchestrate", **KEY)
        self.assertEqual(r["next_request"]["request"].get("delegated"), True, r)
        again = self.step(r, "dispatch", capabilities=self.TWO)
        self.step(again, "track_launch")
        self.worker_completes(first["brief"])
        done = self.worker_completes(again["brief"])
        self.assertEqual(done["next_action"], "complete", done)

    def age_and_recover(self, task_id):
        state = self.plan()
        state["tasks"][task_id]["launches"][-1]["deadline_at"] = "2000-01-01T00:00:00+00:00"
        self.lab.plan_path.write_text(json.dumps(state))
        r = self.step(self.send("orchestrate", **KEY), "recover_overdue")
        return self.step(r, "cancellation_pending")

    def test_haiku_drift_redo_when_the_requirement_is_already_met(self):
        created = self.send("init", **KEY, title="Helpers", spec=SPEC,
                            tasks=[task("T-001", "TDD"), task("T-002", depends=["T-001"])])
        self.step(created, "dispatch")
        claim = self.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=self.TWO)
        self.step(claim, "track_launch")
        self.worker_completes(claim["brief"])
        drifted = self.send("drift", **KEY, **ONE, reason="Whitespace must include tabs and newlines.", task=NEW_TASK)
        redo = self.step(drifted, "dispatch", capabilities=self.TWO)
        self.assertIn("already_met", redo["brief"]["reopened"]["hint"])
        self.step(redo, "track_launch")
        template = Filler(integration=["slugify.py"])("complete", redo["brief"]["commands"]["complete"])
        evidence = {key: value for key, value in template["evidence"].items() if key != "red"}
        evidence["already_met"] = {"exit_code": 0, "result": "The new tab test passed before any change",
                                   "reason": "split() already collapses tabs and newlines"}
        done = self.send("complete", **{**template, "evidence": evidence})
        self.assertEqual(done["next_action"], "dispatch", done)
        self.assertEqual(self.follow(done)["next_action"], "complete")

    def test_deepseek_replay(self):
        tasks = [task("T-001", "EDD", files=["prompts/classify.txt"]), task("T-002", "TDD", files=["classify.py"])]
        created = self.send("init", **KEY, title="Classifier", signals={"hard": [], "soft": ["external-acceptance"]},
                            spec=SPEC, tasks=tasks)
        self.step(created, "dispatch")
        edd = self.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=CAP)
        self.send("prepare-edd", **{**edd["brief"]["commands"]["prepare_edd"], "baseline": BASELINE})
        tdd = self.send("next", **LEAD, task_id="T-002", delegated=True, parallel=True, capabilities=CAP)
        r = self.step(tdd, "track_launch")
        self.step(r, "track_launch")
        released = self.age_and_recover("T-001")
        retry = self.step(released, "dispatch", capabilities=CAP)
        self.step(retry, "track_launch")
        brief = retry["brief"]["commands"]
        self.send("note", **{**brief["note"], "kind": "fact", "text": "The grader is a scripted stand-in"})
        self.worker_completes(retry["brief"])
        done = self.worker_completes(tdd["brief"])
        # An ungated plan closes at complete; finalize is only for gated SDD.
        self.assertEqual((done["next_action"], done["next_request"]), ("complete", None), done)

    def test_luna_replay(self):
        created = self.send("init", **KEY, title="Payments", signals={"hard": ["public-contract",
                                                                              "security-or-payments"]}, spec=SPEC)
        r = self.step(created, "approve_requirements")
        r = self.step(r, "propose_design")
        r = self.step(r, "approve_design")
        r = self.step(r, "add_tasks", tasks=[task("T-001", "TDD", files=["money.py", "test_money.py"])])
        claim = self.step(self.step(r, "dispatch"), "dispatch")
        done = self.step(claim, "resume_inline")
        self.assertEqual(done["next_action"], "finalize")
        drifted = self.send("drift", **KEY, **ONE, reason="Negative amounts must be rejected.",
                            spec={"requirements": [SPEC["requirements"][0], NEW_REQ],
                                  "acceptance": [*SPEC["acceptance"], NEW_SPEC["acceptance"][0]]},
                            task={"requirements": [SPEC["requirements"][0], NEW_REQ],
                                  "checklist": ["Write a failing test for negatives", "Reject negatives"]})
        redo = self.step(self.follow(drifted, until="dispatch"), "dispatch")
        template = Filler()("complete", redo["brief"]["commands"]["complete"])
        evidence = {key: value for key, value in template["evidence"].items() if key != "red"}
        evidence["already_met"] = {"exit_code": 0, "result": "The negative test passed on the existing parser",
                                   "reason": "The approved design already rejects negative amounts"}
        finished = self.send("complete", **{**template, "evidence": evidence})
        self.assertEqual(finished["next_action"], "finalize")
        self.assertEqual(self.follow(finished)["next_action"], "complete")



if __name__ == "__main__":
    unittest.main()
