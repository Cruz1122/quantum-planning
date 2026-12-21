"""The launch lifecycle as a table: every status by every event, its repeats, foreign launches and guards."""
import ast
import copy
import unittest
from pathlib import Path

from qp.launches import EVENTS, STATUSES, TRANSITIONS, apply, claim_view, judge, mint
from qp.migrate import upgrade_checks, upgrade_policies, upgrade_launches as upgrade
from qp.store import PlanError
from testkit import concurrent_load_tests as load_tests

P = {"provider": "p", "model": "m1"}
Q = {"provider": "q", "model": "m2"}
# The specification, written independently of qp.launches.TRANSITIONS: a status the launch moves to, "repeat" for
# a no-op, or the error code that refuses the event. Track and fail use a run and a failure the launch has not seen.
EXPECTED = {
    "pending": {"track": "tracked", "fail": "failed", "complete": "done", "supersede": "retired", "retire": "retired",
                "record": "repeat", "work": "repeat"},
    "tracked": {"track": "run_mismatch", "fail": "launch_tracked", "complete": "done", "supersede": "repeat",
                "retire": "retired", "record": "repeat", "work": "repeat"},
    "failed": {"track": "stale_launch", "fail": "stale_launch", "complete": "stale_brief", "supersede": "repeat",
               "retire": "repeat", "record": "stale_launch", "work": "stale_brief"},
    "done": {"track": "run_mismatch", "fail": "stale_launch", "complete": "repeat", "supersede": "repeat",
             "retire": "repeat", "record": "repeat", "work": "repeat"},
    "retired": {"track": "stale_launch", "fail": "stale_launch", "complete": "stale_brief", "supersede": "repeat",
                "retire": "repeat", "record": "stale_launch", "work": "stale_brief"},
}


def plan_with(status, *, worker="w1", task_status="in_progress"):
    """A plan whose T-001 holds one launch in the given status, issued to the claim's current attempt."""
    launch = {"id": "L1", "worker": worker, "candidate": {**P, "effort": "low", "pool": "primary"}, "status": status,
              "at": "2026-12-20T00:00:00+00:00"}
    if status in {"tracked", "done"}:
        launch["run_id"] = "run-1"
    if status == "failed":
        launch["failure"] = {"kind": "quota", "candidate": P}
    task = {"id": "T-001", "status": task_status, "worker": "w1", "execution": {"mode": "delegated"},
            "launches": [launch]}
    return {"key": "sample", "tasks": {"T-001": task}}


def outcome(plan, event, launch_id="L1", **payload):
    task = plan["tasks"]["T-001"]
    payload = {"track": {"run_id": "run-2"}, "fail": {"candidate": P, "failure": "other"}}.get(event, {}) | payload
    before = copy.deepcopy(plan)
    try:
        launch, target = judge(plan, task, event, launch_id, **payload)
    except PlanError as exc:
        assert plan == before, "a refused report must not write"
        return exc.code
    assert plan == before, "judge must not write"
    return "repeat" if target is None else target


