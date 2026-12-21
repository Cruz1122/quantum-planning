"""Start states for the guidance oracle: every step a response emits must run, and every error must say what to do.

Each test builds one start state, then follows only what the CLI emits (next_request, error.commands, brief.commands)
with nulls filled from testkit.FILL, and runs testkit.oracle on every response along the way. The oracle executes each
emitted step from a saved copy of the lab and fails on invalid_request, wrong_phase, or an error without recovery.
The states come from the fifth adversarial review (review-r5/repro.sh cases) and the fifth dogfood round
(dogfood-r5 Luna and Sonnet logs), plus the drift cases the redesign covers: a task that is pending, claimed inline,
claimed by a delegated worker, or already done.
"""
import json
import re
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from testkit import BASELINE, SCRIPTS, VERIFIED, Filler, Lab, has_recovery, oracle
from testkit import concurrent_load_tests as load_tests  # noqa: F401

SKILL = SCRIPTS.parent
KEY = {"key": "sample"}
LEAD = {**KEY, "coordinator": "lead"}
REQ = "When the user saves changes, the system shall persist them."
NEW_REQ = "When a record is revised, the system shall preserve the revised record."
SPEC = {"outcome": "Save changes", "requirements": [REQ], "acceptance": ["Given a change, When saved, Then it persists"]}
NEW_SPEC = {"requirements": [NEW_REQ], "acceptance": ["Given a revised record, When saved, Then it is preserved"]}
NEW_TASK = {"requirements": [NEW_REQ], "checklist": ["Write a failing test for the revised record", "Make it pass"]}


def available(provider, model, can=True):
    return {"providerInstanceId": provider, "canRunChildTask": can, "models": [{"id": model, "options": [
        {"id": "effort", "values": ["low", "medium", "high", "xhigh"]}]}]}


CAP = {"providers": [available("p", "m1"), available("q", "m2"), available("r", "m3")]}


def task(tid, discipline="verify-only", **extra):
    return {"id": tid, "title": tid, "discipline": discipline, "requirements": [REQ],
            "checklist": [{"id": "C-1", "text": "Verify"}], "files": [tid + ".txt"], **extra}


class GuidedState(unittest.TestCase):
    """A lab plus a follower that sends only what the CLI emits and checks every response with the oracle."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.lab = Lab(Path(directory.name))
        self.fill = Filler()
        self.problems = []
        # Briefs of launched delegated claims, by task: follow models each worker's completion event from them.
        self.workers = {}

    def tearDown(self):
        self.assertEqual(self.problems, [], "the oracle found emitted steps the CLI refuses without guidance")

    def check(self, response, label="response"):
        self.problems += oracle(self.lab, response, self.fill, label=label)
        return response

    def send(self, command, **data):
        response = self.check(self.lab.send(command, **data), command)
        if command == "next" and response.get("dispatch") and "brief" in response:
            self.workers[response["task"]["id"]] = (response["worker"], response["brief"]["commands"])
        return response

    def worker_event(self):
        """The completion event of a launched worker that still holds its claim, or None when none does. The worker
        sends its brief's steps with every null filled, as a delegated run would."""
        tasks = self.plan()["tasks"]
        for task_id, (worker, brief) in list(self.workers.items()):
            del self.workers[task_id]
            if tasks[task_id]["status"] == "in_progress" and tasks[task_id]["worker"] == worker:
                if "prepare_edd" in brief:
                    brief = self.send("prepare-edd", **self.fill("prepare-edd", brief["prepare_edd"]))["commands"]
                return self.send("complete", **self.fill("complete", brief["complete"]))
        return None

    def refuse(self, code, command, **data):
        error = self.lab.refuse(code, command, **data)
        self.assertTrue(has_recovery(error), error)
        self.check({"ok": False, "error": error}, f"{command} refusal")
        return error

    def step(self, response, action=None, **overrides):
        """Send the response's next_request with its nulls filled, and check the result."""
        if action is not None:
            self.assertEqual(response["next_action"], action, response)
        guidance = response["next_request"]
        self.assertIsNotNone(guidance, response)
        filler = Filler(**overrides) if overrides else self.fill
        request = filler(guidance["command"], guidance["request"])
        return self.send(guidance["command"], **request)

    def follow(self, response, *, until="complete", limit=40, **overrides):
        """Follow next_request until next_action is until; a step with no request ends the walk."""
        for _ in range(limit):
            if response["next_action"] == until:
                return response
            if response.get("next_request") is None:
                # await_event ends a coordinator's turn until a worker's event; any other wait ends the walk.
                event = self.worker_event() if response["next_action"] == "await_event" else None
                if event is None:
                    return response
                response = event
                continue
            response = self.step(response, **overrides)
        self.fail(("transition limit", self.lab.trace[-12:]))

    def plan(self):
        return json.loads(self.lab.plan_path.read_text())

    def track(self, claim, run_id, **extra):
        return self.send("orchestrate", **LEAD, action="track", task_id=claim["task"]["id"], worker=claim["worker"],
                         launch_id=claim["launch_id"], run_id=run_id, **extra)

    def gated_ready(self, *tasks):
        created = self.send("init", **KEY, title="Gated", signals={"hard": ["requested-spec"]}, spec=SPEC)
        r = self.step(created, "approve_requirements")
        r = self.step(r, "propose_design")
        r = self.step(r, "approve_design")
        r = self.step(r, "add_tasks", tasks=list(tasks))
        return self.step(r, "dispatch")


