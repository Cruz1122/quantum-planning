"""Drift lifecycle: snapshots, approvals, revision markers, EDD baselines and dependent checks."""
import json
import tempfile
import unittest
from pathlib import Path

from testkit import BASELINE, Filler, Lab, SCRIPTS, VERIFIED, has_recovery
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_guidance_oracle import GuidedState, KEY, LEAD, NEW_REQ, NEW_SPEC, NEW_TASK, SPEC, task

SKILL = SCRIPTS.parent


ONE = {"task_id": "T-001"}


THIRD_REQ = "When a record is published, the system shall keep its public fields."


THIRD_SPEC = {"requirements": [THIRD_REQ], "acceptance": ["Given a published record, When saved, Then it keeps them"]}


def assert_schema_valid(test):
    """The stored plan still matches schema/plan.schema.json, revision markers and already_met included."""
    import jsonschema
    schema = json.loads((SKILL / "schema/plan.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(json.loads(test.lab.plan_path.read_text()))


def legacy_drift(state, task_id, hard, revised):
    """Rewrite a drift into the shape stored before drifts carried their change: {reason, hard, revised}."""
    state["drifts"][task_id] = {"reason": "Old drift", "hard": hard, "revised": revised}
    state["tasks"][task_id].update(status="blocked", reason="Old drift")
    return state


RED = {"test": "t", "command": "true", "red": {"exit_code": 1, "result": "AssertionError: 1 != 2"},
       "green": {"exit_code": 0, "result": "OK"}}


STALE = {"commands": [{"command": "verify-original", "result": "Original requirement passed", "exit_code": 0}]}


MET = {"test": "t", "command": "true", "already_met": {"exit_code": 0, "result": "passed", "reason": "already does"},
       "green": {"exit_code": 0, "result": "OK"}}


class LabCase(unittest.TestCase):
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


class ReplaceTasksKeepsDrift(LabCase):
    def test_revise_replace_tasks_keeps_a_claimed_tasks_drift_so_already_met_is_refused(self):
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


class EddBaselineAfterDrift(LabCase):
    def test_prepare_edd_refuses_a_baseline_identical_to_the_pre_drift_one(self):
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


class ReviseAfterDone(LabCase):
    def test_revise_changing_requirements_does_not_leave_a_done_task_silently_done(self):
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


class DependentChecks(LabCase):
    def test_dependent_checks_can_be_acknowledged_and_finalize_waits_for_them(self):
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


REDONE = {"commands": [{"command": "true", "result": "Checked again", "exit_code": 0}], "revision": 2}


FINAL = {"commands": [{"command": "true", "result": "Accepted", "exit_code": 0}], "revision": 2}


class ApprovedRequirementChecks(LabCase):
    """review-r9 P1: done work is checked whenever the approved requirements change, whatever the phase."""

    def test_a_revise_owed_by_a_hard_drift_lists_done_work_and_finalize_waits(self):
        self.ready(task("T-001"), task("T-002"), task("T-003"))
        self.assertTrue(self.complete(self.claim("T-002"), VERIFIED)["ok"])
        self.drift("T-001", hard=["migration"])
        self.assertEqual(self.plan()["phase"], "requirements")
        revised = self.lab.send("revise", **KEY, spec=NEW_SPEC, reason="Owed requirements")
        self.through_gates(revised)
        self.assertEqual(self.plan().get("dependent_checks"), {"T-002": ["revise"]})
        self.assertTrue(self.complete(self.claim("T-003"), VERIFIED)["ok"])
        self.lab.send("approve", **KEY, phase="drift", task_id="T-001")
        self.assertTrue(self.complete(self.claim("T-001", worker="w2"), REDONE)["ok"])
        refused = self.lab.raw("finalize", **LEAD, evidence=FINAL)
        self.assertEqual(refused["error"]["code"], "dependent_checks_open", refused)
        self.lab.send("revise", **KEY, acknowledge=["T-002"], reason="T-002 holds under the new requirements")
        self.assertEqual(self.lab.send("finalize", **LEAD, evidence=FINAL)["next_action"], "complete")
        assert_schema_valid(self)

    def test_acknowledge_waits_for_the_changed_requirements_to_be_approved(self):
        self.ready(task("T-001"), task("T-002"))
        self.assertTrue(self.complete(self.claim("T-001"), VERIFIED)["ok"])
        self.lab.send("revise", **KEY, spec=NEW_SPEC, reason="R2")
        self.assertEqual(self.plan()["dependent_checks"], {"T-001": ["revise"]})
        early = self.lab.raw("revise", **KEY, acknowledge=["T-001"], reason="holds under R2")
        self.assertEqual(early["error"]["code"], "wrong_phase", early)
        self.assertEqual(early["error"]["field"], "acknowledge", early)
        self.assertTrue(has_recovery(early["error"]), early)
        revised = self.lab.send("revise", **KEY, spec=THIRD_SPEC, reason="R3 replaces R2")
        self.through_gates(revised)
        self.assertEqual(self.plan()["dependent_checks"], {"T-001": ["revise"]})
        self.assertTrue(self.complete(self.claim("T-002"), VERIFIED)["ok"])
        refused = self.lab.raw("finalize", **LEAD, evidence=VERIFIED)
        self.assertEqual(refused["error"]["code"], "dependent_checks_open", refused)
        assert_schema_valid(self)

    def test_a_spec_drift_lists_done_work_once_its_requirements_are_approved(self):
        self.ready(task("T-001"), task("T-002"))
        self.assertTrue(self.complete(self.claim("T-002"), VERIFIED)["ok"])
        drifted = self.drift("T-001", spec=NEW_SPEC, task=NEW_TASK)
        self.through_gates(drifted)
        self.assertIn("T-002", self.plan().get("dependent_checks", {}))

    def test_acknowledge_waits_while_the_drifted_dependency_is_claimed(self):
        self.ready(task("T-001"), task("T-002", depends=["T-001"]), task("T-003"), gated=False)
        self.assertTrue(self.complete(self.claim("T-001"), VERIFIED)["ok"])
        self.assertTrue(self.complete(self.claim("T-002"), VERIFIED)["ok"])
        self.drift("T-001", task={"checklist": ["Verify again"]})
        hold = self.claim("T-001", worker="w2")
        early = self.lab.raw("revise", **KEY, acknowledge=["T-002"], reason="holds")
        self.assertEqual(early["error"]["code"], "busy", early)
        self.assertEqual(early["error"]["tasks"], ["T-001"], early)
        self.assertTrue(has_recovery(early["error"]), early)
        self.assertTrue(self.complete(hold, REDONE)["ok"])
        self.assertTrue(self.lab.raw("revise", **KEY, acknowledge=["T-002"], reason="holds")["ok"])


class DriftSnapshots(GuidedState):
    """review-r6 second-hard-drift, actual_legacy and legacy probes: a drift leaves only after its section changed."""

    def test_a_second_hard_drift_owes_requirements_changed_since_that_drift(self):
        self.gated_ready(task("T-001"))
        first = self.send("drift", **KEY, task_id="T-001", reason="Records migrate.", hard=["migration"])
        revised = self.step(first, "propose_requirements", **NEW_SPEC, reason="Cover the migration")
        self.assertEqual(revised["next_action"], "approve_requirements")
        second = self.send("drift", **KEY, task_id="T-001", reason="The record is public.", hard=["public-contract"])
        # The requirements the first drift asked for cannot answer the second one.
        self.assertEqual(second["next_action"], "propose_requirements", second)
        self.refuse("wrong_phase", "approve", **KEY, phase="requirements")
        self.assertEqual(self.plan()["drifts"]["T-001"]["requirements_at"]["requirements"], [NEW_REQ])
        r = self.step(second, "propose_requirements", **THIRD_SPEC, reason="Cover the public contract")
        self.assertEqual(self.follow(r)["next_action"], "complete")
        self.assertEqual(self.plan()["spec"]["requirements"], [THIRD_REQ])

    def legacy_walk(self, revised):
        self.gated_ready(task("T-001"))
        state = legacy_drift(self.plan(), "T-001", ["migration"], revised)
        state["signals"]["hard"] = ["migration", "requested-spec"]
        if not revised:
            # The earlier CLI promoted the plan on a hard drift: requirements again, without a design.
            state["phase"] = "requirements"
            state["spec"].pop("design")
        self.lab.plan_path.write_text(json.dumps(state))
        status = self.send("progress", **KEY)
        self.assertEqual(status["next_action"], "propose_requirements", status)
        self.refuse("wrong_phase", "approve", **KEY, phase="requirements")
        self.assertEqual(self.follow(status)["next_action"], "complete")
        self.assertNotEqual(self.plan()["spec"]["requirements"], SPEC["requirements"])

    def test_a_legacy_unrevised_hard_drift_must_change_its_requirements(self):
        self.legacy_walk(revised=False)

    def test_a_legacy_revised_hard_drift_must_change_its_requirements(self):
        self.legacy_walk(revised=True)

    def test_a_legacy_drift_on_a_gated_plan_still_needs_its_own_approval(self):
        self.gated_ready(task("T-001"), task("T-002"))
        state = legacy_drift(legacy_drift(self.plan(), "T-001", [], False), "T-002", [], False)
        self.lab.plan_path.write_text(json.dumps(state))
        r = self.send("revise", **KEY, task_id="T-001", spec={"design": "Update the design for T-001"},
                      reason="Design changed")
        # A revision naming T-001 must not release T-002 without the approval a gated plan needs.
        self.assertEqual({tid: entry["status"] for tid, entry in self.plan()["tasks"].items()},
                         {"T-001": "blocked", "T-002": "blocked"})
        self.assertEqual(sorted(self.plan()["drifts"]), ["T-001", "T-002"])
        self.assertEqual(self.follow(r)["next_action"], "complete")

    def test_replacing_a_tasks_requirements_on_a_gated_plan_goes_through_drift(self):
        self.gated_ready(task("T-001"))
        error = self.refuse("invalid_request", "revise", **KEY, replace_tasks=[task("T-001", requirements=[NEW_REQ])],
                            reason="Change the approved requirement")
        self.assertIn("drift", error["commands"], error)
        self.assertEqual(self.plan()["tasks"]["T-001"]["requirements"], SPEC["requirements"])


class ApprovalWaits(GuidedState):
    """review-r6 drift-approval-with-live-peer: an approval is accepted only while status names it."""

    def test_a_drift_approval_waits_for_every_running_claim(self):
        self.gated_ready(task("T-001"), task("T-002"), task("T-003", depends=["T-001", "T-002"]))
        first = self.send("next", **LEAD, task_id="T-001", worker="inline-T-001", parallel=True)
        self.send("next", **LEAD, task_id="T-002", worker="inline-T-002", parallel=True)
        drifted = self.send("drift", **KEY, task_id="T-001", worker=first["worker"], reason="Redo the check",
                            task={"checklist": ["Redo verification"]})
        self.assertEqual(drifted["next_action"], "resume_inline", drifted)
        error = self.refuse("wrong_phase", "approve", **KEY, phase="drift", task_id="T-001")
        self.assertEqual(error["next_action"], "resume_inline", error)
        finished = self.step(drifted, "resume_inline")
        self.assertEqual(finished["next_action"], "approve_drift", finished)
        self.assertEqual(self.follow(finished)["next_action"], "complete")


class TddAfterDrift(GuidedState):
    """dogfood-r6 Haiku and Luna: a drift-reopened requirement the code already meets has one legitimate path."""

    def redo(self):
        # T-002 keeps the plan open after T-001 finishes, as a running peer did in the Haiku run.
        created = self.send("init", **KEY, title="TDD", spec=SPEC,
                            tasks=[task("T-001", "TDD"), task("T-002", depends=["T-001"])])
        claim = self.step(self.step(created, "dispatch"), "dispatch")
        done = self.step(claim, "resume_inline")
        self.assertEqual(done["next_action"], "dispatch")
        drifted = self.send("drift", **KEY, **ONE, reason="Whitespace includes tabs.", task=NEW_TASK)
        return self.step(drifted, "dispatch")

    def test_already_met_completes_a_drift_reopened_tdd_task_without_a_forced_red(self):
        claim = self.redo()
        reopened = claim["brief"]["reopened"]
        self.assertEqual(reopened["revision"], 2, claim)
        self.assertIn("already_met", reopened["hint"], claim)
        template = claim["brief"]["commands"]["complete"]
        evidence = {**Filler()("complete", template)["evidence"]}
        evidence.pop("red")
        red_zero = {**evidence, "red": {"exit_code": 0, "result": "The new test passed on the unchanged code"}}
        error = self.refuse("invalid_evidence", "complete", **{**Filler()("complete", template), "evidence": red_zero})
        self.assertIn("nonzero", error["message"], error)
        self.assertIn("already_met", error["hint"], error)
        evidence["already_met"] = {"exit_code": 0, "result": "The new test passed on the unchanged code",
                                   "reason": "The existing implementation already collapses tabs"}
        done = self.send("complete", **{**Filler()("complete", template), "evidence": evidence})
        self.assertEqual(self.plan()["tasks"]["T-001"]["evidence"]["already_met"]["exit_code"], 0)
        assert_schema_valid(self)
        self.assertEqual(self.follow(done)["next_action"], "complete")

    def test_already_met_needs_a_task_a_drift_reopened(self):
        created = self.send("init", **KEY, title="TDD", spec=SPEC, tasks=[task("T-001", "TDD")])
        claim = self.step(self.step(created, "dispatch"), "dispatch")
        self.assertNotIn("reopened", claim["brief"])
        evidence = {"test": "test_x", "command": "true", "green": {"exit_code": 0, "result": "OK"},
                    "already_met": {"exit_code": 0, "result": "Passed", "reason": "Already there"}}
        error = self.refuse("invalid_evidence", "complete", **{**claim["brief"]["commands"]["complete"],
                                                                "evidence": evidence})
        self.assertIn("drift", error["message"], error)
        red_zero = {**evidence, "red": {"exit_code": 0, "result": "Passed"}}
        red_zero.pop("already_met")
        error = self.refuse("invalid_evidence", "complete", **{**claim["brief"]["commands"]["complete"],
                                                                "evidence": red_zero})
        self.assertIn("nonzero", error["message"], error)
        self.assertIn("failing assertion", error["message"], error)


class EddAfterDrift(LabCase):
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


class AlreadyMet(LabCase):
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


class SameRequirements(LabCase):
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


class Dependents(LabCase):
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


class StoredDriftUpgrade(LabCase):
    """P2-9: a done task drifted by the round-6 CLI reads as reopened, so its pre-drift evidence is stale."""

    def test_a_drift_stored_without_a_revision_marker_migrates_on_read(self):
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


class StoredApprovalUpgrade(LabCase):
    """review-r9 P1 on plans stored before approved_requirements: the snapshot is recovered on read."""

    def forget_snapshot(self):
        state = self.plan()
        state.pop("approved_requirements")
        self.lab.plan_path.write_text(json.dumps(state))

    def test_a_ready_plan_stored_without_a_snapshot_still_lists_done_work(self):
        self.ready(task("T-001"), task("T-002"))
        self.assertTrue(self.complete(self.claim("T-001"), VERIFIED)["ok"])
        self.forget_snapshot()
        self.lab.send("revise", **KEY, spec=NEW_SPEC, reason="Changed requirements")
        self.assertEqual(self.plan()["dependent_checks"], {"T-001": ["revise"]})
        assert_schema_valid(self)

    def test_a_plan_stored_in_the_requirements_phase_keeps_the_snapshot_its_hard_drift_found(self):
        self.ready(task("T-001"), task("T-002"))
        self.assertTrue(self.complete(self.claim("T-002"), VERIFIED)["ok"])
        self.drift("T-001", hard=["migration"])
        self.forget_snapshot()
        self.through_gates(self.lab.send("revise", **KEY, spec=NEW_SPEC, reason="Owed requirements"))
        self.assertEqual(self.plan()["dependent_checks"], {"T-002": ["revise"]})
        assert_schema_valid(self)


if __name__ == "__main__":
    unittest.main()