class LaunchTable(unittest.TestCase):
    def test_table_covers_every_status_and_event(self):
        self.assertEqual(set(TRANSITIONS), set(STATUSES))
        for status in STATUSES:
            self.assertEqual(set(TRANSITIONS[status]), set(EVENTS), status)

    def test_each_status_by_each_event(self):
        for status in STATUSES:
            for event in EVENTS:
                with self.subTest(status=status, event=event):
                    self.assertEqual(outcome(plan_with(status), event), EXPECTED[status][event])

    def test_reports_that_repeat_the_record_are_no_ops(self):
        self.assertEqual(outcome(plan_with("tracked"), "track", run_id="run-1"), "repeat")
        self.assertEqual(outcome(plan_with("done"), "track", run_id="run-1"), "repeat")
        unlaunched = plan_with("done")
        del unlaunched["tasks"]["T-001"]["launches"][0]["run_id"]
        # The worker finished before the coordinator tracked it: the first late track records its run.
        self.assertEqual(outcome(unlaunched, "track", run_id="run-9"), "done")
        self.assertEqual(outcome(plan_with("failed"), "fail", failure="quota"), "repeat")
        self.assertEqual(outcome(plan_with("failed"), "fail", candidate=Q, failure="quota"), "stale_launch")

    def test_launches_outside_the_current_attempt_are_refused_whatever_their_status(self):
        for status in STATUSES:
            for event in ("track", "fail", "complete", "record", "work"):
                expected = "stale_brief" if event in {"complete", "work"} else "stale_launch"
                with self.subTest(status=status, event=event):
                    retired = plan_with(status, worker="w0")
                    retired["tasks"]["T-001"]["retired_workers"] = ["w0"]
                    # Even a byte-identical repeat of a retired attempt's report is refused, not deduplicated.
                    repeat = {"run_id": "run-1"} if event == "track" else {"failure": "quota"} if event == "fail" else {}
                    self.assertEqual(outcome(retired, event, **repeat), expected)
                    released = plan_with(status, task_status="pending")
                    self.assertEqual(outcome(released, event, **repeat), expected)
                    self.assertEqual(outcome(plan_with(status), event, launch_id="other"), expected)
                    self.assertEqual(outcome(plan_with(status), event, launch_id=None), expected)

    def test_guards_run_after_the_table(self):
        self.assertEqual(outcome(plan_with("pending"), "fail", candidate=Q), "candidate_mismatch")
        # A live launch compares the candidate first, so a tracked run's refusal never offers to defer another route.
        self.assertEqual(outcome(plan_with("tracked"), "fail", candidate=Q), "candidate_mismatch")
        # A retired launch is refused as stale before its candidate is compared.
        self.assertEqual(outcome(plan_with("retired"), "fail", candidate=Q), "stale_launch")
        shared = plan_with("pending")
        shared["tasks"]["T-002"] = {"id": "T-002", "status": "done", "worker": "w9", "launches": [
            {"id": "L9", "worker": "w9", "candidate": None, "status": "done", "run_id": "run-2", "at": "x"}]}
        self.assertEqual(outcome(shared, "track", run_id="run-2"), "run_mismatch")
        self.assertEqual(outcome(plan_with("pending"), "track", worker="w2"), "not_claimed")

    def test_a_late_track_records_the_first_run_and_refuses_another(self):
        plan = plan_with("done")
        task = plan["tasks"]["T-001"]
        del task["launches"][0]["run_id"]
        launch, target = judge(plan, task, "track", "L1", run_id="run-9")
        apply(launch, target, run_id="run-9")
        self.assertEqual(outcome(plan, "track", run_id="run-9"), "repeat")
        self.assertEqual(outcome(plan, "track", run_id="run-8"), "run_mismatch")

    def test_only_the_attempts_head_launch_speaks_for_it(self):
        """A superseded or failed launch is history once a later launch of the attempt exists."""
        plan = plan_with("failed")
        task = plan["tasks"]["T-001"]
        task["launches"].append({"id": "L2", "worker": "w1", "candidate": {**Q, "effort": "low", "pool": "fallback"},
                                 "status": "pending", "at": "2026-12-20T00:00:01+00:00"})
        self.assertEqual(outcome(plan, "retire"), "stale_launch")
        self.assertEqual(outcome(plan, "work"), "stale_brief")
        # A resent failure report stays a no-op.
        self.assertEqual(outcome(plan, "fail", failure="quota"), "repeat")
        self.assertEqual(outcome(plan, "retire", launch_id="L2"), "retired")

    def test_minted_ids_name_project_plan_task_attempt_and_launch_with_64_random_bits(self):
        plan = plan_with("failed")
        task = plan["tasks"]["T-001"]
        task["retired_workers"] = ["w0"]
        ids = {mint(plan, task, project, None)["id"] for project in ("alpha-11111111", "beta-22222222")}
        self.assertEqual(len(ids), 2)
        for value in ids:
            self.assertRegex(value, r"\A(alpha-11111111|beta-22222222)-sample-T-001-a2-l[23]-[0-9a-f]{16}\Z")

    def test_legacy_ids_map_into_the_ledger_without_sharing_a_launch(self):
        legacy = {"key": "sample", "tasks": {
            "T-001": {"id": "T-001", "status": "done", "worker": "same", "execution": {
                "mode": "delegated", "claimed_at": "2026-12-20T00:00:00+00:00", "launches": 1, "run_id": "old"}},
            "T-002": {"id": "T-002", "status": "in_progress", "worker": "same", "execution": {
                "mode": "delegated", "claimed_at": "2026-12-20T00:00:00+00:00", "launches": 1}},
            "T-003": {"id": "T-003", "status": "in_progress", "worker": "solo", "execution": {
                "mode": "delegated", "claimed_at": "2026-12-20T00:00:00+00:00", "launches": 2,
                "route": {"provider": "q", "model": "m2", "effort": "low", "native_option": None,
                          "candidates": [{**Q, "effort": "low", "pool": "fallback"}]}}},
        }}
        first, second = upgrade(copy.deepcopy(legacy), "proj-0123abcd"), upgrade(copy.deepcopy(legacy), "proj-0123abcd")
        self.assertEqual(first, second, "the mapping must not change between reads")
        ids = {tid: claim_view(task).get("launch_id") for tid, task in first["tasks"].items()}
        # A derived ID no other task shares keeps keying the launch the old CLI issued.
        self.assertEqual(ids["T-003"], "solo-l2")
        self.assertRegex(ids["T-002"], r"\Aproj-0123abcd-sample-T-002-a1-l1-[0-9a-f]{16}\Z")
        self.assertEqual(first["tasks"]["T-001"]["launches"][0]["status"], "done")
        self.assertEqual(first["tasks"]["T-003"]["launches"][0]["candidate"]["model"], "m2")
        self.assertNotIn("launches", first["tasks"]["T-003"]["execution"])
        # T-001's finished run cannot be attached to T-002.
        self.assertEqual(outcome({**first, "tasks": {"T-001": first["tasks"]["T-002"], "T-009": first["tasks"]["T-001"]}},
                                 "track", launch_id=ids["T-002"], run_id="old", worker="same"), "run_mismatch")
        self.assertRegex(first["tasks"]["T-001"]["launches"][0]["id"], r"\Aproj-0123abcd-sample-T-001-a1-l1-[0-9a-f]{16}\Z")