class ReviewFiveStates(GuidedState):
    """review-r5/repro.sh cases, one start state each."""

    def test_exhausted_stale_brief_recovery_runs(self):
        created = self.send("init", **KEY, title="Exhausted", spec=SPEC, tasks=[task("T-001", "EDD")])
        self.step(created, "dispatch")
        single = {"providers": CAP["providers"][:1]}
        claim = self.send("next", **LEAD, task_id="T-001", delegated=True, capabilities=single)
        failed = self.send("delegate", **KEY, action="launch-failed", task_id="T-001", launch_id=claim["launch_id"],
                           candidate=claim["route"], failure="quota")
        self.assertEqual(failed["next_action"], "reconcile_launch")
        error = self.refuse("stale_brief", "prepare-edd",
                            **{**claim["brief"]["commands"]["prepare_edd"], "baseline": BASELINE})
        # No route remains, so the recovery releases the claim; a worker template without its launch cannot run.
        self.assertEqual(next(iter(error["commands"])), "orchestrate", error)
        self.assertEqual(error["commands"]["orchestrate"]["action"], "requeue", error)

    def test_gated_drift_cannot_approve_the_old_requirements(self):
        claimed = self.step(self.gated_ready(task("T-001")), "dispatch")
        drifted = self.send("drift", **KEY, task_id="T-001", worker=claimed["worker"], hard=["migration"],
                            reason="The record must survive a migration.")
        self.assertEqual(drifted["next_action"], "propose_requirements", drifted)
        self.refuse("wrong_phase", "approve", **KEY, phase="requirements")
        # A design revision does not revise the requirements the drift reopened.
        self.lab.refuse("wrong_phase", "revise", **KEY, spec={"design": "Migrate in place."}, reason="Design only")
        r = self.step(drifted, "propose_requirements", **NEW_SPEC, reason="Migration changes the record contract")
        r = self.follow(r, until="dispatch")
        self.assertEqual(self.plan()["spec"]["requirements"], [NEW_REQ])
        self.assertEqual(self.follow(r)["next_action"], "complete")

    def test_late_track_of_the_final_worker_is_recorded(self):
        created = self.send("init", **KEY, title="Late track", spec=SPEC, tasks=[task("T-001")])
        self.step(created, "dispatch")
        claim = self.send("next", **LEAD, task_id="T-001", delegated=True, parallel=True, capabilities=CAP)
        self.assertEqual(claim["next_request"]["request"]["action"], "track")
        done = self.send("complete", **Filler()("complete", claim["brief"]["commands"]["complete"]))
        self.assertEqual(done["next_action"], "complete")
        tracked = self.send("orchestrate", **{**claim["next_request"]["request"], "run_id": "native-1"})
        self.assertEqual(tracked["next_action"], "complete")

    def test_odd_third_keep_states_what_remains(self):
        r = self.send("init", **KEY, title="Explore", spec={"outcome": "Find the cause"})
        for decision in ("kill", "kill", "keep"):
            r = self.step(r, "explore")
            r = self.step(r, "explore")
            self.send("wave-probe", **KEY, probe_id=1, evidence="Suggestive, still no actionable tasks")
            r = self.send("wave-close", **KEY, decision=decision, evidence="Suggestive, still no actionable tasks")
        self.assertEqual((r["next_action"], r["waves_remaining"]), ("converge", 0), r)
        self.assertEqual(r["commands"]["escalate"]["command"], "revise", r)
        # Every view of this state, and every refusal in it, offers the same two ways out.
        views = [self.send("progress", **KEY), self.send("resume")["plans"][0],
                 self.refuse("escalate", "wave-open", **KEY, hypothesis="One more check", criterion="Observe a result"),
                 self.refuse("invalid_request", "converge", **KEY, evidence="No actionable work", tasks=[])]
        for view in views:
            self.assertEqual((view["next_action"], view["waves_remaining"]), ("converge", 0), view)
            self.assertEqual(view["commands"]["escalate"], r["commands"]["escalate"], view)

    def test_retired_head_launch_is_refused_before_any_write(self):
        created = self.send("init", **KEY, title="Retired", spec=SPEC, tasks=[task("T-001")])
        self.step(created, "dispatch")
        provider = CAP["providers"][0]
        request = {**LEAD, "delegated": True, "task_id": "T-001", "parallel": True}
        old = self.send("next", **request, capabilities={"providers": [provider]})
        replay = self.send("next", **request, capabilities={"providers": [{**provider, "canRunChildTask": False}]})
        self.assertEqual((replay["next_action"], replay["dispatch"]), ("reconcile_launch", False), replay)
        guidance = replay["next_request"]
        before = self.lab.tree()
        self.refuse("stale_launch", guidance["command"],
                    **{**guidance["request"], "launch_id": old["launch_id"], "stopped": True, "reason": "Stopped"})
        self.assertEqual(self.lab.tree(), before)

    def test_resume_while_awaiting_names_the_deadline_and_then_the_overdue_recovery(self):
        created = self.send("init", **KEY, title="Await", spec=SPEC, tasks=[task("T-001")])
        self.step(created, "dispatch")
        claim = self.send("next", **LEAD, task_id="T-001", delegated=True, parallel=True, capabilities=CAP)
        # A deadline an hour away cannot pass under any load before the first resume; the overdue case then moves it
        # into the past on disk, so neither half depends on how fast the machine runs.
        tracked = self.send("orchestrate", **{**claim["next_request"]["request"], "run_id": "native-1",
                                              "timeout_seconds": 3600})
        self.assertEqual(tracked["next_action"], "await_event")
        resumed = self.send("resume")["selected"]
        self.assertEqual(resumed["next_action"], "await_event")
        self.assertEqual(resumed["await"]["deadline_at"], tracked["await"]["deadline_at"])
        document = self.plan()
        document["tasks"]["T-001"]["launches"][-1]["deadline_at"] = "2000-01-01T00:00:00+00:00"
        self.lab.plan_path.write_text(json.dumps(document))
        overdue = self.send("resume")["plans"][0]
        self.assertEqual(overdue["next_action"], "recover_overdue")
        self.assertEqual(overdue["next_request"]["request"]["action"], "cancel-requested")

    def test_invariant_note_doc_names_prepare_edd_first(self):
        execute = (SKILL / "references/execute.md").read_text()
        self.assertNotRegex(execute, r"A `note` of kind `invariant` returns `commands.complete` with")
        self.assertRegex(execute, r"A `note` of kind `invariant` returns `commands`")


