"""Round seven: the sixth review's probes (review-r6) and the sixth dogfood round (dogfood-r6), as regression tests.

Each test starts from a probe's or a dogfood log's state. GuidedState runs the guidance oracle on every response, so
every step the CLI emits along the way must run. The replays follow only what the CLI emits; an error fails them.
"""
import json
import random
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from testkit import BASELINE, SCRIPTS, VERIFIED, Filler, Lab, has_recovery, oracle
from testkit import concurrent_load_tests as load_tests  # noqa: F401
import test_guidance_oracle as round_five
from test_guidance_oracle import CAP, KEY, LEAD, NEW_REQ, NEW_SPEC, NEW_TASK, SPEC, GuidedState, task
from test_guidance_walks import guided

SKILL = SCRIPTS.parent
ONE = {"task_id": "T-001"}
# Evidence a worker recorded before a drift changed its task.
STALE = {"commands": [{"command": "verify-original", "result": "Original requirement passed", "exit_code": 0}]}
THIRD_REQ = "When a record is published, the system shall keep its public fields."
THIRD_SPEC = {"requirements": [THIRD_REQ], "acceptance": ["Given a published record, When saved, Then it keeps them"]}


def expired_peer(lab):
    """A plan of another project in the same HOME that expired: a refused or no-op request must not collect it."""
    peer = Lab(lab.root / "peer")
    peer.env.update(HOME=str(lab.home), TMPDIR=str(lab.tmp))
    path = Path(peer.send("init", key="expired", title="Old", spec={"outcome": "Old"})["path"]) / "plan.json"
    document = json.loads(path.read_text())
    document["updated_at"] = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    path.write_text(json.dumps(document))
    return path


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


def kind_of(value):
    return next(name for name, sample in KINDS.items() if type(value) is type(sample)) if value is not None else "null"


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
        lab, _, current, _ = round_five.LaunchIdFuzz.build(self.root / "fuzz")
        rand = random.Random(6)
        typed = {(command, field) for command, fields in plan.COMMANDS.items() for field in fields}
        self.assertEqual({entry for entry in typed if plan.field_kinds(*entry) is None}, set(),
                         "every request field needs a JSON type")
        cases, expect = [], []
        bodies = round_five.LaunchIdFuzz.requests(None, current)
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
        from plan_delegate import runtime_catalog
        from plan_store import PlanError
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
        import plan_delegate
        import plan_domain
        from plan_store import PlanError
        tdd = {"test": "t", "command": "c", "red": {"exit_code": 1, "result": "Assertion failed"},
               "green": {"exit_code": 0, "result": "OK"}, "revision": 2}
        met = {**{k: v for k, v in tdd.items() if k != "red"}, "already_met": {"exit_code": 0, "result": "OK",
                                                                               "reason": "Already met"}}
        edd = {**BASELINE, "pass_rate": 0.9}
        full_task = {**task("T-001"), "context": {"route": [{"path": "a.py", "symbols": ["f"], "why": "Change"}],
                                                  "skip": ["b"]}, "verify": {"command": "true", "timeout_seconds": 60},
                     "depends": []}
        parsers = [
            ("tdd evidence", tdd, lambda v: plan_domain.evidence_for("TDD", v, reopened=True)),
            ("already_met", met, lambda v: plan_domain.evidence_for("TDD", v, reopened=True)),
            ("edd evidence", edd, lambda v: plan_domain.evidence_for("EDD", v)),
            ("verify evidence", VERIFIED, lambda v: plan_domain.evidence_for("verify-only", v)),
            ("spec", {**SPEC, "design": "D", "scope": ["s"]}, plan_domain.spec_fields),
            ("drift task", {"requirements": [NEW_REQ], "checklist": ["Do"], "title": "T", "files": ["a.py"],
                            "context": full_task["context"], "verify": full_task["verify"]}, plan_domain.drift_task),
            ("tasks", [full_task], lambda v: plan_domain.build_tasks(v, {})),
            ("signals", {"hard": ["migration"], "soft": ["three-modules"]}, plan_domain.signals),
            ("candidate", {"candidate": {"provider": "p", "model": "m"}, "failure": "quota"},
             lambda v: plan_delegate.failure_report(v, "implement", {"quota", "rate_limit", "other"})),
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
        from plan_domain import EARS_HINT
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


class DocsRoundSeven(unittest.TestCase):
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


class DogfoodSixReplays(GuidedState):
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