if __name__ == "__main__":
    unittest.main()


class StoredShapes(unittest.TestCase):
    def test_a_fallback_claim_stored_as_defaults_reads_as_defaults_fallback(self):
        plan = {"tasks": {"T-001": {"id": "T-001", "execution": {"mode": "delegated", "model_policy": "defaults"}},
                          "T-002": {"id": "T-002", "execution": {"mode": "delegated", "model_policy": "defaults"}}},
                "delegation_records": {"T-001/implement/resolved": {"policy": "defaults-fallback", "policy_note": "n"},
                                       "T-002/implement/resolved": {"policy": "defaults"}}}
        upgrade_policies(plan)
        self.assertEqual([plan["tasks"][tid]["execution"]["model_policy"] for tid in ("T-001", "T-002")],
                         ["defaults-fallback", "defaults"])

    def test_a_check_that_named_its_own_task_names_the_revise(self):
        plan = {"dependent_checks": {"T-001": ["T-001"], "T-002": ["T-001", "T-002"], "T-003": ["T-001"]}}
        upgrade_checks(plan)
        self.assertEqual(plan["dependent_checks"],
                         {"T-001": ["revise"], "T-002": ["T-001", "revise"], "T-003": ["T-001"]})


class LedgerOwnership(unittest.TestCase):
    def test_only_launches_reads_or_writes_launch_records(self):
        """Every other module goes through qp.launches, so the table above is the whole lifecycle. qp.migrate builds
        the ledger of a claim stored before it existed, the one other writer, and goes when that upgrade goes."""
        # Keys only a launch record or the task's ledger holds; request fields such as failure are excluded.
        owned = {"launches", "legacy", "deferred_until_unix", "retired_at", "done_at"}
        scripts = Path(__file__).parent
        for path in [scripts / "plan.py", *sorted((scripts / "qp").glob("*.py"))]:
            if path.name in {"launches.py", "migrate.py"}:
                continue
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                key = None
                if isinstance(node, ast.Constant) and node.value == "launches":
                    key = node.value
                elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
                    key = node.slice.value
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr in {"get", "pop", "setdefault"} and node.args
                      and isinstance(node.args[0], ast.Constant)):
                    key = node.args[0].value
                with self.subTest(path=path.name, line=getattr(node, "lineno", None)):
                    self.assertNotIn(key, owned)