class DriftStates(GuidedState):
    """A drift carries its change, so it works the same on a pending, claimed or finished task."""

    def test_requirements_drift_on_a_pending_task_re_gates_requirements_then_design(self):
        ready = self.gated_ready(task("T-001"), task("T-002", depends=["T-001"]))
        drifted = self.send("drift", **KEY, task_id="T-002", reason="Records must keep revisions.",
                            spec=NEW_SPEC, task=NEW_TASK)
        self.assertEqual(drifted["next_action"], "approve_requirements", drifted)
        self.assertEqual(self.plan()["spec"]["requirements"], [NEW_REQ])
        self.assertIn("user_gate", drifted)
        r = self.step(drifted, "approve_requirements")
        self.refuse("wrong_phase", "approve", **KEY, phase="design")
        r = self.step(r, "propose_design")
        r = self.step(r, "approve_design")
        self.assertEqual(self.plan()["tasks"]["T-002"]["requirements"], [NEW_REQ])
        self.assertEqual(self.follow(r)["next_action"], "complete")
        self.assertEqual(self.plan()["tasks"]["T-002"]["status"], "done")
        del ready

    def test_requirements_drift_on_a_done_task_reopens_it_without_its_old_evidence(self):
        claimed = self.step(self.gated_ready(task("T-001")), "dispatch")
        finished = self.step(claimed, "resume_inline")
        self.assertEqual(finished["next_action"], "finalize")
        old = self.plan()["tasks"]["T-001"]
        drifted = self.send("drift", **KEY, task_id="T-001", reason="Revisions must be kept.", spec=NEW_SPEC,
                            task=NEW_TASK)
        reopened = self.plan()["tasks"]["T-001"]
        self.assertEqual(reopened["status"], "blocked")
        self.assertNotIn("evidence", reopened)
        self.assertEqual([item["text"] for item in reopened["checklist"]], NEW_TASK["checklist"])
        self.assertFalse(any(item["checked"] for item in reopened["checklist"]))
        self.assertIn(old["worker"], reopened["retired_workers"])
        self.assertEqual(self.plan()["phase"], "requirements")
        # The finished worker's evidence cannot complete the reopened task.
        stale = self.lab.raw("complete", **KEY, task_id="T-001", worker=old["worker"], coordinator="lead",
                             checked="all", evidence=old["evidence"])
        self.assertFalse(stale["ok"], stale)
        r = self.follow(drifted, until="dispatch")
        self.assertEqual(self.follow(r)["next_action"], "complete")

    def test_drift_of_a_delegated_claim_names_every_field_it_needs(self):
        ready = self.gated_ready(task("T-001"), task("T-002"))
        claim = self.send("next", **LEAD, task_id="T-001", delegated=True, parallel=True, capabilities=CAP)
        self.track(claim, "native-1")
        error = self.refuse("worker_not_stopped", "drift", **KEY, task_id="T-001", hard=["public-contract"],
                            reason="Accented input must be transliterated.")
        retry = error["next_request"]
        self.assertEqual((retry["command"], retry["request"]["coordinator"], retry["request"]["stopped"]),
                         ("drift", "lead", None), error)
        drifted = self.step({"next_action": "drift", "next_request": retry})
        # A hard drift of an approved spec reopens the requirements, which must change before their approval.
        self.assertEqual(drifted["next_action"], "propose_requirements", drifted)
        r = self.step(drifted, "propose_requirements", **NEW_SPEC, reason="Transliterate accents")
        self.assertEqual(self.follow(r)["next_action"], "complete")
        del ready

    def test_task_requirements_drift_on_a_gated_plan_re_gates_the_spec_requirements(self):
        self.gated_ready(task("T-001"))
        drifted = self.send("drift", **KEY, task_id="T-001", reason="Revisions must be kept.", task=NEW_TASK)
        # The approved spec no longer covers the task, so its requirements change and are approved again.
        self.assertEqual((drifted["next_action"], self.plan()["phase"]), ("propose_requirements", "requirements"))
        self.refuse("wrong_phase", "approve", **KEY, phase="requirements")
        r = self.step(drifted, "propose_requirements", **NEW_SPEC, reason="Cover revisions")
        self.assertEqual(self.follow(r)["next_action"], "complete")
        self.assertEqual(self.plan()["spec"]["requirements"], [NEW_REQ])

    def test_task_only_drift_on_an_ungated_plan_applies_at_once(self):
        created = self.send("init", **KEY, title="Ungated", spec=SPEC, tasks=[task("T-001")])
        claimed = self.step(self.step(created, "dispatch"), "dispatch")
        drifted = self.send("drift", **KEY, task_id="T-001", worker=claimed["worker"], reason="Keep revisions.",
                            task=NEW_TASK)
        self.assertEqual(self.plan()["tasks"]["T-001"]["status"], "pending")
        self.assertEqual(self.plan()["tasks"]["T-001"]["requirements"], [NEW_REQ])
        self.assertEqual(self.follow(drifted)["next_action"], "complete")

    def test_a_tracked_worker_on_another_task_may_finish_while_the_drift_is_gated(self):
        ready = self.gated_ready(task("T-001"), task("T-002", "EDD"))
        inline = self.send("next", **LEAD, task_id="T-001", worker="lead-T-001", parallel=True)
        worker = self.send("next", **LEAD, task_id="T-002", delegated=True, parallel=True, capabilities=CAP)
        self.track(worker, "native-2")
        drifted = self.send("drift", **KEY, task_id="T-001", worker=inline["worker"], reason="Keep revisions.",
                            spec=NEW_SPEC, task=NEW_TASK)
        # The tracked worker is not the drift's task: its brief stays valid and the coordinator awaits its event.
        self.assertEqual(drifted["next_action"], "await_event", drifted)
        brief = worker["brief"]["commands"]
        r = self.send("prepare-edd", **{**brief["prepare_edd"], "baseline": BASELINE})
        r = self.send("complete", **Filler()("complete", r["commands"]["complete"]))
        self.assertEqual(r["next_action"], "approve_requirements", r)
        self.assertEqual(self.follow(r)["next_action"], "complete")
        del ready


