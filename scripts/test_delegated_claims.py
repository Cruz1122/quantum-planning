"""Delegated claims: launch IDs, the runtime catalog, and the coordinator requests around them."""
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from testkit import Filler, Lab, has_recovery
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_drift import LabCase
from test_guidance_oracle import CAP, KEY, LEAD, SPEC, task

ONE = {"task_id": "T-001"}


def expired_peer(lab):
    """A plan of another project in the same HOME that expired: a refused or no-op request must not collect it."""
    peer = Lab(lab.root / "peer")
    peer.env.update(HOME=str(lab.home), TMPDIR=str(lab.tmp))
    path = Path(peer.send("init", key="expired", title="Old", spec={"outcome": "Old"})["path"]) / "plan.json"
    document = json.loads(path.read_text())
    document["updated_at"] = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    path.write_text(json.dumps(document))
    return path



class LaunchIds(unittest.TestCase):
    """review-r6 stale-repeat, done_unknown and null-launch probes."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.lab = Lab(Path(directory.name))
        self.lab.send("init", **KEY, title="Launch IDs", spec=SPEC, tasks=[task("T-001"), task("T-002")])
        self.lab.send("orchestrate", **LEAD, action="start")

    def test_an_unknown_launch_id_on_a_done_inline_task_is_refused_before_any_write_or_gc(self):
        claim = self.lab.send("next", **LEAD, task_id="T-001", worker="inline-T-001", parallel=True)
        request = Filler()("complete", claim["brief"]["commands"]["complete"])
        self.lab.send("complete", **request)
        expired = expired_peer(self.lab)
        before = self.lab.tree()
        status_done = {**LEAD, **ONE, "worker": claim["worker"], "status": "done", "evidence": request["evidence"]}
        for command, body in (("complete", request), ("task-status", status_done)):
            with self.subTest(command=command):
                result = self.lab.raw(command, **body, launch_id="never-issued")
                self.assertFalse(result["ok"], result)
                self.assertTrue(has_recovery(result["error"]), result)
                # An inline task never issued a launch: the refusal says to drop the field, not to stop a run.
                self.assertEqual(result["error"]["code"], "invalid_request", result)
                self.assertIn("Drop launch_id", result["error"]["message"], result)
                self.assertEqual(self.lab.tree(), before)
                self.assertTrue(expired.exists())

    def test_an_explicit_null_launch_id_is_invalid_and_writes_nothing(self):
        before = self.lab.tree()
        error = self.lab.refuse("invalid_request", "drift", **KEY, **ONE, reason="Changed", launch_id=None,
                                task={"checklist": ["Another verification"]})
        self.assertEqual(error["field"], "launch_id", error)
        self.assertTrue(has_recovery(error), error)
        self.assertEqual(self.lab.tree(), before)

    def test_a_resent_failure_report_changes_nothing_and_collects_nothing(self):
        claim = self.lab.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=CAP)
        report = {**KEY, **ONE, "action": "launch-failed", "launch_id": claim["launch_id"],
                  "candidate": claim["route"], "failure": "quota"}
        moved = self.lab.send("delegate", **report)
        self.assertNotEqual(moved["launch_id"], claim["launch_id"])
        expired = expired_peer(self.lab)
        before = self.lab.tree()
        self.lab.refuse("stale_launch", "delegate", **{**report, "launch_id": "never-issued"})
        self.assertEqual(self.lab.tree(), before)
        repeat = self.lab.send("delegate", **report)
        self.assertNotIn("gc", repeat)
        self.assertEqual(self.lab.tree(), before)
        self.assertTrue(expired.exists())

    def test_delegate_accepts_the_coordinator_a_haiku_run_sent(self):
        claim = self.lab.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=CAP)
        moved = self.lab.send("delegate", **LEAD, **ONE, action="launch-failed", launch_id=claim["launch_id"],
                              candidate=claim["route"], failure="quota")
        self.assertTrue(moved["dispatch"], moved)
        self.lab.refuse("not_coordinator", "delegate", **KEY, **ONE, coordinator="other", action="launch-failed",
                        launch_id=moved["launch_id"], candidate=moved["route"], failure="quota")



class Capabilities(LabCase):
    """P2-7: a delegated claim needs the runtime catalog, in its documented shape."""

    def test_a_delegated_claim_without_capabilities_is_refused(self):
        self.ready(task("T-001"), gated=False)
        error = self.lab.refuse("invalid_request", "next", **LEAD, **ONE, delegated=True, parallel=True)
        self.assertEqual(error["field"], "capabilities")
        self.assertIn("providers", json.dumps(error["expected_shape"]))
        self.assertEqual(error["next_request"]["request"]["capabilities"], None)
        self.assertEqual(self.plan()["tasks"]["T-001"]["status"], "pending")

    def test_a_malformed_provider_entry_is_refused(self):
        self.ready(task("T-001"), gated=False)
        for providers, field in (([None], "capabilities.providers[0]"),
                                 ([{"canRunChildTask": True, "models": []}], "capabilities.providers[0].providerInstanceId"),
                                 ([{"providerInstanceId": "p", "canRunChildTask": True, "models": [{"x": 1}]}],
                                  "capabilities.providers[0].models[0].id"),
                                 ([{"providerInstanceId": "p", "canRunChildTask": True, "models": [
                                     {"id": "m1", "options": [{"id": "effort", "values": [None, "high"]}]}]}],
                                  "capabilities.providers[0].models[0].options[0].values[0]")):
            error = self.lab.refuse("invalid_request", "next", **LEAD, **ONE, delegated=True, parallel=True,
                                    capabilities={"providers": providers})
            self.assertEqual(error["field"], field)
            self.assertIn("expected_shape", error)

    def test_a_routed_claim_still_dispatches(self):
        self.ready(task("T-001"), gated=False)
        claim = self.lab.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=CAP)
        self.assertTrue(claim["dispatch"])
        self.assertIsNotNone(claim["route"])



class DelegatedClaimFriction(LabCase):
    """dogfood-r7: requests the low-effort agents sent that failed or led them astray."""

    def test_a_second_delegated_claim_without_parallel_names_the_parallel_request(self):
        self.ready(task("T-001"), task("T-002"), gated=False)
        self.lab.send("next", **LEAD, **ONE, delegated=True, capabilities=CAP)
        busy = self.lab.send("next", **LEAD, task_id="T-002", delegated=True, capabilities=CAP)
        self.assertEqual(busy["state"], "busy")
        request = busy["next_request"]["request"]
        self.assertEqual((busy["next_request"]["command"], request["delegated"], request["parallel"]),
                         ("next", True, True))
        claim = self.lab.send("next", **request)
        self.assertTrue(claim["dispatch"])

    def test_track_derives_the_worker_from_the_launch(self):
        self.ready(task("T-001"), gated=False)
        claim = self.lab.send("next", **LEAD, **ONE, delegated=True, parallel=True, capabilities=CAP)
        tracked = self.lab.send("orchestrate", **LEAD, action="track", **ONE, launch_id=claim["launch_id"],
                                run_id="run-1")
        self.assertEqual(tracked["next_action"], "await_event")

    def test_a_write_path_with_a_trailing_slash_is_normalized(self):
        created = self.lab.send("init", **KEY, title="t", spec=SPEC,
                                tasks=[{**task("T-001"), "files": ["evals/", "./src/app.py"]}])
        self.assertEqual(created["next_action"], "dispatch")
        self.assertEqual(self.plan()["tasks"]["T-001"]["files"], ["evals", "src/app.py"])

    def test_expected_revision_is_accepted_by_every_plan_write(self):
        created = self.lab.send("init", **KEY, title="t", spec=SPEC, tasks=[task("T-001")])
        started = self.lab.send("orchestrate", **LEAD, action="start", expected_revision=created["revision"])
        self.assertEqual(started["next_action"], "dispatch")
        error = self.lab.refuse("stale_revision", "drift", **KEY, **ONE, reason="r", task={"title": "x"},
                                expected_revision=created["revision"])
        self.assertTrue(has_recovery(error))

    def test_protocol_and_classify_accept_a_plan_key(self):
        self.assertEqual(self.lab.send("protocol", **KEY, discipline="TDD")["discipline"], "TDD")
        self.assertEqual(self.lab.send("classify", **KEY, unit={"deterministic_change": True})["discipline"], "TDD")



if __name__ == "__main__":
    unittest.main()
