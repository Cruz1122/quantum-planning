"""Round eight: the seventh review's findings (review-r7) and the seventh dogfood round (dogfood-r7), as regression tests.

Each test drives the real CLI through a Lab. The fixtures follow the review's repro scripts, cut to the transitions each
finding is about.
"""
import json
import tempfile
import unittest
from pathlib import Path

from testkit import BASELINE, VERIFIED, Filler, Lab, has_recovery
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_guidance_oracle import CAP, KEY, LEAD, NEW_REQ, NEW_SPEC, NEW_TASK, SPEC, task

ONE = {"task_id": "T-001"}
RED = {"test": "t", "command": "true", "red": {"exit_code": 1, "result": "AssertionError: 1 != 2"},
       "green": {"exit_code": 0, "result": "OK"}}
MET = {"test": "t", "command": "true", "already_met": {"exit_code": 0, "result": "passed", "reason": "already does"},
       "green": {"exit_code": 0, "result": "OK"}}
STALE = {"commands": [{"command": "verify-original", "result": "Original requirement passed", "exit_code": 0}]}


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


class EddAfterDrift(Base):
    """P1-1: a baseline recorded before a drift cannot speak for the changed requirement."""

    def test_a_reopened_edd_task_needs_and_accepts_a_new_baseline(self):
        self.ready(task("T-001", "EDD"), task("T-009"), gated=False)
        hold = self.claim()
        self.lab.send("prepare-edd", **Filler()("prepare-edd", hold["brief"]["commands"]["prepare_edd"]))
        self.assertTrue(self.complete(hold, {**BASELINE, "pass_rate": 0.95})["ok"])
        self.drift(task=NEW_TASK, spec=NEW_SPEC)
        hold = self.claim(worker="w2")
        commands = hold["brief"]["commands"]
        self.assertIn("prepare_edd", commands)
        self.assertIsNone(commands["complete"]["evidence"]["dataset"])
        self.assertIn("baseline", hold["brief"]["reopened"]["hint"])
        # Completing on the old baseline fails: there is none until a new one is saved.
        refused = self.complete(hold, {**BASELINE, "pass_rate": 0.95, "revision": 2})
        self.assertEqual(refused["error"]["code"], "invalid_evidence")
        fresh = {**BASELINE, "dataset": "set for the changed requirement", "threshold": 0.9}
        saved = self.lab.send("prepare-edd", **{**commands["prepare_edd"], "baseline": fresh})
        self.assertEqual(saved["commands"]["complete"]["evidence"]["dataset"], fresh["dataset"])
        old = self.complete(hold, {**BASELINE, "pass_rate": 0.96, "revision": 2})
        self.assertEqual(old["error"]["code"], "invalid_evidence")
        self.assertTrue(self.complete(hold, {**fresh, "pass_rate": 0.95, "revision": 2})["ok"])


class ReviseGates(Base):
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


class ConvergeAfterEscalation(Base):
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


class AlreadyMet(Base):
    """P1-4: already_met is for a task that was done before its drift; any other drifted task records a red run."""

    def test_a_pending_task_that_drifts_needs_a_red_run(self):
        self.ready(task("T-001", "TDD"), task("T-002", "TDD"), gated=False)
        self.drift("T-002", task={"title": "Renamed"})
        hold = self.claim("T-002")
        self.assertNotIn("reopened", hold["brief"])
        self.assertEqual(hold["brief"]["revised"]["revision"], 2)
        self.assertNotIn("already_met", hold["brief"]["revised"]["hint"].replace("never already_met", ""))
        self.assertEqual(hold["brief"]["commands"]["complete"]["evidence"]["revision"], 2)
        refused = self.complete(hold, {**MET, "revision": 2})
        self.assertEqual(refused["error"]["code"], "invalid_evidence")
        self.assertTrue(self.complete(hold, {**RED, "revision": 2})["ok"])

    def test_a_claimed_task_that_drifts_needs_a_red_run(self):
        self.ready(task("T-001", "TDD"), gated=False)
        hold = self.claim(worker="w1")
        self.lab.send("drift", **KEY, **ONE, worker="w1", reason="Changed", task=NEW_TASK)
        hold = self.claim(worker="w2")
        self.assertIn("revised", hold["brief"])
        self.assertEqual(self.complete(hold, {**MET, "revision": 2})["error"]["code"], "invalid_evidence")

    def test_a_done_task_that_drifts_may_record_already_met(self):
        self.ready(task("T-001", "TDD"), task("T-009"), gated=False)
        self.assertTrue(self.complete(self.claim(), RED)["ok"])
        self.drift(task=NEW_TASK)
        hold = self.claim(worker="w2")
        self.assertEqual(hold["brief"]["reopened"]["revision"], 2)
        self.assertTrue(self.complete(hold, {**MET, "revision": 2})["ok"])

    def test_a_done_task_stays_reopened_through_a_second_drift(self):
        self.ready(task("T-001", "TDD"), task("T-009"), gated=False)
        self.assertTrue(self.complete(self.claim(), RED)["ok"])
        self.drift(task=NEW_TASK)
        self.drift(task={"checklist": ["Write a failing test v3", "Pass"]})
        hold = self.claim(worker="w2")
        self.assertEqual(hold["brief"]["reopened"]["revision"], 3)
        self.assertTrue(self.complete(hold, {**MET, "revision": 3})["ok"])