class DogfoodFiveReplays(GuidedState):
    """The two failing SDD drift runs of dogfood-r5, replayed: the agent follows only what the CLI emits."""

    def test_luna_drift_replay(self):
        created = self.send("init", **KEY, title="Add public payment amount conversion API",
                            signals={"hard": ["public-contract", "security-or-payments"], "soft": []}, spec={
                                "outcome": "Expose a deterministic to_cents API for payment amounts.",
                                "requirements": ["The to_cents function shall convert valid decimal amounts into "
                                                 "integer cents."],
                                "acceptance": ["Given a valid amount, When to_cents converts it, Then it returns the "
                                               "exact integer cents."]})
        r = self.step(created, "approve_requirements")
        r = self.step(r, "propose_design")
        r = self.step(r, "approve_design")
        r = self.step(r, "add_tasks", tasks=[task("T-001", "TDD", files=["money.py", "test_money.py"])])
        claimed = self.send("next", **KEY, coordinator="inline-test-agent", task_id="T-001",
                            worker="inline-test-agent")
        # Luna's first guess: a drift field on revise. The refusal must name the drift command.
        error = self.lab.refuse("invalid_request", "revise", **KEY, task_id="T-001", reason="Negative amounts",
                                drift={"task_id": "T-001", "text": "Negative amounts must be rejected."})
        template = error["commands"]["drift"]
        self.assertEqual((template["task_id"], template["worker"]), ("T-001", claimed["worker"]), error)
        rejection = "When an amount is negative, the to_cents function shall reject the amount."
        drifted = self.send("drift", **Filler(
            reason="Negative payment amounts must be rejected.",
            requirements=[rejection], acceptance=["Given a negative amount, When to_cents runs, Then it rejects it"],
            checklist=["Write a failing test for a negative amount", "Reject negative amounts"])("drift", template))
        r = self.follow(drifted, until="dispatch")
        if r["next_request"]["command"] == "orchestrate":
            # The inline claim registered an implicit coordinator, so dispatch registers one before claiming.
            r = self.step(r, "dispatch")
        claim = self.step(r, "dispatch")
        self.assertEqual(claim["task"]["requirements"], [rejection])
        tdd = claim["brief"]["commands"]["complete"]
        # A drift reopened the task, so its evidence names the revision the template carries (round seven).
        red = {"test": "test_negative", "command": "python3 -m unittest test_money",
               "red": {"exit_code": 1, "result": "Original stub raised NotImplementedError"},
               "green": {"exit_code": 0, "result": "OK"}, "revision": tdd["evidence"]["revision"]}
        self.refuse("invalid_evidence", "complete", **{**tdd, "evidence": red})
        red["red"]["result"] = "AssertionError: stub returned 0, expected a ValueError"
        done = self.send("complete", **{**tdd, "evidence": red})
        self.assertEqual(done["next_action"], "finalize")
        self.assertEqual(done["next_request"]["request"]["evidence"],
                         {"commands": [{"command": None, "exit_code": None, "result": None}],
                          "revision": 2})
        self.assertEqual(self.follow(done)["next_action"], "complete")

    def test_sonnet_drift_replay(self):
        ready = self.gated_ready(task("T-001", "TDD"), task("T-002", "EDD"))
        claims = {}
        for tid in ("T-001", "T-002"):
            claims[tid] = self.send("next", **LEAD, task_id=tid, delegated=True, parallel=True, capabilities=CAP)
            self.track(claims[tid], f"run-{tid}")
        # Sonnet's first guess sends only the task and reason; the refusal carries the whole request.
        error = self.refuse("worker_not_stopped", "drift", **KEY, task_id="T-001",
                            reason="Accented input must be transliterated.")
        drifted = self.send("drift", **{**Filler(stopped=True)("drift", error["next_request"]["request"]),
                                        "spec": NEW_SPEC, "task": NEW_TASK, "hard": ["public-contract"]})
        self.assertEqual(drifted["next_action"], "await_event")
        brief = claims["T-002"]["brief"]["commands"]
        r = self.send("prepare-edd", **{**brief["prepare_edd"], "baseline": BASELINE})
        r = self.send("complete", **Filler()("complete", r["commands"]["complete"]))
        self.assertEqual(r["next_action"], "approve_requirements")
        self.refuse("wrong_phase", "approve", **KEY, phase="design")
        self.refuse("wrong_phase", "approve", **KEY, phase="drift", task_id="T-001")
        r = self.follow(r, until="dispatch")
        self.assertEqual(self.plan()["tasks"]["T-001"]["requirements"], [NEW_REQ])
        self.assertEqual(self.follow(r)["next_action"], "complete")
        del ready


