"""Evidence after a drift: stale and discarded bodies, digests, and their hints."""
import json

import unittest

from testkit import Filler, SCRIPTS, VERIFIED
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_drift import LabCase
from test_guidance_oracle import GuidedState, KEY, LEAD, NEW_TASK, SPEC, task

SKILL = SCRIPTS.parent


# Evidence a worker recorded before a drift changed its task.
STALE = {"commands": [{"command": "verify-original", "result": "Original requirement passed", "exit_code": 0}]}


def assert_schema_valid(test):
    """The stored plan still matches schema/plan.schema.json, revision markers and already_met included."""
    import jsonschema
    schema = json.loads((SKILL / "schema/plan.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(json.loads(test.lab.plan_path.read_text()))



class DigestsAndPaths(LabCase):
    def test_digest_refuses_reordered_commands_and_paths_refuse_nul_and_agree_on_double_slash(self):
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



class StaleEvidence(GuidedState):
    """review-r6 done-task-stale-evidence and retired-worker-replays-stale-evidence."""

    def finish_inline(self, task_id, evidence):
        claim = self.send("next", **LEAD, task_id=task_id, worker=f"inline-{task_id}", parallel=True)
        self.send("complete", **{**Filler()("complete", claim["brief"]["commands"]["complete"]), "evidence": evidence})
        return claim

    def test_a_redone_task_refuses_evidence_recorded_before_its_drift(self):
        self.gated_ready(task("T-001"), task("T-002", depends=["T-001"]))
        self.finish_inline("T-001", STALE)
        self.finish_inline("T-002", STALE)
        drifted = self.send("drift", **KEY, task_id="T-001", reason="New format", task={"checklist": ["Verify it"]})
        # A done dependent stays done and is named, so the coordinator can drift it too when the change breaks it.
        self.assertEqual(drifted["dependents"], ["T-002"], drifted)
        self.assertIn("T-002", drifted["hint"], drifted)
        self.assertEqual(self.plan()["tasks"]["T-002"]["status"], "done")
        claim = self.step(self.follow(drifted, until="dispatch"), "dispatch")
        template = claim["brief"]["commands"]["complete"]
        self.assertEqual(template["evidence"]["revision"], 2, template)
        error = self.refuse("stale_evidence", "complete", **{**Filler()("complete", template), "evidence": STALE})
        self.assertEqual(error["commands"]["complete"]["evidence"]["revision"], 2, error)
        done = self.send("complete", **Filler()("complete", error["commands"]["complete"]))
        # Final validation waits for the done dependent's check (review r8): acknowledge it, then finalize.
        self.assertEqual(done["next_action"], "check_dependents", done)
        self.assertEqual(done["next_request"]["request"]["acknowledge"], ["T-002"], done)
        done = self.send("revise", **KEY, acknowledge=["T-002"], reason="T-002 holds under the new format")
        self.assertEqual(done["next_action"], "finalize", done)
        # One drift so far: final evidence names requirement revision 2, whatever other writes did.
        self.assertEqual(done["next_request"]["request"]["evidence"]["revision"], 2, done)
        self.refuse("stale_evidence", "finalize", **LEAD, evidence=STALE)
        self.assertEqual(self.follow(done)["next_action"], "complete")
        assert_schema_valid(self)

    def test_final_evidence_stays_current_across_writes_that_are_not_drifts(self):
        self.gated_ready(task("T-001"))
        self.finish_inline("T-001", STALE)
        drifted = self.send("drift", **KEY, task_id="T-001", reason="New format", task={"checklist": ["Verify it"]})
        claim = self.step(self.follow(drifted, until="dispatch"), "dispatch")
        done = self.send("complete", **Filler()("complete", claim["brief"]["commands"]["complete"]))
        template = done["next_request"]["request"]
        # A coordinator handoff during final validation moves the plan revision but changes no requirement.
        self.send("orchestrate", **LEAD, action="handoff", successor="next-lead", reason="Shift change")
        closed = self.send("finalize", **{**Filler()("finalize", template), "coordinator": "next-lead"})
        self.assertEqual(closed["next_action"], "complete", closed)

    def test_a_retired_workers_recovery_asks_for_new_evidence(self):
        self.gated_ready(task("T-001"))
        old = self.finish_inline("T-001", STALE)
        drifted = self.send("drift", **KEY, task_id="T-001", reason="New format", task={"checklist": ["Verify it"]})
        reopened = self.step(drifted, "approve_drift")
        self.assertEqual(reopened["next_action"], "dispatch")
        sent = {**Filler()("complete", old["brief"]["commands"]["complete"]), "evidence": STALE}
        error = self.refuse("retired_worker", "complete", **sent)
        recovery = error["next_request"]
        self.assertEqual(recovery["command"], "complete", error)
        self.assertNotIn("verify-original", json.dumps(recovery), error)
        self.assertEqual(recovery["request"]["evidence"]["revision"], 2, error)
        self.assertFalse(self.lab.raw("complete", **recovery["request"])["ok"], "an unfilled template must fail")
        self.assertEqual(self.send("complete", **Filler()("complete", recovery["request"]))["next_action"], "finalize")



class DiscardedEvidence(LabCase):
    """A drift keeps a digest of the evidence it discarded, and an identical body cannot complete the task again."""

    def test_the_discarded_evidence_with_a_new_revision_is_refused(self):
        self.ready(task("T-001"), task("T-009"), gated=False)
        self.assertTrue(self.complete(self.claim(), STALE)["ok"])
        self.drift(task=NEW_TASK)
        hold = self.claim(worker="w2")
        self.assertIn("copy of the discarded evidence is refused", hold["brief"]["reopened"]["hint"])
        forged = self.complete(hold, {**STALE, "revision": 2})
        self.assertEqual(forged["error"]["code"], "stale_evidence")
        self.assertIn("identical", forged["error"]["hint"])
        self.assertIn("complete", forged["error"]["commands"])
        self.assertTrue(self.complete(hold, {**VERIFIED, "revision": 2})["ok"])



class StaleEvidenceHint(LabCase):
    def test_stale_evidence_hint_matches_a_template_without_revision(self):
        self.ready(task("T-001"), task("T-009"), gated=False)
        error = self.complete(self.claim(), {**VERIFIED, "revision": 2})["error"]
        self.assertEqual(error["code"], "stale_evidence")
        self.assertNotIn("revision", error["commands"]["complete"]["evidence"])
        self.assertNotIn("already carries", error["hint"])



if __name__ == "__main__":
    unittest.main()