class Forgery(Base):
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


class SameRequirements(Base):
    """P2-5: resending the approved requirements after a hard drift says they must differ."""

    def test_unchanged_or_duplicated_requirements_are_refused_with_recovery(self):
        self.ready(task("T-001"))
        self.drift(hard=["migration"])
        for requirements in (SPEC["requirements"], SPEC["requirements"] * 2):
            error = self.lab.refuse("requirements_unchanged", "revise", **KEY, reason="Same",
                                    spec={"requirements": requirements, "acceptance": SPEC["acceptance"]})
            self.assertEqual(error["next_request"]["command"], "revise")
            self.assertIn("differ", error["message"])
        revised = self.lab.send("revise", **KEY, spec=NEW_SPEC, reason="Cover the migration")
        self.assertEqual(revised["next_action"], "approve_requirements")


class NestedKinds(Base):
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


class Capabilities(Base):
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


class Dependents(Base):
    """P2-8: dependents of a drifted task stay listed in status until each is drifted."""

    def test_done_and_running_dependents_are_kept_and_repeated(self):
        self.ready(task("T-001"), task("T-002", depends=["T-001"]), task("T-003", depends=["T-001"]), gated=False)
        for tid in ("T-001", "T-002"):
            self.assertTrue(self.complete(self.claim(tid))["ok"])
        running = self.claim("T-003", worker="w3")
        result = self.drift(spec=NEW_SPEC, task=NEW_TASK)
        self.assertIn("T-003", result["hint"])
        status = self.lab.send("orchestrate", **KEY)
        listed = {entry["id"]: entry["status"] for entry in status["dependent_checks"]}
        self.assertEqual(listed, {"T-002": "done", "T-003": "in_progress"})
        self.assertTrue(self.complete(running)["ok"])
        self.drift("T-002", task={"checklist": ["Verify again"]})
        status = self.lab.send("orchestrate", **KEY)
        self.assertEqual([entry["id"] for entry in status["dependent_checks"]], ["T-003"])
        self.assertEqual(self.plan()["dependent_checks"], {"T-003": ["T-001"]})

    def test_finalize_repeats_the_dependents(self):
        self.ready(task("T-001"), task("T-002", depends=["T-001"]))
        for tid in ("T-001", "T-002"):
            self.assertTrue(self.complete(self.claim(tid))["ok"])
        result = self.through_gates(self.drift(task={"checklist": ["Verify v2"]}))
        hold = self.lab.send(result["next_request"]["command"], **Filler()("next", result["next_request"]["request"]))
        final = self.complete(hold, {**VERIFIED, "revision": 2})
        # Final validation waits for the listed dependent (review r8): the step is its acknowledgement.
        self.assertEqual(final["next_action"], "check_dependents")
        self.assertEqual(final["next_request"]["command"], "revise")
        self.assertEqual([entry["id"] for entry in final["dependent_checks"]], ["T-002"])


class LegacyDrift(Base):
    """P2-9: a done task drifted by the round-6 CLI reads as reopened, so its pre-drift evidence is stale."""

    def test_a_round_six_drift_of_a_done_task_migrates_on_read(self):
        self.ready(task("T-001"), task("T-009"), gated=False)
        self.assertTrue(self.complete(self.claim(worker="w1"), STALE)["ok"])
        state = self.plan()
        # What the round-6 CLI left after the drift and its approval: no marker, the worker retired, a drift logged.
        entry = state["tasks"]["T-001"]
        for field in ("evidence", "worker", "execution", "preserved"):
            entry.pop(field, None)
        entry.update(status="pending", retired_workers=["w1"])
        state["log"].append({"at": state["updated_at"], "action": "drift", "reason": "T-001 Checklist changed"})
        self.lab.plan_path.write_text(json.dumps(state))
        hold = self.claim(worker="w3")
        self.assertEqual(hold["brief"]["reopened"]["revision"], 2)
        self.assertEqual(self.complete(hold, STALE)["error"]["code"], "stale_evidence")


class Minor(Base):
    def test_stale_evidence_hint_matches_a_template_without_revision(self):
        self.ready(task("T-001"), task("T-009"), gated=False)
        error = self.complete(self.claim(), {**VERIFIED, "revision": 2})["error"]
        self.assertEqual(error["code"], "stale_evidence")
        self.assertNotIn("revision", error["commands"]["complete"]["evidence"])
        self.assertNotIn("already carries", error["hint"])


class DogfoodFriction(Base):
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