class ErrorRecovery(GuidedState):
    """Errors carry the request that recovers, or an explicit stop with its reason."""

    def test_retired_worker_names_the_next_claim_with_a_usable_worker(self):
        created = self.send("init", **KEY, title="Retired", spec=SPEC, tasks=[task("T-001")])
        self.send("orchestrate", **LEAD, action="start")
        self.send("next", **LEAD, task_id="T-001", worker="agent")
        self.send("task-status", **LEAD, task_id="T-001", worker="agent", status="blocked", reason="Fixture absent")
        self.send("revise", **KEY, task_id="T-001", reason="Fixture added")
        for command, extra in (("next", {}), ("complete", {"checked": "all", "evidence": VERIFIED})):
            error = self.refuse("retired_worker", command, **LEAD, task_id="T-001", worker="agent", **extra)
            retry = error["next_request"]
            self.assertEqual(retry["command"], command, error)
            self.assertRegex(retry["request"]["worker"], r"\S", error)
            self.assertNotEqual(retry["request"]["worker"], "agent", error)
        status = self.send("orchestrate", **KEY)
        self.assertRegex(status["next_request"]["request"]["worker"], r"\S")
        del created

    def test_every_wait_or_closed_plan_error_says_stop(self):
        created = self.send("init", **KEY, title="Closed", spec=SPEC, tasks=[task("T-001")])
        claimed = self.step(self.step(created, "dispatch"), "dispatch")
        self.step(claimed, "resume_inline")
        error = self.refuse("wrong_phase", "revise", **KEY, spec={"design": "Late"}, reason="Late change")
        self.assertIn("reason", error["stop"], error)

    def test_tdd_red_from_a_setup_error_is_rejected_with_the_stub_hint(self):
        created = self.send("init", **KEY, title="Red", spec=SPEC, tasks=[task("T-001", "TDD")])
        claimed = self.step(self.step(created, "dispatch"), "dispatch")
        template = claimed["brief"]["commands"]["complete"]
        for failure in ("ImportError: cannot import name 'div'", "ModuleNotFoundError: No module named 'calc'",
                        "NotImplementedError", "SyntaxError: invalid syntax", "NameError: name 'div' is not defined",
                        "AttributeError: module 'calc' has no attribute 'div'"):
            evidence = {"test": "test_div", "command": "python3 -m unittest", "red": {"exit_code": 1, "result": failure},
                        "green": {"exit_code": 0, "result": "OK"}}
            error = self.refuse("invalid_evidence", "complete", **{**template, "evidence": evidence})
            self.assertIn("stub", error["hint"])

    def test_an_exit_code_that_contradicts_its_outcome_names_the_expected_one(self):
        created = self.send("init", **KEY, title="Exit", spec=SPEC, tasks=[task("T-001", "TDD")])
        claimed = self.step(self.step(created, "dispatch"), "dispatch")
        template = claimed["brief"]["commands"]["complete"]
        for red, green, field in ((1, 2, "evidence.green.exit_code"), (-1, 1, "evidence.green.exit_code"),
                                  (0, 0, "evidence.red.exit_code")):
            evidence = {"test": "t", "command": "c", "red": {"exit_code": red, "result": "AssertionError: 1 != 2"},
                        "green": {"exit_code": green, "result": "OK"}}
            error = self.refuse("invalid_evidence", "complete", **{**template, "evidence": evidence})
            self.assertEqual(error["field"], field, error)
            self.assertIn("0 for a passing check", error["hint"], error)
            self.assertIn("nonzero for a failing red", error["hint"], error)

    def test_a_worker_error_names_the_claims_own_steps(self):
        created = self.send("init", **KEY, title="Worker", spec=SPEC, tasks=[task("T-001", "TDD"), task("T-002")])
        self.send("orchestrate", **LEAD, action="start")
        claim = self.send("next", **LEAD, task_id="T-001", delegated=True, parallel=True, capabilities=CAP)
        self.track(claim, "native-1")
        template = Filler()("complete", claim["brief"]["commands"]["complete"])
        template["evidence"]["red"]["result"] = "NotImplementedError"
        error = self.refuse("invalid_evidence", "complete", **template)
        # The worker's recovery is its own claim's next step, never the coordinator's dispatch of another task.
        self.assertNotIn("next_request", error)
        self.assertEqual((error["commands"]["complete"]["task_id"], error["commands"]["complete"]["launch_id"]),
                         ("T-001", claim["launch_id"]), error)
        del created

    def test_a_revise_names_drift_only_for_the_task_it_names(self):
        created = self.send("init", **KEY, title="Busy", spec=SPEC, tasks=[task("T-001"), task("T-002")])
        claimed = self.step(self.step(created, "dispatch"), "dispatch")
        error = self.refuse("busy", "revise", **KEY, spec={"design": "Other"}, reason="Change")
        self.assertNotIn("drift", error.get("commands") or {}, error)
        error = self.refuse("invalid_request", "revise", **KEY, task_id="T-001", reason="Late", drift={"text": "x"})
        self.assertEqual(error["commands"]["drift"]["worker"], claimed["worker"], error)

    def test_a_legacy_drift_record_reads_in_the_current_shape(self):
        self.gated_ready(task("T-001"))
        document = self.plan()
        document["tasks"]["T-001"].update(status="blocked", reason="Old drift")
        document["drifts"] = {"T-001": {"reason": "Old drift", "hard": [], "revised": False}}
        self.lab.plan_path.write_text(json.dumps(document))
        status = self.send("progress", **KEY)
        self.assertEqual(status["next_request"]["command"], "drift", status)
        self.assertEqual(self.follow(status)["next_action"], "complete")

    def test_init_on_an_expired_key_names_gc(self):
        created = self.send("init", **KEY, title="Old", spec={"outcome": "Old"})
        document = self.plan()
        document["updated_at"] = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        self.lab.plan_path.write_text(json.dumps(document))
        error = self.refuse("exists", "init", **KEY, title="New", spec={"outcome": "New"})
        self.assertEqual(error["next_request"]["command"], "gc", error)
        self.send("gc")
        self.send("init", **KEY, title="New", spec={"outcome": "New"})
        del created

    def test_approval_steps_say_that_a_user_must_approve(self):
        created = self.send("init", **KEY, title="Gate", signals={"hard": ["requested-spec"]}, spec=SPEC)
        self.assertIn("user", created["user_gate"]["rule"])
        entry = self.send("resume")["plans"][0]
        self.assertEqual(entry["user_gate"], created["user_gate"])


class LaunchIdFuzz(unittest.TestCase):
    """Every request that carries a launch ID anywhere has it judged before any write, gc or deferral."""

    @classmethod
    def build(cls, root):
        lab = Lab(root)
        lab.send("init", **KEY, title="Fuzz", spec=SPEC,
                 tasks=[task("T-001", "EDD"), task("T-002"), task("T-003"), task("T-004")])
        plan_path = lab.plan_path
        lab.send("orchestrate", **LEAD, action="start")
        claim = {**LEAD, "task_id": "T-001", "delegated": True, "parallel": True, "capabilities": CAP}
        first = lab.send("next", **claim)
        lab.send("orchestrate", **LEAD, action="requeue", task_id="T-001", worker=first["worker"], stopped=True,
                 reason="Native run stopped")
        second = lab.send("next", **claim)
        current = lab.send("delegate", **KEY, action="launch-failed", task_id="T-001", launch_id=second["launch_id"],
                           candidate=second["route"], failure="quota")
        lab.send("orchestrate", **LEAD, action="track", task_id="T-001", worker=current["worker"],
                 launch_id=current["launch_id"], run_id="run-2")
        peer = lab.send("next", **{**claim, "task_id": "T-002"})
        done = lab.send("next", **LEAD, task_id="T-003", worker="lead-T-003", parallel=True)
        lab.send("complete", **{**done["brief"]["commands"]["complete"], "evidence": VERIFIED})
        # A plan of another project that expired: a refused request must not collect it.
        other = Lab(root / "other")
        other.env["HOME"] = str(lab.home)
        other.home = lab.home
        expired = Path(other.send("init", key="expired", title="Old", spec={"outcome": "Old"})["path"]) / "plan.json"
        document = json.loads(expired.read_text())
        document["updated_at"] = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        expired.write_text(json.dumps(document))
        ids = {"superseded": second["launch_id"], "previous attempt": first["launch_id"],
               "another task": peer["launch_id"], "unknown": "never-issued"}
        return lab, plan_path, current, ids

    def requests(self, current):
        worker = current["worker"]
        owner = {**LEAD, "task_id": "T-001", "worker": worker}
        route = current["route"]
        actual = {field: route[field] for field in ("provider", "model", "effort")}
        bodies = [
            ("progress", KEY), ("spec", {**KEY, "section": "requirements"}), ("render", KEY),
            ("next", {**owner}), ("check", {**owner, "item_id": "C-1"}),
            ("complete", {**owner, "checked": "all", "evidence": {**BASELINE, "pass_rate": 0.9},
                          "integration": "T-001.txt"}),
            ("prepare-edd", {**owner, "baseline": BASELINE}), ("finalize", {**KEY, "evidence": VERIFIED}),
            ("task-status", {**owner, "status": "blocked", "stopped": True, "reason": "Stop"}),
            ("task-status", {**owner, "status": "pending", "stopped": True, "reason": "Stop"}),
            ("note", {**owner, "kind": "fact", "paths": ["T-001.txt"], "text": "Seen"}),
            ("drift", {**owner, "stopped": True, "reason": "Scope changed"}),
            ("drift", {**KEY, "task_id": "T-003", "reason": "Done task changed", "task": {"checklist": ["Redo"]}}),
            ("drift", {**KEY, "task_id": "T-004", "reason": "Pending task changed", "task": {"checklist": ["Do"]}}),
            ("delegate", {**KEY, "action": "record", "scope": "final-validation", "role": "validate",
                          "reason": "Ran inline"}),
            ("delegate", {**KEY, "action": "launch-failed", "scope": "final-validation", "role": "validate",
                          "candidate": route, "failure": "quota"}),
            ("wave-probe", {**KEY, "probe": "Inspect"}), ("wave-close", {**KEY, "decision": "keep", "evidence": "E"}),
            ("init", {"key": "other", "title": "T", "spec": {"outcome": "O"}}), ("resume", {}), ("gc", {}),
            ("commands", {}), ("classify", {"signals": {"hard": []}}), ("protocol", {"discipline": "TDD"}),
            ("revise", {**KEY, "spec": {"design": "Other"}, "reason": "Change"}),
            ("approve", {**KEY, "phase": "requirements"}),
            ("wave-open", {**KEY, "hypothesis": "H", "criterion": "C"}),
            ("converge", {**KEY, "evidence": "E", "tasks": [task("T-009")]}),
            *(("orchestrate", {**owner, "action": action, "run_id": "run-2", "stopped": True, "reason": "Stop"})
              for action in ("track", "requeue", "cancel-requested")),
            ("orchestrate", {**LEAD, "action": "status"}), ("orchestrate", {**LEAD, "action": "start"}),
            ("delegate", {**KEY, "task_id": "T-001", "role": "validate", "capabilities": CAP}),
            ("delegate", {**KEY, "action": "authorize_ultra", "slots": 3}),
            ("delegate", {**KEY, "action": "record", "task_id": "T-001", "role": "implement", "actual": actual}),
            ("delegate", {**KEY, "action": "record", "task_id": "T-001", "role": "validate", "actual": actual}),
            ("delegate", {**KEY, "action": "defer", "task_id": "T-001", "role": "implement", "candidate": route,
                          "failure": "quota"}),
            ("delegate", {**KEY, "action": "launch-failed", "task_id": "T-001", "candidate": route,
                          "failure": "quota"}),
            ("delegate", {**KEY, "action": "launch-failed", "task_id": "T-001", "role": "validate",
                          "candidate": route, "failure": "quota"}),
        ]
        return bodies

    def test_the_fuzz_sends_every_command(self):
        import plan
        current = {"worker": "w", "route": {"provider": "p", "model": "m1", "effort": "low"}}
        self.assertEqual({command for command, _ in self.requests(current)}, set(plan.COMMANDS))

    def injections(self, body, launch_id):
        """The request with the ID at the top level, inside each object field, and under a *_launch_id name."""
        yield "launch_id", {**body, "launch_id": launch_id}
        yield "parent_launch_id", {**body, "parent_launch_id": launch_id}
        for field, value in body.items():
            if isinstance(value, dict):
                yield f"{field}.launch_id", {**body, field: {**value, "launch_id": launch_id}}

    GROUPS = 4

    def fuzz(self, group):
        with tempfile.TemporaryDirectory() as directory:
            lab, plan_path, current, ids = self.build(Path(directory))
            before = lab.tree()
            for command, body in self.requests(current)[group::self.GROUPS]:
                for kind, launch_id in ids.items():
                    for where, request in self.injections(body, launch_id):
                        # A misplaced field is refused whatever ID it holds, so one ID covers it; every ID kind
                        # goes through the top-level launch_id, which reaches the ledger.
                        if where != "launch_id" and kind != "unknown":
                            continue
                        with self.subTest(command=command, action=body.get("action"), role=body.get("role"),
                                          status=body.get("status"), id=kind, field=where):
                            response = lab.raw(command, **request)
                            self.assertFalse(response["ok"], response)
                            self.assertTrue(has_recovery(response["error"]), response)
                            self.assertEqual(lab.tree(), before, "a refused request must not write")
                            lab_tree_restore(lab, before)

    for _group in range(GROUPS):
        locals()[f"test_every_id_bearing_field_is_judged_before_any_write_{_group}"] = (
            lambda self, group=_group: self.fuzz(group))
    del _group


def lab_tree_restore(lab, tree):
    """Rewrite any file a failed assertion left changed, so one failure does not cascade into the next subtest."""
    current = lab.tree()
    if current == tree:
        return
    for name, content in tree.items():
        (lab.root / name).parent.mkdir(parents=True, exist_ok=True)
        (lab.root / name).write_bytes(content)
    for name in current.keys() - tree.keys():
        (lab.root / name).unlink()


class DocsAnswerRoundFive(unittest.TestCase):
    def setUp(self):
        self.skill = (SKILL / "SKILL.md").read_text()
        self.execute = (SKILL / "references/execute.md").read_text()

    def test_plan_py_runs_directly_and_docs_use_python3(self):
        cli = SCRIPTS / "plan.py"
        self.assertTrue(cli.read_text().startswith("#!/usr/bin/env python3\n"))
        self.assertTrue(cli.stat().st_mode & 0o111, "plan.py must be executable")
        for name in ("SKILL.md", *(f"references/{doc.name}" for doc in (SKILL / "references").glob("*.md"))):
            text = (SKILL / name).read_text()
            for line in re.findall(r".*plan\.py (?:resume|init|progress|drift|next).*", text):
                self.assertIn("python3 ", line, (name, line))

    def test_skill_md_shows_drift_prepare_edd_finalize_and_the_approval_rule(self):
        self.assertRegex(self.skill, r"plan\.py drift --json '")
        self.assertRegex(self.skill, r"\| `drift` \|")
        self.assertRegex(self.skill, r"`prepare-edd`.*\"baseline\": \{\"dataset\"")
        self.assertIn('"commands": [{"command"', self.skill)
        self.assertIn("authorizes approvals", self.skill)

    def test_skill_md_drift_example_runs_verbatim(self):
        init = re.search(r"plan\.py init --json '(.*?)'", self.skill, re.S).group(1)
        drift = re.search(r"plan\.py drift --json '(.*?)'", self.skill, re.S).group(1)
        with tempfile.TemporaryDirectory() as directory:
            lab = Lab(Path(directory))
            lab.send("init", **json.loads(init))
            result = lab.send("drift", **json.loads(drift))
            self.assertIn(result["next_action"], {"dispatch", "approve_requirements"})

    def test_odd_and_tdd_docs_answer_the_dogfood_questions(self):
        odd = (SKILL / "references/odd.md").read_text()
        tdd = (SKILL / "references/tdd.md").read_text()
        self.assertRegex(odd, r"`probe` is one line")
        self.assertIn("waves_remaining", odd)
        self.assertRegex(self.execute, r"`next_action: complete` closes the plan")
        self.assertNotRegex(tdd, r"returns a placeholder")
        self.assertRegex(tdd, r"NotImplementedError")
        self.assertRegex(tdd, r"return 0")

    def test_fill_table_matches_the_docs(self):
        from testkit import FILL
        rows = re.findall(r"^\| `([a-z_]+)` \|", self.execute.split("## Fill a template", 1)[1], re.M)
        self.assertEqual(set(rows), set(FILL))


if __name__ == "__main__":
    unittest.main()
