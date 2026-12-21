import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from testkit import concurrent_load_tests as load_tests

CLI = Path(__file__).with_name("plan.py")
SKILL = CLI.parents[1]
REQ = "When the user saves changes, the system shall persist them."
# Requirement wording a docs-only agent sent in a dogfood run; EARS allows any named subject.
DIVIDE_REQ = "When b is 0, div(a, b) shall raise ZeroDivisionError."
VERIFIED = {"commands": [{"command": "true", "result": "Verified", "exit_code": 0}]}
# Trimmed from a real T3 orchestrator_capabilities payload: extra keys at every level, models without
# options, boolean option values, an effort option with no usable level, and an empty provider.
REAL_CAPABILITIES = {
    "inheritedModel": "claude-opus-5-5", "features": {"cancellation": True},
    "providers": [
        {"providerInstanceId": "codex", "driverKind": "codex", "canRunChildTask": True, "constraints": [],
         "models": [{"id": "gpt-6.2-sol", "favorite": True, "options": [
             {"id": "reasoningEffort", "values": ["low", "medium", "high", "xhigh", "max", "ultra"], "default": "low"},
             {"id": "serviceTier", "values": ["default", "priority"], "default": "default"}]}]},
        {"providerInstanceId": "claudeAgent", "canRunChildTask": True, "models": [
            {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "options": [
                {"id": "effort", "values": ["low", "medium", "high", "xhigh", "max", "ultrathink"]},
                {"id": "ultracode", "values": [False, True]}]}]},
        {"providerInstanceId": "cursor", "canRunChildTask": False, "constraints": ["Provider instance is disabled."],
         "models": [{"id": "grok-4.7", "options": [{"id": "reasoning_effort", "values": ["low", "medium"]}]}]},
        {"providerInstanceId": "opencode", "canRunChildTask": True, "omittedModels": 42, "models": [
            {"id": "github-copilot/auto", "options": [{"id": "variant", "values": ["t3:default", "balance"]}]},
            {"id": "opencode/big-pickle", "label": "Big Pickle"}]},
        {"providerInstanceId": "muse", "canRunChildTask": False, "models": []},
    ],
}


def task(task_id="T-001", discipline="verify-only", files=None, depends=None):
    return {
        "id": task_id, "title": f"Deliver {task_id}", "discipline": discipline,
        "requirements": [REQ], "checklist": [{"id": "C-1", "text": "Verify the change"}],
        "files": files if files is not None else [f"{task_id}.txt"],
        "depends": depends or [],
    }


def fill(template, evidence=VERIFIED, **extra):
    return {**template, "evidence": evidence, **extra}


def doc_text(name):
    return (SKILL / name).read_text()



def capability(provider, model, option="effort"):
    """One T3 orchestrator_capabilities provider entry with an effort option."""
    return {"providerInstanceId": provider, "canRunChildTask": True,
            "models": [{"id": model, "options": [{"id": option, "values": ["low", "medium", "high", "xhigh"]}]}]}


# Each next_action and the commands its next_request may name; None means wait for an event, with no request.
GUIDED = {
    "explore": {"wave-open", "wave-probe"}, "record_probes": {"wave-probe"}, "close_wave": {"wave-close"},
    "converge": {"converge"}, "escalate": {"revise"}, "approve_requirements": {"approve"},
    "approve_design": {"approve"}, "approve_drift": {"approve"}, "propose_requirements": {"revise"},
    "propose_design": {"revise"}, "add_tasks": {"revise"}, "revise_blocked": {"revise"}, "revise_spec": {"drift"},
    "check_dependents": {"revise"},
    "dispatch": {"next", "orchestrate"}, "finalize": {"finalize"}, "wait": None, "complete": None,
    "reconcile_takeover": {"orchestrate"}, "recover_overdue": {"orchestrate"}, "reconcile_launch": {"orchestrate", "next"},
    "track_launch": {"orchestrate"}, "reconcile_phase": {"complete", "prepare-edd", "orchestrate"},
    "resume_inline": {"complete", "prepare-edd"}, "cancellation_pending": {"orchestrate"}, "await_event": None,
}
# Commands whose results describe no single plan, so they carry no next_action.
PLANLESS = {"classify", "protocol", "commands", "gc", "resume"}
SAMPLES = {"worker": "guided-worker", "coordinator": "guided-lead", "reason": "Observed reason", "hypothesis": "H", "criterion": "C",
           "probe": "Probe", "decision": "keep", "tasks": [task("T-090")], "spec": {"design": "Revised design"},
           "requirements": [REQ], "acceptance": ["Given data, When saved, Then it persists"], "design": "Revised design",
           "hard": ["requested-spec"], "run_id": "guided-run", "integration": "Merged", "stopped": True, "command": "true",
           "result": "Verified", "exit_code": 0, "pass_rate": 0.9, "checklist": ["Verify the revised behavior"],
           "baseline": {"dataset": "cases.jsonl", "graders": "exact", "baseline": 0.5, "threshold": 0.8, "runs": 2},
           "capabilities": {"providers": [capability("p", "m1")]}}


def sample_values(command, value, field=None):
    """Replace each null in a request template with a value the CLI accepts, as a coordinator would."""
    if isinstance(value, dict):
        return {key: sample_values(command, item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [sample_values(command, item, field) for item in value]
    if value is not None:
        return value
    if field == "evidence":
        return VERIFIED if command == "finalize" else "Observed"
    return SAMPLES[field]

class PlanCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.temp = Path(directory.name)
        self.home = self.temp / "home"
        self.project = self.temp / "project"
        self.home.mkdir()
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.env = dict(os.environ, HOME=str(self.home), TMPDIR=str(self.temp))

    def call(self, command, *, error=None, **data):
        if command == "next" and data.get("delegated") is True and not data.keys() & {"capabilities", "available"} \
                and not data.pop("without_catalog", False):
            # A new delegated claim needs the runtime catalog (review-r7 P2-7). Tests about claims and launches send
            # the trimmed real payload; a test about the refusal itself opts out with without_catalog.
            data["capabilities"] = REAL_CAPABILITIES
            config = self.home / ".config/quantum-planning/models.json"
            if config.is_file():
                # A test's model map routes on its own fixture models, so the catalog lists them.
                routes = {(entry["provider"], entry["model"]) for pools in json.loads(config.read_text())["tiers"].values()
                          if isinstance(pools, dict) for pool in ("primary", "fallback")
                          for entry in pools.get(pool, []) if isinstance(entry, dict)}
                data["capabilities"] = {"providers": [capability(*route) for route in sorted(routes)]}
        proc = subprocess.run(
            [sys.executable, str(CLI), command], input=json.dumps(data), text=True,
            capture_output=True, cwd=self.project, env=self.env, timeout=15,
        )
        self.assertTrue(proc.stdout, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 1 if error else 0, result)
        self.assertEqual(result["ok"], error is None, result)
        if error:
            self.assertEqual(result["error"]["code"], error, result)
        elif command not in PLANLESS and result.get("strategy") != "micro-plan":
            self.assertGuidanceShape(result)
        for entry in result.get("plans", []) if command == "resume" else []:
            self.assertGuidanceShape(entry)
        return result

    def assertGuidanceShape(self, result):
        """Every plan result names a known next_action, with a request exactly when that action has one."""
        action, guidance = result["next_action"], result["next_request"]
        self.assertIn(action, GUIDED, result)
        if GUIDED[action] is None:
            self.assertIsNone(guidance, result)
        else:
            self.assertIn(guidance["command"], GUIDED[action], result)

    def init(self, tasks=None, hard=None, soft=None):
        return self.call("init", key="sample", title="Test plan",
                         signals={"hard": hard or [], "soft": soft or []},
                         spec={"outcome": "Save changes", "requirements": [REQ],
                               "acceptance": ["Given a valid change, When it is saved, Then it persists"],
                               **({} if hard else {"design": "Use the existing store"})}, tasks=tasks or [])

    def claim(self, worker="parent", **data):
        return self.call("next", worker=worker, **data)

    def assertValidState(self, key="sample"):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        project = self.call("resume")["project_key"]
        state = self.home / ".local/state/plans" / project / key / "plan.json"
        schema = json.loads((CLI.parents[1] / "schema/plan.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(json.loads(state.read_text()))

    def assertLaunchId(self, launch_id, rest):
        """A launch ID names the project, plan, task, attempt and launch, then 64 random bits."""
        project = self.call("resume")["project_key"]
        self.assertRegex(launch_id, rf"\A{re.escape(project)}-sample-{re.escape(rest)}-[0-9a-f]{{16}}\Z")

    def models(self, tiers):
        path = self.home / ".config/quantum-planning/models.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "tiers": tiers}))

    def gated(self, tasks):
        """Create a gated SDD plan and pass both approvals so its tasks are ready."""
        self.init(hard=["public-contract"])
        self.call("approve", phase="requirements")
        self.call("revise", spec={"design": "Use the existing store"})
        self.call("approve", phase="design")
        return self.call("revise", tasks=tasks)

    def track(self, claim, run_id, coordinator="lead", **extra):
        """Track a delegated claim's current launch, as execute.md step 4 describes."""
        return self.call("orchestrate", action="track", coordinator=coordinator, task_id=claim["task"]["id"],
                         worker=claim["worker"], launch_id=claim["launch_id"], run_id=run_id, **extra)

    def done(self, task_id="T-001", worker="parent", **evidence):
        return self.call("task-status", task_id=task_id, status="done", worker=worker,
                         evidence=evidence)

    def test_sdd_approvals_and_red_green_evidence(self):
        self.assertEqual(self.init(hard=["public-contract"])["phase"], "requirements")
        self.assertEqual(self.claim()["state"], "awaiting_approval")
        requirements = self.call("spec", section="requirements")
        self.assertEqual(requirements["spec"]["requirements"], [REQ])
        self.assertTrue(requirements["spec"]["acceptance"])
        self.assertNotIn("design", requirements["spec"])
        self.call("approve", phase="design", error="wrong_phase")
        self.call("approve", phase="requirements")
        self.call("revise", spec={"design": "Write and verify the new contract"})
        self.call("approve", phase="design")
        implementation = task(discipline="TDD")
        implementation["delegation"] = {"context_percent": 45}
        self.call("revise", tasks=[implementation])
        sol = {"provider": "codex", "model": "sol"}
        opus = {"provider": "claudeAgent", "model": "opus"}
        available = [{**model, "efforts": ["medium", "high"]} for model in [sol, opus]]
        model_path = self.home / ".config/quantum-planning/models.json"
        model_path.parent.mkdir(parents=True)
        model_path.write_text(json.dumps({"version": 1, "tiers": {
            "standard": {"primary": [sol]}, "deep": {"primary": [sol], "fallback": [opus]},
        }}))
        self.call("delegate", task_id="T-001", role="implement", available=available)
        self.call("delegate", action="record", task_id="T-001", role="implement", actual={**sol, "effort": "medium"})
        self.assertEqual(self.claim()["task"]["id"], "T-001")
        self.call("task-status", task_id="T-001", status="done", worker="parent",
                  error="checklist_incomplete")
        self.call("check", task_id="T-001", item_id="C-1", worker="parent")
        evidence = {"test": "test_save", "command": "unittest test_save",
                    "red": {"exit_code": 1, "result": "Required assertion failed"},
                    "green": {"exit_code": 0, "result": "Passed"}}
        self.call("task-status", task_id="T-001", status="done", worker="parent",
                  evidence={**evidence, "red": evidence["green"]}, error="invalid_evidence")
        self.done(**evidence)
        self.assertEqual(self.call("progress")["done"], 1)
        self.assertEqual(self.claim()["state"], "final_validation")
        self.call("revise", tasks=[task("T-002")], reason="Acceptance found a missing recovery check")
        self.assertEqual(self.claim()["task"]["id"], "T-002")
        self.call("check", task_id="T-002", item_id="C-1", worker="parent")
        self.done("T-002", commands=[{"command": "true", "result": "Verified recovery", "exit_code": 0}])
        validator = self.call("delegate", scope="final-validation", role="validate", available=available)
        self.assertEqual([candidate["model"] for candidate in validator["roles"]["validate"]["candidates"]], ["opus"])
        self.call("delegate", action="record", scope="final-validation", role="validate",
                  actual={**sol, "effort": "high"}, error="not_resolved")
        self.call("orchestrate", action="start", coordinator="parent")
        final_evidence = {"commands": [
            {"command": "unittest test_save", "result": "Acceptance passed", "exit_code": 0}
        ]}
        self.call("finalize", coordinator="other", evidence=final_evidence, error="not_coordinator")
        final = self.call("finalize", coordinator="parent", evidence=final_evidence)
        self.assertEqual(final["phase"], "complete")

    def test_odd_limits_and_convergence(self):
        self.assertEqual(self.init()["strategy"], "ODD")
        for round_number in range(3):
            self.assertEqual(self.claim()["state"], "wave_required")
            self.call("wave-open", hypothesis="The cache is stale", criterion="Reproduce once")
            self.call("wave-close", decision="kill", error="invalid_request")
            for number in range(3):
                probe = self.call("wave-probe", probe=f"Check {number}")["probe_id"]
                self.call("wave-probe", probe_id=probe, evidence="No stale entry")
            self.assertEqual(self.claim()["state"], "budget_exceeded")
            self.call("wave-close", decision="kill", evidence="No reproduction")
        self.assertEqual(self.claim()["state"], "escalate")
        self.call("wave-open", hypothesis="Extra wave", criterion="Some result", error="escalate")
        # odd.md step 5: spent waves without a kept one stop for the user, so converge waits for the escalation.
        refused = self.call("converge", tasks=[task()], evidence="External trace isolated the cause", error="escalate")
        self.assertEqual(refused["error"]["user_gate"]["action"], "escalate")
        self.assertEqual(refused["error"]["next_request"]["request"]["hard"], None)
        promoted = self.call("revise", hard=["requested-spec"], reason="The user asked for a spec")
        self.assertEqual((promoted["strategy"], promoted["phase"]), ("SDD", "requirements"))

    def test_coordinator_dispatches_unblocked_work_without_waiting_for_a_slow_worker(self):
        shared = ["slow.txt"]
        plan = self.init([task("T-001", files=shared), task("T-002"),
                          task("T-003", depends=["T-002"]), task("T-004", files=shared)])
        self.call("orchestrate", action="start", coordinator="lead", mode="delegated", run_id="driver")
        self.call("orchestrate", action="start", coordinator="other", error="not_coordinator")
        self.call("next", task_id="T-002", worker="fast", delegated=True, coordinator="other",
                  error="not_coordinator")
        claims = {}
        for task_id, worker in (("T-001", "slow"), ("T-002", "fast")):
            claims[worker] = self.claim(worker, task_id=task_id, coordinator="lead", delegated=True, parallel=True)
            self.track(claims[worker], f"run-{worker}")
        waiting = self.call("orchestrate")
        self.assertEqual(waiting["state"], "waiting_for_worker")
        # Fresh workers are awaited, never cancelled.
        self.assertEqual(waiting["next_action"], "await_event")
        self.call("orchestrate", action="handoff", coordinator="lead", successor="new", reason="Transfer",
                  error="workers_active")
        self.assertEqual([item["worker"] for item in waiting["active"]], ["slow", "fast"])
        plan_json = Path(plan["path"]) / "plan.json"
        contents = json.loads(plan_json.read_text())
        contents["tasks"]["T-001"]["launches"][-1]["deadline_at"] = "2000-01-01T00:00:00+00:00"
        plan_json.write_text(json.dumps(contents))
        self.assertEqual(self.call("orchestrate")["state"], "worker_deadline")
        self.call("check", task_id="T-002", worker="fast", item_id="C-1")
        evidence = {"commands": [{"command": "test fast", "result": "passed", "exit_code": 0}]}
        self.call("task-status", task_id="T-002", worker="fast", status="done", evidence=evidence,
                  error="not_coordinator")
        self.assertEqual(self.call("orchestrate")["runnable"], [])
        unnamed = self.call("task-status", task_id="T-002", worker="fast", status="done", evidence=evidence,
                            coordinator="lead", integration="Merged", error="invalid_request")["error"]
        self.assertEqual(unnamed["missing"], ["launch_id"])
        self.assertEqual(unnamed["commands"]["complete"]["launch_id"], claims["fast"]["launch_id"])
        self.call("task-status", task_id="T-002", worker="fast", status="done", evidence=evidence,
                  coordinator="lead", integration="Merged and tested in the execution checkout",
                  launch_id=claims["fast"]["launch_id"])
        state = self.call("orchestrate")
        self.assertEqual(state["state"], "dispatch")
        self.assertEqual(state["runnable"], ["T-003"])
        self.assertEqual([item["worker"] for item in state["active"]], ["slow"])
        self.assertTrue(state["active"][0]["overdue"])
        self.call("next", task_id="T-003", worker="other", parallel=True, error="not_coordinator")
        self.assertEqual(self.claim("next", coordinator="lead", parallel=True)["task"]["id"], "T-003")

    def test_coordinator_recovers_only_a_stopped_claim_and_can_transfer_ownership(self):
        self.init([task()])
        self.call("orchestrate", action="start", coordinator="lead")
        slow = self.claim("slow", task_id="T-001", coordinator="lead", delegated=True)
        unconfirmed = self.call("orchestrate")
        self.assertEqual(unconfirmed["state"], "launch_unconfirmed")
        self.assertTrue(unconfirmed["active"][0]["launch_pending"])
        self.call("check", task_id="T-001", worker="slow", item_id="C-1")
        self.track(slow, "run-slow", timeout_seconds=30)
        cancellation = self.call("orchestrate", action="cancel-requested", coordinator="lead",
                                 task_id="T-001", worker="slow", run_id="run-slow")
        self.assertEqual(cancellation["next_action"], "cancellation_pending")
        self.assertEqual(cancellation["cancellation_pending"], ["T-001"])
        takeover = self.call("orchestrate", action="takeover", coordinator="new-lead", previous="lead",
                             stopped=True, reason="Native coordinator terminated")
        self.assertEqual(takeover["next_action"], "reconcile_takeover")
        self.assertEqual(takeover["inherited"], ["T-001"])
        request = {"action": "requeue", "coordinator": "new-lead", "task_id": "T-001",
                   "worker": "slow", "run_id": "run-slow", "reason": "Stopped stale attempt"}
        self.call("orchestrate", **request, error="worker_not_stopped")
        self.call("orchestrate", **{**request, "run_id": "different"}, stopped=True, error="run_mismatch")
        state = self.call("orchestrate", **request, stopped=True)
        self.assertEqual(state["runnable"], ["T-001"])
        self.assertEqual(state["coordinator"]["id"], "new-lead")
        self.claim("slow", coordinator="new-lead", error="retired_worker")
        replacement = self.claim("replacement", coordinator="new-lead")["task"]
        self.assertFalse(replacement["checklist"][0]["checked"])
        self.call("check", task_id="T-001", worker="slow", item_id="C-1", error="not_claimed")

    def test_worker_reopened_after_blockage_must_verify_all_checks_again(self):
        self.init([task(), task("T-002", depends=["T-001"])])
        self.call("orchestrate", action="start", coordinator="lead")
        self.claim("first", task_id="T-001", coordinator="lead", delegated=True)
        self.call("check", task_id="T-001", worker="first", item_id="C-1")
        self.call("task-status", task_id="T-001", status="blocked", worker="first", coordinator="lead",
                  stopped=True, reason="The first attempt encountered a blocker")
        self.call("revise", task_id="T-001", reason="Reopen with a new worker")
        self.claim("first", coordinator="lead", error="retired_worker")
        self.claim("second", coordinator="lead")
        evidence = {"commands": [{"command": "check", "result": "ok", "exit_code": 0}]}
        self.call("task-status", task_id="T-001", status="done", worker="second",
                  evidence=evidence, error="checklist_incomplete")
        self.assertEqual(self.call("orchestrate")["runnable"], [])
        self.call("check", task_id="T-001", worker="second", item_id="C-1")
        self.call("task-status", task_id="T-001", status="pending", worker="second",
                  reason="Return the task", error="worker_not_stopped")
        self.call("task-status", task_id="T-001", status="pending", worker="second",
                  reason="Stopped cleanly", stopped=True)
        self.assertFalse(self.claim("third", coordinator="lead")["task"]["checklist"][0]["checked"])

    def test_takeover_can_release_a_claim_stored_without_execution(self):
        plan = self.init([task(), task("T-002", depends=["T-001"])])
        self.claim("old-worker")
        self.call("check", task_id="T-001", worker="old-worker", item_id="C-1")
        path = Path(plan["path"]) / "plan.json"
        state = json.loads(path.read_text())
        del state["tasks"]["T-001"]["execution"]
        path.write_text(json.dumps(state))
        self.call("orchestrate", action="takeover", coordinator="lead", previous="old-worker",
                  stopped=True, reason="The old process terminated")
        self.assertEqual(self.call("orchestrate")["next_action"], "reconcile_takeover")
        self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-001",
                  worker="old-worker", stopped=True, reason="The old process stopped")
        self.assertFalse(self.claim("new-worker", coordinator="lead")["task"]["checklist"][0]["checked"])

    def test_overdue_worker_remains_actionable_during_drift_approval(self):
        plan = self.init([task(), task("T-002")])
        self.call("orchestrate", action="start", coordinator="lead")
        self.track(self.claim("slow", task_id="T-001", coordinator="lead", delegated=True), "slow-run")
        self.claim("other", task_id="T-002", coordinator="lead", parallel=True)
        self.call("drift", task_id="T-002", worker="other", reason="Public contract changed",
                  hard=["public-contract"])
        path = Path(plan["path"]) / "plan.json"
        state = json.loads(path.read_text())
        state["tasks"]["T-001"]["launches"][-1]["deadline_at"] = "2000-01-01T00:00:00+00:00"
        path.write_text(json.dumps(state))
        available = self.call("orchestrate")
        self.assertEqual(available["state"], "awaiting_approval")
        self.assertEqual(available["overdue"], ["T-001"])
        self.assertEqual(available["next_action"], "recover_overdue")

    def test_coordinator_for_a_single_task_can_delegate_or_run_inline(self):
        self.init([task()])
        cfg = self.home / ".config/quantum-planning/models.json"
        cfg.parent.mkdir(parents=True)
        route = {"provider": "codex", "model": "sol"}
        cfg.write_text(json.dumps({"version": 1, "tiers": {"deep": {"primary": [route]}}}))
        selected = self.call("delegate", scope="orchestrate", role="orchestrate",
                             available=[{**route, "efforts": ["high"]}])
        self.assertEqual(selected["mode"], "single")
        self.assertEqual(selected["roles"]["orchestrate"]["tier"], "deep")
        inline = self.call("delegate", scope="orchestrate", role="orchestrate", supported=False)
        self.assertEqual(inline["mode"], "inline")
        self.claim("main")
        self.assertEqual(self.call("orchestrate")["coordinator"]["id"], "main")

    def test_coordinator_can_replan_a_blocked_task_while_other_work_is_running(self):
        self.init([task("T-001"), task("T-002")])
        self.claim("slow", task_id="T-001", parallel=True)
        self.claim("blocked", task_id="T-002", parallel=True)
        self.call("task-status", worker="blocked", task_id="T-002", status="blocked", reason="Missing fixture")
        self.call("revise", task_id="T-002", reason="Use a local fixture",
                  replace_tasks=[task("T-002", files=["fixture.txt"])])
        status = self.call("orchestrate")
        self.assertEqual(status["runnable"], ["T-002"])
        self.assertEqual([entry["worker"] for entry in status["active"]], ["slow"])

    def test_distinct_parallel_claims_and_atomic_updates(self):
        path = Path(self.init([task(f"T-{index:03}") for index in range(1, 9)])["path"])
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda i: self.claim(f"worker-{i}", parallel=True)["task"]["id"], range(8)))
            self.assertEqual(len(set(claims)), 8)

            def complete(index):
                worker, task_id = f"worker-{index}", claims[index]
                self.call("check", worker=worker, task_id=task_id, item_id="C-1")
                self.done(task_id, worker, commands=[{"command": "true", "result": "ok", "exit_code": 0}])

            list(pool.map(complete, range(8)))
        self.assertEqual(self.call("progress")["done"], 8)
        self.assertEqual((path / "spec.md").read_text().count("- [x] T-"), 8)
        self.assertEqual(len(json.loads((path / "plan.json").read_text())["tasks"]), 8)

    def test_storage_fallback_only_on_init_and_retention(self):
        local_state = self.home / ".local/state"
        local_state.parent.mkdir()
        local_state.touch()
        result = self.init([task()])
        self.assertEqual(result["storage"], "tmp-fallback")
        local_state.unlink()
        self.assertEqual(self.call("resume")["selected"]["storage"], "tmp-fallback")
        self.call("init", key="sample", title="Duplicate", spec={"outcome": "Duplicate"}, error="exists")
        canonical = Path(result["path"]) / "plan.json"
        data = json.loads(canonical.read_text())
        data["updated_at"] = "2000-01-01T00:00:00+00:00"
        canonical.write_text(json.dumps(data))
        outside = self.temp / "outside"
        outside.mkdir()
        (canonical.parent.parent / "linked").symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.call("gc")["removed"], ["sample"])
        self.assertTrue(outside.is_dir())
        self.assertEqual(self.call("resume")["plans"], [])

    def test_edd_rejects_metric_below_threshold(self):
        self.init([task(discipline="EDD")])
        self.claim()
        evidence = {"dataset": "fixtures/golden.json", "graders": "graded by schema and rubric",
                    "pass_rate": 0.8, "baseline": 0.7, "threshold": 0.9, "runs": 3}
        self.call("check", worker="parent", task_id="T-001", item_id="C-1", error="invalid_evidence")
        self.call("prepare-edd", worker="parent", task_id="T-001",
                  baseline={key: value for key, value in evidence.items() if key != "pass_rate"})
        self.call("check", worker="parent", task_id="T-001", item_id="C-1")
        self.call("task-status", task_id="T-001", status="done", worker="parent",
                  evidence=evidence, error="invalid_evidence")
        self.done(**{**evidence, "pass_rate": 0.92})

    def test_router_thresholds_and_mixed_unit(self):
        response = self.call("classify", signals={"trivial": True},
                             unit={"model_output": True, "deterministic_change": True})
        self.assertEqual(response["strategy"], "micro-plan")
        self.assertEqual(response["split"], ["TDD", "EDD"])
        self.assertEqual(self.call("classify", signals={"trivial": True, "hard": ["requested-spec"]})["strategy"], "SDD")
        self.assertEqual(self.call("classify", signals={"soft": ["three-modules", "three-modules",
                                                                "external-failures"]})["strategy"], "ODD")
        self.assertEqual(self.call("classify", unit={"disposable_spike": True, "model_output": True})["discipline"],
                         "verify-only")
        self.assertEqual(self.call("init", signals={"trivial": True})["storage"], None)

    def test_wave_wall_clock_budget(self):
        plan_path = Path(self.init()["path"]) / "plan.json"
        self.call("wave-open", hypothesis="Only happens under load", criterion="Reproduce under load")
        document = json.loads(plan_path.read_text())
        document["waves"][0]["opened_at"] = "2000-01-01T00:00:00+00:00"
        plan_path.write_text(json.dumps(document))
        self.assertEqual(self.claim()["state"], "budget_exceeded")
        self.call("wave-probe", probe="New probe", error="budget_exceeded")
        self.call("wave-close", decision="pivot", evidence="Timed out before probe.")

    def test_overlapping_claims_and_blocked_replacement(self):
        self.init([task(files=["src"]), task("T-002", files=["src/nested.txt"]),
                   task("T-003", depends=["T-001"])])
        self.assertEqual(self.claim()["task"]["id"], "T-001")
        self.assertEqual(self.claim("child", parallel=True)["state"], "busy")
        self.call("check", worker="child", task_id="T-001", item_id="C-1", error="not_claimed")
        self.call("task-status", task_id="T-001", status="blocked", worker="parent", reason="Use stable entry point")
        replacement = task(files=["other.txt"])
        replacement["title"] = "Use stable entry point"
        self.call("revise", task_id="T-001", replace_tasks=[replacement])
        self.assertEqual(self.claim("child")["task"]["title"], replacement["title"])
        self.assertEqual(self.claim("parent", task_id="T-002", parallel=True)["task"]["id"], "T-002")

    def test_plan_opened_in_git_subdirectory_resumes_same_key(self):
        canonical_path = Path(self.init([task()])["path"])
        self.project /= "src"
        self.project.mkdir()
        resumed = self.call("resume")["selected"]
        self.assertEqual(resumed["key"], "sample")
        self.assertEqual(Path(resumed["path"]), canonical_path)

    def test_linked_worktree_shares_the_main_plan(self):
        canonical_path = Path(self.init([task()])["path"])
        worktree = self.temp / "isolated-worktree"
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                        "commit", "-q", "--allow-empty", "-m", "Fixture"], cwd=self.project, check=True)
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(worktree)], cwd=self.project, check=True)
        self.project = worktree
        self.assertEqual(Path(self.call("resume")["selected"]["path"]), canonical_path)
        self.assertEqual(self.claim()["task"]["id"], "T-001")

    def test_nonwritable_existing_plan_has_no_tmp_fork(self):
        path = Path(self.init([task()])["path"])
        path.chmod(0o500)
        self.addCleanup(path.chmod, 0o700)
        self.assertEqual(self.call("resume")["selected"]["storage"], "persistent")
        self.call("next", worker="parent", error="storage_error")
        self.call("init", key="sample", title="Duplicate", spec={"outcome": "Duplicate"}, error="exists")
        self.assertEqual(self.call("progress")["in_progress"], [])
        tmp_state = self.temp / f"quantum-planning-{os.getuid()}" / path.parent.name / path.name
        self.assertFalse(tmp_state.exists())

    def test_automatic_retention_reaps_old_plans_from_other_projects(self):
        expired = Path(self.init([task()])["path"]) / "plan.json"
        doc = json.loads(expired.read_text())
        doc["updated_at"] = "2000-01-01T00:00:00+00:00"
        expired.write_text(json.dumps(doc))
        self.project = self.temp / "different-project"
        self.project.mkdir()
        self.assertEqual(self.call("resume")["gc"]["removed"], ["sample"])
        self.assertFalse(expired.exists())

    def test_protocol_and_reads_work_with_unavailable_tmpdir(self):
        unavailable = self.temp / "temp-is-a-file"
        unavailable.touch()
        self.env["TMPDIR"] = str(unavailable)
        self.init([task()])
        self.assertEqual(self.call("resume")["selected"]["storage"], "persistent")
        response = self.call("protocol", discipline="EDD")
        self.assertIn("pass_rate", response["evidence"]["required"])
        self.assertNotIn("pass_rate", response["baseline"]["required"])

    def test_unsearchable_root_never_forks_and_resume_reports_issue(self):
        path = Path(self.init([task()])["path"])
        root = path.parent.parent
        root.chmod(0)
        self.addCleanup(root.chmod, 0o700)
        self.assertTrue(self.call("resume")["issues"])
        self.call("init", key="sample", title="Duplicate", spec={"outcome": "Duplicate"}, error="storage_unavailable")
        root.chmod(0o700)
        self.assertEqual(self.call("progress")["total"], 1)
        self.assertFalse((self.temp / f"quantum-planning-{os.getuid()}" / path.parent.name / "sample").exists())

    def test_sibling_corruption_does_not_block_progress_gc_or_resume(self):
        path = Path(self.init([task()])["path"])
        bad, naive, deep = (path.parent / name for name in ("bad", "no-offset", "too-deep"))
        for sibling in (bad, naive, deep):
            sibling.mkdir()
        (deep / "plan.json").write_text("[" * 20000)
        (bad / "plan.json").write_text('{"version":')
        doc = json.loads((path / "plan.json").read_text())
        doc.update(key="no-offset", updated_at="2026-01-01T00:00:00")
        (naive / "plan.json").write_text(json.dumps(doc))
        self.assertEqual(self.call("progress", key="sample")["total"], 1)
        self.assertEqual(len(self.call("gc")["skipped"]), 3)
        self.assertEqual(len(self.call("resume")["issues"]), 3)

    def test_fallback_resumes_when_persistent_root_permissions_are_invalid(self):
        root = self.home / ".local/state/plans"
        root.mkdir(parents=True, mode=0o755)
        self.assertEqual(self.init([task()])["storage"], "tmp-fallback")
        self.assertEqual(self.call("resume")["selected"]["storage"], "tmp-fallback")
        self.assertEqual(self.claim()["storage"], "tmp-fallback")

    def test_ultra_cap_fallback_and_independent_validator(self):
        plans = [task(), task("T-002")]
        for entry in plans:
            entry["delegation"] = {"modules": 3, "hard": ["migration"]}
        self.init(plans)
        mapping_dir = self.home / ".config/quantum-planning"
        mapping_dir.mkdir(parents=True)
        astra = {"provider": "codex", "model": "astra"}
        fable = {"provider": "claudeAgent", "model": "fable"}
        sol = {"provider": "codex", "model": "sol"}
        opus = {"provider": "claudeAgent", "model": "opus"}
        (mapping_dir / "models.json").write_text(json.dumps({
            "version": 1, "tiers": {
                "ultra": {"primary": [astra], "fallback": [fable]},
                "deep": {"primary": [sol], "fallback": [opus]},
            },
        }))
        available = [{**item, "efforts": ["high", "xhigh"]} for item in [astra, fable, sol, opus]]
        preview = self.call("delegate", task_id="T-001", available=available)
        self.assertEqual(preview["ultra_remaining"], 2)
        self.assertTrue(preview["roles"]["implement"]["ultra_eligible"])
        self.assertEqual(preview["roles"]["implement"]["tier"], "deep")
        self.call("delegate", task_id="T-001", action="record", role="implement",
                  actual={**astra, "effort": "xhigh"}, error="not_resolved")
        for role in ("microplan", "implement"):
            resolved = self.call("delegate", task_id="T-001", role=role, available=available)
            self.assertEqual(resolved["roles"][role]["tier"], "ultra")
            self.assertEqual([item["model"] for item in resolved["roles"][role]["candidates"]],
                             ["astra", "fable", "sol", "opus"])
        self.assertEqual(resolved["ultra_remaining"], 0)
        self.call("delegate", task_id="T-001", action="record", role="implement",
                  actual={**fable, "effort": "xhigh"})
        resolved = self.call("delegate", task_id="T-002", role="implement", available=available)
        self.assertEqual(resolved["roles"]["implement"]["delegation_fallback"], "deep")
        validated = self.call("delegate", task_id="T-002", role="validate", available=available, implementer=sol)
        self.assertEqual([item["model"] for item in validated["roles"]["validate"]["candidates"]], ["opus"])
        self.call("delegate", task_id="T-002", action="record", role="validate", actual={}, reason="Provider unavailable")
        self.assertEqual(self.call("delegate", task_id="T-002", supported=False)["delegation_fallback"], "inline")

    def test_model_effort_and_quota_follow_the_exact_provider_across_projects(self):
        entry = task()
        entry["delegation"] = {"context_percent": 45}
        self.init([entry])
        model_map = self.home / ".config/quantum-planning/models.json"
        model_map.parent.mkdir(parents=True)
        fast_luna = {"provider": "opencode", "model": "openai/gpt-6-luna-fast"}
        codex_luna = {"provider": "codex", "model": "gpt-6-luna"}
        openai_other = {"provider": "opencode", "model": "openai/gpt-6-luna"}
        model_map.write_text(json.dumps({"version": 1, "tiers": {"standard": {
            "primary": [{**fast_luna, "effort": "xhigh"}, {**openai_other, "effort": "xhigh"}],
            "fallback": [{**codex_luna, "effort": "xhigh"}],
        }}}))
        available = [{**model, "efforts": ["high", "xhigh"]} for model in (fast_luna, codex_luna, openai_other)]

        def eligible(catalog):
            result = self.call("delegate", task_id="T-001", role="implement", available=catalog)
            return result["roles"]["implement"]["candidates"]

        self.assertEqual(eligible(available)[0],
                         {**fast_luna, "effort": "xhigh", "pool": "primary"})
        only_high = [{**fast_luna, "efforts": ["high"]}, *available[1:]]
        self.assertEqual(eligible(only_high)[0]["model"], openai_other["model"])
        self.assertEqual(len(eligible(available)), 3)
        self.call("delegate", task_id="T-001", role="implement", action="defer",
                  candidate=fast_luna, failure="quota", retry_after_seconds=3600)
        self.assertEqual([m["model"] for m in eligible(available)], [openai_other["model"], codex_luna["model"]])

        self.project = self.temp / "another-project"
        self.project.mkdir()
        self.init([entry])
        self.assertEqual([m["model"] for m in eligible(available)], [openai_other["model"], codex_luna["model"]])
        self.assertEqual(eligible([available[0]]), [])
        self.call("delegate", task_id="T-001", role="implement", action="defer",
                  candidate=fast_luna, failure="quota", error="not_resolved")

    def test_deferred_model_reenters_the_pool_after_provider_reset(self):
        entry = task()
        entry["delegation"] = {"context_percent": 45}
        self.init([entry])
        route = {"provider": "codex", "model": "gpt-6-luna"}
        model_map = self.home / ".config/quantum-planning/models.json"
        model_map.parent.mkdir(parents=True)
        model_map.write_text(json.dumps({"version": 1, "tiers": {
            "standard": {"primary": [{**route, "effort": "xhigh"}]},
        }}))
        request = {"task_id": "T-001", "role": "implement", "available": [{**route, "efforts": ["xhigh"]}]}
        self.call("delegate", **request)
        result = self.call("delegate", **request, action="defer", candidate=route,
                           failure="rate_limit", retry_after_seconds=1)
        time.sleep(max(0, result["deferred_until_unix"] + 0.05 - time.time()))
        result = self.call("delegate", **request)
        self.assertEqual(result["roles"]["implement"]["candidates"],
                         [{**route, "effort": "xhigh", "pool": "primary"}])

    def test_ultra_can_fall_back_to_a_distinct_model_on_the_same_provider(self):
        entry = task()
        entry["delegation"] = {"modules": 3}
        self.init([entry])
        routes = [
            {"provider": "claudeAgent", "model": "claude-mythos-5-2"},
            {"provider": "claudeAgent", "model": "claude-fable-5-2"},
            {"provider": "codex", "model": "gpt-6.3-astra"},
        ]
        model_map = self.home / ".config/quantum-planning/models.json"
        model_map.parent.mkdir(parents=True)
        model_map.write_text(json.dumps({"version": 1, "tiers": {
            "ultra": {"primary": routes[:1], "fallback": routes[1:], "allow_shared_provider": True},
        }}))
        request = {"task_id": "T-001", "role": "implement",
                   "available": [{**route, "efforts": ["xhigh"]} for route in routes]}
        for index in range(len(routes)):
            result = self.call("delegate", **request)
            self.assertEqual([m["model"] for m in result["roles"]["implement"]["candidates"]],
                             [route["model"] for route in routes[index:]])
            if index < len(routes) - 1:
                self.call("delegate", **request, action="defer", candidate=routes[index], failure="quota")

    def test_bad_model_config_falls_back_inline(self):
        entry = task()
        entry["delegation"] = {"context_percent": 45}
        self.init([entry])
        mapping_dir = self.home / ".config/quantum-planning"
        mapping_dir.mkdir(parents=True)
        model_map = mapping_dir / "models.json"
        available = [{"provider": "codex", "model": "sol", "efforts": ["medium"]}]
        for invalid in ("broken", {"primary": [{"provider": "codex", "model": "sol"}],
                                   "fallback": [{"provider": "codex", "model": "luna"}]}):
            model_map.write_text(json.dumps({"version": 1, "tiers": {"standard": invalid}}))
            result = self.call("delegate", task_id="T-001", role="implement", available=available)
            self.assertEqual(result["delegation_fallback"], "inline")
            self.assertIn("Cannot load model map", result["reason"])

    def test_edd_baseline_is_dropped_by_a_drift_and_measured_again(self):
        edd = task(discipline="EDD")
        self.init([edd])
        self.claim()
        baseline = {"dataset": "golden", "graders": "rubric", "baseline": 0.7, "threshold": 0.9, "runs": 3}
        self.call("prepare-edd", worker="parent", task_id="T-001", baseline=baseline)
        self.call("drift", worker="parent", task_id="T-001", reason="Use the existing gateway")
        self.call("revise", task_id="T-001", spec={"design": "Use gateway"}, replace_tasks=[edd])
        retry = self.claim("parent-retry")
        # A baseline measured before the drift cannot speak for the changed task (review-r7 P1-1).
        self.assertNotIn("eval_baseline", retry["task"])
        self.assertIn("prepare_edd", retry["brief"]["commands"])
        fresh = {**baseline, "baseline": 0.6}
        self.call("prepare-edd", worker="parent-retry", task_id="T-001", baseline=fresh)
        self.call("prepare-edd", worker="parent-retry", task_id="T-001", baseline={**fresh, "threshold": 0.2},
                  error="invalid_evidence")

    def test_hard_drift_requires_spec_revision_and_approval(self):
        self.init([task()])
        self.claim()
        self.call("drift", worker="parent", task_id="T-001", reason="Schema has to change",
                  hard=["migration"])
        self.assertEqual(self.claim()["state"], "awaiting_approval")
        self.call("approve", phase="drift", task_id="T-001", error="wrong_phase")
        self.call("revise", task_id="T-001", reason="Describe migration",
                  spec={"requirements": [REQ]})
        self.assertEqual(self.claim()["state"], "awaiting_approval")
        self.call("approve", phase="requirements")
        self.call("revise", spec={"design": "Approved design candidate"})
        self.call("approve", phase="design")
        self.call("approve", phase="drift", task_id="T-001")
        self.assertEqual(self.claim("parent-retry")["task"]["id"], "T-001")
        self.assertEqual(self.call("progress")["strategy"], "SDD")

    def finish(self, task_id, worker, error=None, **data):
        self.call("check", task_id=task_id, item_id="C-1", worker=worker)
        return self.call("task-status", task_id=task_id, status="done", worker=worker, error=error,
                         evidence={"commands": [{"command": "true", "result": "Verified", "exit_code": 0}]}, **data)

    def test_bounded_wait_is_an_unknown_field(self):
        self.init([task()])
        refused = self.call("orchestrate", bounded_wait=True, error="invalid_request")
        self.assertEqual(refused["error"]["fields"], ["bounded_wait"], refused)

    def test_a_claim_stored_without_execution_reads_as_an_inline_claim(self):
        plan = self.init([task(), task("T-002", depends=["T-001"])])
        self.claim("old-worker")
        path = Path(plan["path"]) / "plan.json"
        state = json.loads(path.read_text())
        del state["tasks"]["T-001"]["execution"]
        path.write_text(json.dumps(state))
        status = self.call("orchestrate")
        self.assertEqual(status["active"][0]["mode"], "inline", status)
        self.call("check", task_id="T-001", item_id="C-1", worker="old-worker")
        self.finish("T-001", "old-worker")
        self.assertValidState()

    def test_init_writes_the_schema_version(self):
        plan = self.init([task()])
        self.assertEqual(json.loads((Path(plan["path"]) / "plan.json").read_text())["version"], 1)
        self.assertValidState()

    def test_a_revised_edd_task_refuses_its_pre_drift_baseline(self):
        edd = task(discipline="EDD")
        self.init([edd, task("T-002")])
        self.claim(task_id="T-001")
        baseline = {"dataset": "golden", "graders": "rubric", "baseline": 0.7, "threshold": 0.9, "runs": 3}
        self.call("prepare-edd", worker="parent", task_id="T-001", baseline=baseline)
        # Claimed and never done: the drift marks the task revised, not reopened, and still keeps the baseline digest.
        self.call("drift", worker="parent", task_id="T-001", reason="Grade the new rubric",
                  task={"checklist": ["Measure again"]})
        self.assertIn("revised", self.claim("parent-retry", task_id="T-001")["brief"])
        self.call("prepare-edd", worker="parent-retry", task_id="T-001", baseline=baseline, error="invalid_evidence")
        self.call("prepare-edd", worker="parent-retry", task_id="T-001", baseline={**baseline, "baseline": 0.6})
        self.assertValidState()

    def test_a_revise_of_approved_requirements_records_itself_as_the_check_origin(self):
        self.gated([task(), task("T-002")])
        self.claim(task_id="T-001")
        self.finish("T-001", "parent")
        self.call("revise", spec={"requirements": [REQ, "The system shall log each saved change."]},
                  reason="Log saves")
        project = self.call("resume")["project_key"]
        stored = json.loads((self.home / ".local/state/plans" / project / "sample/plan.json").read_text())
        self.assertEqual(stored["dependent_checks"], {"T-001": ["revise"]})
        check = self.call("progress")["dependent_checks"][0]
        self.assertEqual((check["id"], check["drifted"]), ("T-001", []), check)
        self.assertIn("revise changed the approved requirements", check["check"])
        self.assertValidState()

    def test_note_on_a_done_task_records_the_finding_while_the_plan_is_open(self):
        self.init([task(files=["a.txt"]), task("T-002", files=["b.txt"])])
        self.claim(task_id="T-001")
        self.finish("T-001", "parent")
        noted = self.call("note", task_id="T-001", worker="parent", kind="fact", paths=["a.txt"],
                          text="Found after completion")
        self.assertTrue(noted["created"], noted)
        self.assertEqual(noted["finding"]["task_id"], "T-001")
        self.assertValidState()

    def test_note_on_a_done_task_accepts_only_its_last_worker_or_the_coordinator(self):
        """review-r9 note_done: any worker name was accepted, so a note could be attributed to another claim."""
        self.init([task(files=["a.txt"]), task("T-002", files=["b.txt"])])
        self.call("orchestrate", action="start", coordinator="lead")
        self.claim(task_id="T-001", coordinator="lead")
        self.finish("T-001", "parent")
        finding = {"task_id": "T-001", "kind": "fact", "paths": ["a.txt"]}
        for stranger in ("lead", "anyone", "w-T-002"):
            refused = self.call("note", worker=stranger, text=f"From {stranger}", error="not_claimed", **finding)
            self.assertIn("parent", refused["error"]["hint"], refused)
            self.assertTrue(refused["error"].keys() & {"next_request", "stop"}, refused)
        own = self.call("note", worker="parent", text="From the last worker", **finding)
        self.assertEqual(own["finding"]["worker"], "parent")
        lead = self.call("note", coordinator="lead", text="From the coordinator", **finding)
        self.assertEqual(lead["finding"]["worker"], "lead")
        self.assertValidState()

    def test_note_on_a_complete_plan_says_it_is_read_only_and_names_init(self):
        self.init([task(files=["a.txt"])])
        self.claim()
        self.finish("T-001", "parent")
        if self.call("progress")["phase"] == "validation":
            self.call("orchestrate", action="start", coordinator="parent")
            self.call("finalize", coordinator="parent", evidence=VERIFIED)
        self.assertEqual(self.call("progress")["phase"], "complete")
        refused = self.call("note", task_id="T-001", worker="parent", kind="fact", paths=["a.txt"], text="Late",
                            error="wrong_phase")
        self.assertIn("read-only", refused["error"]["message"])
        self.assertIn("init", refused["error"]["message"] + refused["error"].get("hint", ""))

    def test_task_context_route_is_validated_and_defaults_empty(self):
        self.init([task("T-001")])
        first = self.call("next")
        self.assertNotIn("context", first["task"])
        self.assertEqual((first["brief"]["route"], first["brief"]["skip"]), ([], []))
        step = {"path": "src", "symbols": ["load"], "why": "Entry point"}
        for context in ({"route": []}, {"route": [step] * 9}, {"route": [{**step, "path": "/abs"}]},
                        {"route": [{**step, "path": "src/*.py"}]}, {"route": [{**step, "path": "../x"}]},
                        {"route": [{**step, "why": "two\nlines"}]}, {"route": [{**step, "extra": 1}]},
                        {"route": [{**step, "path": "src/a.py"}], "skip": ["src"]}, {"route": [step], "other": []}):
            self.call("revise", tasks=[{**task("T-002"), "context": context}], error="invalid_request")
        good = {"route": [step, {"path": "docs/guide.md", "why": "Conventions"}], "skip": ["vendor"]}
        self.call("revise", tasks=[{**task("T-002", discipline="TDD"), "context": good}])
        brief = self.call("next", task_id="T-002")["brief"]
        self.assertEqual((brief["route"], brief["skip"]), (good["route"], ["vendor"]))
        self.assertEqual(brief["evidence_schema_hint"], "TDD")

    def test_note_requires_claim_or_coordinator_and_is_idempotent(self):
        self.init([task("T-001", files=["src/a.py"]), task("T-002", files=["src/b.py"])])
        self.call("orchestrate", action="start", coordinator="lead")
        finding = {"task_id": "T-001", "kind": "gotcha", "paths": ["src/a.py"], "text": "Imports are lazy"}
        self.call("note", worker="w1", error="not_claimed", **finding)
        self.claim("w1", task_id="T-001", coordinator="lead")
        revision = self.call("progress")["revision"]
        first = self.call("note", worker="w1", **finding)
        self.assertEqual((first["finding"]["id"], first["created"]), ("F-001", True))
        again = self.call("note", worker="w1", **{**finding, "paths": ["src/a.py", "src/a.py"]})
        self.assertEqual((again["finding"]["id"], again["created"]), ("F-001", False))
        self.call("note", worker="stranger", error="not_claimed", **finding)
        self.call("note", coordinator="other", error="not_coordinator", **finding)
        lead = self.call("note", coordinator="lead", task_id="T-002", kind="fact", paths=["src/b.py"], text="Pure module")
        self.assertEqual((lead["finding"]["id"], lead["finding"]["worker"]), ("F-002", "lead"))
        for bad in ({"kind": "opinion"}, {"paths": []}, {"paths": [f"p{n}" for n in range(9)]},
                    {"paths": ["/etc"]}, {"text": "x" * 301}, {"text": "two\nlines"}):
            self.call("note", worker="w1", error="invalid_request", **{**finding, **bad})
        self.assertEqual(self.call("progress")["revision"], revision)

    def test_brief_selects_relevant_findings_and_preserves_invariants(self):
        api = task("T-003", files=["src/core/api.py"], depends=["T-001"])
        api["context"] = {"route": [{"path": "lib/util.py", "why": "Helper used by the API"}], "skip": ["vendor"]}
        self.init([task("T-001", files=["src/core"]), task("T-002", files=["docs/x.md"]), api])
        self.call("orchestrate", action="start", coordinator="lead")
        self.claim("w1", task_id="T-001", coordinator="lead")
        for actor, task_id, kind, path in (
            ({"coordinator": "lead"}, "T-001", "invariant", "src/core/api.py"),  # F-001 files overlap: preserve
            ({"worker": "w1"}, "T-001", "fact", "tools/build.sh"),  # F-002 dependency: findings
            ({"coordinator": "lead"}, "T-002", "gotcha", "docs"),  # F-003 unrelated
            ({"coordinator": "lead"}, "T-002", "fact", "lib"),  # F-004 route overlap: findings
            ({"coordinator": "lead"}, "T-002", "invariant", "lib/util.py"),  # F-005 route only: findings
            ({"coordinator": "lead"}, "T-002", "invariant", "docs/x.md"),  # F-006 unrelated
        ):
            self.call("note", task_id=task_id, kind=kind, paths=[path], text=f"Note on {path}", **actor)
        self.finish("T-001", "w1", coordinator="lead", error="invariants_unacknowledged")
        self.finish("T-001", "w1", coordinator="lead", preserved=["F-001"])
        brief = self.claim("w3", task_id="T-003", coordinator="lead")["brief"]
        self.assertEqual([entry["id"] for entry in brief["preserve"]], ["F-001"])
        self.assertEqual([entry["id"] for entry in brief["findings"]], ["F-005", "F-004", "F-002"])
        self.assertEqual(brief["findings"][0], {"id": "F-005", "kind": "invariant", "paths": ["lib/util.py"],
                                                "text": "Note on lib/util.py"})
        self.assertEqual((brief["skip"], brief["evidence_schema_hint"]), (["vendor"], "verify-only"))
        for number in range(16):
            self.call("note", coordinator="lead", task_id="T-002", kind="fact", paths=["src/core"], text=f"Fact {number}")
        self.call("note", coordinator="lead", task_id="T-002", kind="invariant", paths=["."], text="Never drop data")
        brief = self.claim("w3", coordinator="lead")["brief"]
        self.assertEqual([entry["id"] for entry in brief["findings"]], [f"F-{n:03d}" for n in range(22, 7, -1)])
        self.assertEqual([entry["id"] for entry in brief["preserve"]], ["F-001", "F-023"])

    def test_done_requires_acknowledging_overlapping_invariants(self):
        path = Path(self.init([task("T-001", files=["src/a.py"])])["path"])
        self.call("orchestrate", action="start", coordinator="lead")
        self.claim(coordinator="lead")
        # Another actor's invariant still gates completion; the worker's own invariants do not.
        self.call("note", coordinator="lead", task_id="T-001", kind="invariant", paths=["src"], text="src stays pure")
        self.call("note", worker="parent", task_id="T-001", kind="fact", paths=["src"], text="src has no deps")
        result = self.finish("T-001", "parent", error="invariants_unacknowledged")
        self.assertEqual(result["error"]["missing"], ["F-001"])
        for preserved in (["F-999"], "F-001", ["T-001"]):
            self.call("task-status", task_id="T-001", status="done", worker="parent", preserved=preserved,
                      evidence={"commands": [{"command": "true", "result": "Verified", "exit_code": 0}]},
                      error="invalid_request")
        self.call("task-status", task_id="T-001", status="blocked", worker="parent", reason="Waiting",
                  preserved=["F-001"], error="invalid_request")
        self.finish("T-001", "parent", preserved=["F-001", "F-002"])
        self.assertEqual(self.call("progress")["done"], 1)
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((CLI.parents[1] / "schema/plan.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(json.loads((path / "plan.json").read_text()))

    def test_task_without_declared_files_must_acknowledge_every_invariant(self):
        self.init([task("T-001", files=["src/a.py"]), task("T-002", files=[], depends=["T-001"])])
        self.claim()
        self.call("note", worker="parent", task_id="T-001", kind="invariant", paths=["src/a.py"], text="a stays pure")
        self.finish("T-001", "parent", preserved=["F-001"])
        brief = self.claim("second")["brief"]
        self.assertEqual([finding["id"] for finding in brief["preserve"]], ["F-001"])
        self.finish("T-002", "second", error="invariants_unacknowledged")
        self.finish("T-002", "second", preserved=["F-001"])

    def test_legacy_plan_without_findings_or_context_still_runs(self):
        path = Path(self.init([task("T-001", files=["a.txt"])])["path"])
        plan = json.loads((path / "plan.json").read_text())
        del plan["findings"]
        del plan["tasks"]["T-001"]["context"]
        (path / "plan.json").write_text(json.dumps(plan))
        brief = self.claim()["brief"]
        self.assertEqual((brief["route"], brief["findings"], brief["preserve"]), ([], [], []))
        self.assertEqual(self.call("note", worker="parent", task_id="T-001", kind="fact", paths=["a.txt"],
                                   text="Plain text file")["finding"]["id"], "F-001")
        self.finish("T-001", "parent")
        self.call("render")
        self.assertIn("F-001", (path / "findings.md").read_text())

    def test_render_writes_findings_view_linked_from_spec(self):
        path = Path(self.init([task("T-001", files=["src/a.py"])])["path"])
        self.assertIn("No findings recorded.", (path / "findings.md").read_text())
        self.claim()
        for kind in ("fact", "gotcha", "invariant", "decision"):
            self.call("note", worker="parent", task_id="T-001", kind=kind, paths=["src/a.py"], text=f"A {kind}")
        view = (path / "findings.md").read_text()
        order = [view.index(f"## {label}") for label in ("Invariants", "Gotchas", "Decisions", "Facts")]
        self.assertEqual(order, sorted(order))
        self.assertIn("- F-003 (T-001, parent) `src/a.py`: A invariant", view)
        self.assertIn("(findings.md)", (path / "spec.md").read_text())

    def test_complete_claims_inline_work_and_is_idempotent(self):
        first = task()
        first["checklist"].append({"id": "C-2", "text": "Run the suite"})
        self.init([first, task("T-002", depends=["T-001"])])
        early = self.call("complete", task_id="T-002", worker="w", evidence=VERIFIED, error="not_claimed")["error"]
        self.assertEqual((early["claimed_by"], early["status"]), (None, "pending"))
        self.assertIn("T-001", early["hint"])
        partial = self.call("complete", task_id="T-001", worker="w", checked=["C-1"], evidence=VERIFIED,
                            error="checklist_incomplete")
        self.assertEqual(partial["error"]["missing"], ["C-2"])
        self.assertEqual(self.call("progress")["in_progress"], [])
        self.call("complete", task_id="T-001", worker="w", checked=["C-9"], evidence=VERIFIED, error="not_found")
        done = self.call("complete", task_id="T-001", worker="w", checked="all", evidence=VERIFIED)
        self.assertEqual({key: done[key] for key in ("task_id", "status", "progress", "next_action")},
                         {"task_id": "T-001", "status": "done", "next_action": "dispatch",
                          "progress": {"phase": "ready", "done": 1, "total": 2}})
        state = Path(self.call("resume")["selected"]["path"]) / "plan.json"
        before = state.read_text()
        again = self.call("complete", task_id="T-001", worker="w", checked="all", evidence=VERIFIED)
        self.assertEqual(again["status"], "done")
        self.assertEqual(state.read_text(), before)
        self.call("complete", task_id="T-001", worker="w", evidence={"commands": [
            {"command": "other", "result": "Different", "exit_code": 0}]}, error="already_done")
        self.call("complete", task_id="T-001", worker="intruder", evidence=VERIFIED, error="not_claimed")
        self.assertValidState()

    def test_delegated_claim_generates_worker_and_ready_to_run_commands(self):
        api = task("T-001", files=["src/api.py"])
        api["verify"] = {"command": "python3 -m unittest tests.test_api", "timeout_seconds": 600}
        self.init([api])
        self.call("orchestrate", action="start", coordinator="lead")
        self.call("next", task_id="T-001", delegated=True, coordinator="lead", worker="T-001-w1", parallel=True)
        self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-001", worker="T-001-w1",
                  stopped=True, reason="Launch was never confirmed")
        retired = self.call("next", task_id="T-001", worker="T-001-w1", delegated=True, coordinator="lead",
                            error="retired_worker")["error"]
        self.assertIsNone(retired["claimed_by"])
        self.assertIn("Omit worker", retired["hint"])
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead")
        worker = claim["worker"]
        self.assertNotEqual(worker, "T-001-w1")
        replay = self.call("next", task_id="T-001", delegated=True, coordinator="lead")
        self.assertEqual(replay["worker"], worker)
        for hidden in ("retired_workers", "execution", "delegation", "context"):
            self.assertNotIn(hidden, claim["task"])
        brief = claim["brief"]
        self.assertEqual(brief["verify"], api["verify"])
        complete, note = brief["commands"]["complete"], brief["commands"]["note"]
        self.assertEqual({key: complete[key] for key in ("key", "task_id", "worker", "coordinator", "checked")},
                         {"key": "sample", "task_id": "T-001", "worker": worker, "coordinator": "lead",
                          "checked": "all"})
        self.assertIsNone(complete["integration"])
        self.assertEqual(complete["evidence"]["commands"][0]["command"], api["verify"]["command"])
        self.assertEqual({key: note[key] for key in ("key", "task_id", "worker", "paths")},
                         {"key": "sample", "task_id": "T-001", "worker": worker, "paths": ["src/api.py"]})
        self.call("complete", **{**complete, "integration": "Merged"}, error="invalid_evidence")
        self.call("complete", **fill(complete), error="invalid_request")
        stale = self.call("complete", **fill(complete, worker="T-001-w1", integration="Merged"),
                          error="not_claimed")["error"]
        self.assertEqual(stale["claimed_by"], worker)
        self.assertIn(worker, stale["hint"])
        self.call("note", **{**note, "kind": "fact", "text": "The API module is pure"})
        done = self.call("complete", **fill(complete, integration="Merged into the execution checkout"))
        self.assertEqual((done["status"], done["next_action"]), ("done", "complete"))
        self.assertValidState()

    def test_requeue_and_blocked_reasons_reach_the_retry_brief(self):
        self.init([task("T-001", files=[]), task("T-002", files=["src/b.py"])])
        self.call("orchestrate", action="start", coordinator="lead")
        self.claim("inline", task_id="T-002", coordinator="lead", parallel=True)
        blocked = self.call("task-status", task_id="T-002", worker="inline", status="blocked",
                            reason="Fixture server is down")
        self.assertEqual((blocked["status"], blocked["next_action"]), ("blocked", "dispatch"))
        self.assertEqual(blocked["blocked_ids"], ["T-002"])
        self.call("revise", task_id="T-002", reason="Use a local fixture")
        brief = self.claim("inline-2", task_id="T-002", coordinator="lead", parallel=True)["brief"]
        self.assertIn("Fixture server is down", brief["findings"][0]["text"])
        self.assertEqual(brief["findings"][0]["paths"], ["src/b.py"])
        self.call("complete", task_id="T-002", worker="inline-2", checked="all", evidence=VERIFIED)
        worker = self.call("next", task_id="T-001", delegated=True, coordinator="lead")["worker"]
        long_reason = "Suite hit the 900 s tool timeout\nwhile running the full suite. " + "x" * 400
        self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-001", worker=worker,
                  stopped=True, reason=long_reason)
        retry = self.call("next", task_id="T-001", delegated=True, coordinator="lead")["brief"]["findings"][0]
        self.assertEqual((retry["kind"], retry["paths"]), ("gotcha", ["."]))
        self.assertIn("Suite hit the 900 s tool timeout while running", retry["text"])
        self.assertLessEqual(len(retry["text"]), 300)
        self.assertValidState()

    def test_mutations_return_compact_results(self):
        self.init([task(f"T-{index:03}") for index in range(1, 30)])
        self.call("orchestrate", action="start", coordinator="lead")
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", parallel=True)
        worker = claim["worker"]
        checked = self.call("check", task_id="T-001", worker=worker, item_id="C-1")
        self.assertEqual(set(checked) - {"ok", "storage"},
                         {"task_id", "status", "remaining", "progress", "next_action", "next_request"})
        self.assertEqual(checked["remaining"], [])
        tracked = self.track(claim, "run-1")
        self.assertEqual((tracked["task_id"], tracked["next_action"], tracked["coordinator"]["id"]),
                         ("T-001", "dispatch", "lead"))
        self.assertNotIn("active", tracked)
        self.assertEqual(tracked["progress"], {"phase": "ready", "done": 0, "total": 29})
        noted = self.call("note", task_id="T-001", worker=worker, kind="fact", paths=["T-001.txt"],
                          text="Plain file")
        self.assertEqual((noted["finding"]["id"], noted["created"], noted["next_action"]), ("F-001", True, "dispatch"))
        for response in (checked, tracked, noted):
            self.assertLess(len(json.dumps(response)), 1200)

    def test_capabilities_route_the_implementer_and_launch_failures_fall_back(self):
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        sonnet = {"provider": "claudeAgent", "model": "claude-sonnet-5-5"}
        grok = {"provider": "cursor", "model": "grok-4.7"}
        auto = {"provider": "opencode", "model": "github-copilot/auto"}
        pickle = {"provider": "opencode", "model": "opencode/big-pickle"}
        self.models({"standard": {"primary": [grok, sol, sonnet], "fallback": [auto, pickle]}})
        entry = task()
        entry["delegation"] = {"context_percent": 45}
        self.init([entry, task("T-002", depends=["T-001"])])
        preview = self.call("delegate", task_id="T-001", role="implement", capabilities=REAL_CAPABILITIES)
        self.assertEqual(preview["roles"]["implement"]["candidates"], [
            {**sol, "effort": "medium", "pool": "primary", "native_option": {"id": "reasoningEffort", "value": "medium"}},
            {**sonnet, "effort": "medium", "pool": "primary", "native_option": {"id": "effort", "value": "medium"}},
            {**pickle, "effort": "medium", "pool": "fallback"},
        ])
        self.call("orchestrate", action="start", coordinator="lead")
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", capabilities=REAL_CAPABILITIES)
        route = claim["route"]
        self.assertEqual((route["provider"], route["model"], route["effort"], route["native_option"]),
                         ("codex", "gpt-6.2-sol", "medium", {"id": "reasoningEffort", "value": "medium"}))
        self.assertEqual(len(route["candidates"]), 3)
        failed = self.call("delegate", action="launch-failed", task_id="T-001", role="implement",
                           launch_id=claim["launch_id"], candidate=route, failure="quota", retry_after_seconds=3600)
        self.assertEqual((failed["route"]["model"], failed["route"]["native_option"]),
                         ("claude-sonnet-5-5", {"id": "effort", "value": "medium"}))
        failed = self.call("delegate", action="launch-failed", task_id="T-001", role="implement",
                           launch_id=failed["launch_id"], candidate=sonnet, failure="other")
        self.assertEqual((failed["route"]["model"], failed["route"]["native_option"]), ("opencode/big-pickle", None))
        exhausted = self.call("delegate", action="launch-failed", task_id="T-001", role="implement",
                              launch_id=failed["launch_id"], candidate=pickle, failure="rate_limit")
        self.assertIsNone(exhausted["route"])
        replay = self.call("next", task_id="T-001", delegated=True, coordinator="lead", capabilities=REAL_CAPABILITIES)
        self.assertEqual((replay["worker"], replay["route"], replay["dispatch"]), (claim["worker"], None, False))
        self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-001", worker=claim["worker"],
                  stopped=True, reason="Every route hit quota")
        no_route = self.call("next", task_id="T-001", delegated=True, coordinator="lead",
                             capabilities=REAL_CAPABILITIES, error="no_route")["error"]
        self.assertIn("inline", no_route["hint"])
        self.assertNotIn("template", no_route)
        self.assertNotIn("template", no_route["hint"])
        self.assertEqual(self.call("progress")["in_progress"], [])
        self.call("delegate", task_id="T-001", capabilities={"providers": "none"}, error="invalid_request")
        self.assertValidState()

    def test_progress_status_and_resume_name_the_next_action(self):
        self.assertEqual(self.init(hard=["public-contract"])["phase"], "requirements")
        self.assertEqual(self.call("progress")["next_action"], "approve_requirements")
        self.assertEqual(self.call("resume")["plans"][0]["state"], "awaiting_approval")
        self.assertIsNone(self.call("resume")["selected"])
        self.call("approve", phase="requirements")
        self.assertEqual(self.call("progress")["next_action"], "propose_design")
        self.call("revise", spec={"design": "Use the existing store"})
        self.assertEqual(self.call("orchestrate")["next_action"], "approve_design")
        self.call("approve", phase="design")
        self.assertEqual(self.call("progress")["next_action"], "add_tasks")
        self.assertEqual(self.call("revise", tasks=[task(), task("T-002")])["next_action"], "dispatch")
        self.claim("w1", task_id="T-001", parallel=True)
        self.call("task-status", task_id="T-001", worker="w1", status="blocked", reason="Needs a decision")
        self.claim("w2", task_id="T-002", parallel=True)
        status = self.call("orchestrate")
        self.assertEqual((status["next_action"], status["blocked_ids"]), ("revise_blocked", ["T-001"]))
        self.call("complete", task_id="T-002", worker="w2", checked="all", evidence=VERIFIED)
        self.assertEqual(self.call("resume")["plans"][0]["state"], "blocked")
        self.call("revise", task_id="T-001", reason="Decision recorded")
        self.call("complete", task_id="T-001", worker="w3", checked="all", evidence=VERIFIED)
        progress = self.call("progress")
        self.assertEqual((progress["phase"], progress["next_action"]), ("validation", "finalize"))
        self.assertEqual(self.call("orchestrate")["next_action"], "finalize")
        self.assertEqual(self.call("resume")["plans"][0]["state"], "awaiting_finalize")
        self.call("finalize", evidence=VERIFIED)
        self.assertEqual(self.call("progress")["next_action"], "complete")

    def test_exploration_next_action_follows_the_wave_protocol(self):
        self.init()
        self.assertEqual(self.call("progress")["next_action"], "explore")
        self.call("wave-open", hypothesis="The cache is stale", criterion="Reproduce once")
        for number in range(3):
            self.call("wave-probe", probe=f"Probe {number}")
        self.assertEqual(self.call("progress")["next_action"], "record_probes")
        for number in range(1, 4):
            self.call("wave-probe", probe_id=number, evidence="Stale entry seen")
        self.assertEqual(self.call("progress")["next_action"], "close_wave")
        self.call("wave-close", decision="keep", evidence="Reproduced")
        self.assertEqual(self.call("progress")["next_action"], "converge")

    def test_resume_selects_only_a_single_active_plan(self):
        self.init([task()])
        self.call("init", key="other", title="Other", signals={"hard": ["migration"]},
                  spec={"outcome": "Move data", "requirements": [REQ],
                        "acceptance": ["Given data, When moved, Then it persists"]})
        resume = self.call("resume")
        self.assertEqual({plan["key"]: plan["state"] for plan in resume["plans"]},
                         {"sample": "active", "other": "awaiting_approval"})
        self.assertEqual(resume["selected"]["key"], "sample")
        self.assertEqual(resume["plans"][0]["next_action"], "approve_requirements")
        state = Path(resume["selected"]["path"]) / "plan.json"
        document = json.loads(state.read_text())
        document["updated_at"] = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        state.write_text(json.dumps(document))
        resume = self.call("resume")
        self.assertEqual({plan["key"]: plan["state"] for plan in resume["plans"]},
                         {"sample": "stale", "other": "awaiting_approval"})
        self.assertIsNone(resume["selected"])

    def test_required_fields_and_command_catalog(self):
        self.init([task()])
        missing = self.call("check", task_id="T-001", error="invalid_request")["error"]
        self.assertEqual(missing["missing"], ["item_id", "worker"])
        unknown = self.call("progress", bogus=1, error="invalid_request")["error"]
        self.assertEqual(unknown["fields"], ["bogus"])
        self.assertIn("key", unknown["allowed"])
        self.assertEqual(self.call("init", signals={"trivial": True})["strategy"], "micro-plan")
        catalog = subprocess.run([sys.executable, str(CLI), "commands"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                 cwd=self.project, env=self.env, timeout=15).stdout
        self.assertLess(len(catalog.encode()), 4096)
        commands = json.loads(catalog)["commands"]
        helped = subprocess.run([sys.executable, str(CLI), "--help"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                cwd=self.project, env=self.env, timeout=15).stdout
        self.assertEqual(json.loads(helped)["commands"], commands)
        self.assertEqual(commands["complete"]["required"], ["evidence", "task_id", "worker"])
        for name, entry in commands.items():
            self.assertTrue(entry["purpose"], name)
            self.assertFalse(set(entry["required"]) & set(entry["optional"]), name)
        rows = [line for line in (CLI.parents[1] / "SKILL.md").read_text().splitlines()
                if line.startswith("| `")]
        self.assertGreaterEqual(len(rows), 8)
        for row in rows:
            name_cell, required_cell = row.split("|")[1:3]
            name = name_cell.strip().strip("`")
            self.assertIn(name, commands, row)
            required = sorted(cell.strip().strip("`") for cell in required_cell.split(",") if "`" in cell)
            self.assertEqual(required, commands[name]["required"], row)

    def test_fieldless_commands_ignore_an_open_stdin_pipe(self):
        self.init([task()])
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        self.addCleanup(os.close, reader)
        for command in ("commands", "resume"):
            proc = subprocess.run([sys.executable, str(CLI), command], stdin=reader, capture_output=True, text=True,
                                  cwd=self.project, env=self.env, timeout=5)
            self.assertTrue(json.loads(proc.stdout)["ok"], command)

    def test_promoted_plan_without_requirements_asks_for_them(self):
        self.call("init", key="sample", title="Explore", spec={"outcome": "Fix sync"}, tasks=[task()])
        self.claim()
        self.call("drift", task_id="T-001", worker="parent", reason="Schema must change", hard=["migration"])
        self.assertEqual(self.call("progress")["next_action"], "propose_requirements")
        self.assertEqual(self.call("resume")["plans"][0]["state"], "active")
        self.call("revise", spec={"requirements": [REQ], "acceptance": ["Given data, When synced, Then it persists"]})
        self.assertEqual(self.call("progress")["next_action"], "approve_requirements")

    def test_catalog_without_delegated_is_rejected(self):
        self.init([task()])
        error = self.call("next", task_id="T-001", worker="w", capabilities=REAL_CAPABILITIES,
                          error="invalid_request")["error"]
        self.assertIn("delegated", error["hint"])
        self.assertEqual(self.call("progress")["in_progress"], [])

    def test_revise_patches_context_and_verify_without_replacing_tasks(self):
        self.gated([task(), task("T-002")])
        self.claim("w1", task_id="T-001", parallel=True)
        context = {"route": [{"path": "src/a.py", "why": "Entry point"}], "skip": ["vendor"]}
        verify = {"command": "make test", "timeout_seconds": 1200}
        patched = self.call("revise", reason="Add routes", patch_tasks=[{"id": "T-001", "verify": verify},
                                                                         {"id": "T-002", "context": context}])
        self.assertEqual(patched["in_progress"], ["T-001"])
        brief = self.claim("w1")["brief"]
        self.assertEqual((brief["verify"], brief["commands"]["complete"]["evidence"]["commands"][0]["command"]),
                         (verify, "make test"))
        self.assertEqual(self.call("next", task_id="T-002", parallel=True)["brief"]["route"], context["route"])
        for bad in ([{"id": "T-009", "verify": verify}], [{"id": "T-002"}],
                    [{"id": "T-002", "verify": {**verify, "timeout_seconds": 3601}}],
                    [{"id": "T-002", "verify": {"command": "make test"}}], [{"id": "T-002", "title": "New"}]):
            self.call("revise", patch_tasks=bad, error="invalid_request")
        self.call("complete", task_id="T-001", worker="w1", checked="all", evidence=VERIFIED)
        self.call("complete", task_id="T-002", worker="w2", checked="all", evidence=VERIFIED)
        self.call("revise", patch_tasks=[{"id": "T-002", "verify": verify}], error="invalid_request")
        self.assertEqual(self.call("progress")["phase"], "validation")
        self.call("revise", tasks=[{**task("T-003"), "verify": {"command": "x", "timeout_seconds": 0}}],
                  reason="Acceptance failed", error="invalid_request")
        self.assertValidState()

    def test_large_plans_warn_without_blocking(self):
        self.assertNotIn("warnings", self.init([task(f"T-{index:03}") for index in range(1, 21)]))
        revised = self.call("revise", tasks=[task("T-021")])
        self.assertIn("21 pending tasks", revised["warnings"][0])
        self.call("init", key="explore", title="Explore", spec={"outcome": "Find the cause"})
        converged = self.call("converge", key="explore", evidence="Found",
                              tasks=[task(f"T-{index:03}") for index in range(1, 23)])
        self.assertIn("22 pending tasks", converged["warnings"][0])

    def test_shortest_path_end_to_end(self):
        alpha_1 = {"provider": "alpha", "model": "alpha-1"}
        alpha_2 = {"provider": "alpha", "model": "alpha-2"}
        beta = {"provider": "beta", "model": "beta-1"}
        self.models({"fast": {"primary": [alpha_1, alpha_2], "fallback": [beta]}})
        capabilities = {"providers": [
            {"providerInstanceId": "alpha", "canRunChildTask": True, "models": [
                {"id": "alpha-1", "options": [{"id": "effort", "values": ["low", "medium", "high"]}]},
                {"id": "alpha-2", "options": [{"id": "thought_level", "values": ["low", "high"]}]}]},
            {"providerInstanceId": "beta", "canRunChildTask": False, "models": [
                {"id": "beta-1", "options": [{"id": "effort", "values": ["low"]}]}]},
        ]}
        work = task("T-001", files=["src/a.py"])
        work["verify"] = {"command": "python3 -m unittest", "timeout_seconds": 900}
        self.gated([work])
        self.call("orchestrate", action="start", coordinator="lead")
        self.assertEqual(self.call("orchestrate")["runnable"], ["T-001"])
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", capabilities=capabilities)
        self.assertEqual((claim["route"]["model"], claim["route"]["native_option"]),
                         ("alpha-1", {"id": "effort", "value": "low"}))
        failed = self.call("delegate", action="launch-failed", task_id="T-001", role="implement",
                           launch_id=claim["launch_id"], candidate=claim["route"], failure="quota")
        fallback = failed["route"]
        self.assertEqual((fallback["model"], fallback["native_option"]), ("alpha-2", {"id": "thought_level", "value": "low"}))
        self.track({**claim, "launch_id": failed["launch_id"]}, "run-1")
        requeued = self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-001",
                             worker=claim["worker"], run_id="run-1", stopped=True, reason="Worker died at the suite timeout")
        self.assertEqual(requeued["next_action"], "dispatch")
        retry = self.call("next", task_id="T-001", delegated=True, coordinator="lead", capabilities=capabilities)
        self.assertEqual(retry["route"]["model"], "alpha-2")
        self.assertNotEqual(retry["worker"], claim["worker"])
        self.assertIn("Worker died at the suite timeout", retry["brief"]["findings"][0]["text"])
        done = self.call("complete", **fill(retry["brief"]["commands"]["complete"], integration="Merged"))
        self.assertEqual(done["next_action"], "finalize")
        self.assertEqual(self.call("finalize", coordinator="lead", evidence=VERIFIED)["next_action"], "complete")
        self.assertValidState()

    # Each test below replays a request that failed in a docs-only dogfood run.

    def test_unknown_fields_and_values_list_what_is_allowed(self):
        unit = self.call("classify", unit={"deterministic": True, "observable": True}, error="invalid_request")["error"]
        self.assertEqual((unit["fields"], unit["allowed"]),
                         (["deterministic", "observable"], ["deterministic_change", "disposable_spike", "model_output"]))
        self.assertEqual(self.call("classify", unit={"deterministic_change": True})["discipline"], "TDD")
        signals = self.call("classify", signals={"medium": []}, error="invalid_request")["error"]
        self.assertEqual(signals["allowed"], ["hard", "soft", "trivial"])
        bad = self.call("init", key="sample", title="Plan", spec={"outcome": "Ship"},
                        tasks=[{**task(), "description": "Extra"}], error="invalid_request")["error"]
        self.assertEqual(bad["fields"], ["description"])
        self.assertIn("checklist", bad["allowed"])
        self.assertIn("init", self.call("bogus", error="invalid_request")["error"]["allowed"])

    def test_discipline_names_ignore_case(self):
        self.assertEqual(self.call("protocol", discipline="tdd")["discipline"], "TDD")
        self.assertEqual(self.call("protocol", discipline="Verify-Only")["discipline"], "verify-only")
        self.assertEqual(self.call("protocol", discipline="bdd", error="invalid_request")["error"]["allowed"],
                         ["EDD", "TDD", "verify-only"])
        self.init([task(discipline="tdd")])
        self.assertEqual(self.claim()["task"]["discipline"], "TDD")
        self.assertValidState()

    def test_checklist_accepts_plain_strings(self):
        self.init([{**task(), "checklist": ["Write the test", "Make it pass"]}])
        self.assertEqual(self.claim()["task"]["checklist"], [
            {"id": "C-1", "text": "Write the test", "checked": False},
            {"id": "C-2", "text": "Make it pass", "checked": False}])
        self.call("complete", task_id="T-001", worker="parent", checked=["C-1", "C-2"], evidence=VERIFIED)
        self.assertValidState()

    def test_ears_checks_the_subject_and_the_response_separately(self):
        from qp.ears import EARS_PATTERN, ears
        from qp.store import PlanError
        # Rows from the third adversarial review and earlier rounds: (accepted, requirement).
        table = [
            (True, "The parser shall reject empty input."),
            (True, "When a balance is zero, div(a, b) shall raise ZeroDivisionError."),
            (True, "If the manifest is missing, then the loader shall return an empty plan."),
            (True, "When a token expires, el módulo de autenticación shall reject the request."),
            (True, "La aplicación de pagos shall reject duplicate transfers."),
            (True, 'The parser shall flag "TODO" comments.'),
            (True, "The parser shall return the value of the TODO marker when present."),
            (True, 'When the caller passes "if", the lexer shall return IF.'),
            (True, "Where the user opts in, when a session expires, the service shall record the logout."),
            (True, "El sistema de gestión shall\tstore the request."),
            (True, "The app shall add a todo item."),
            (True, 'The linter shall report "TODO".'),
            (True, "The loader shall call __init__ once."),
            (False, "??? shall reject empty input."),
            (False, "When ?, the parser shall return an error."),
            (False, "The parser shall ___ ."),
            (False, "The parser shall return .."),
            (False, "The parser shall TBD."),
            (False, "The parser shall tbd."),
            (False, "The parser shall <response>."),
            (False, 'The parser shall "TODO.'),
            (False, 'The linter shall report "TODO.'),
            (False, "The parser shall . The app shall ."),
            (False, "TODO shall be discussed."),
            (False, "The linter shall flag TODO."),
            (False, "The system shall x."),
        ]
        for expected, requirement in table:
            with self.subTest(requirement=requirement):
                try:
                    accepted = bool(ears(requirement))
                except PlanError:
                    accepted = False
                self.assertEqual(accepted, expected)
        # The schema states the same rule as one pattern string.
        pattern = json.loads(doc_text("schema/plan.schema.json"))["$defs"]["ears"]["pattern"]
        self.assertEqual(pattern, f"^(?:{EARS_PATTERN})$")

    def test_ears_accepts_any_subject_and_rejections_show_the_patterns(self):
        accepted = [DIVIDE_REQ, "div(a, b) shall return a divided by b.", "While offline, when a write fails, the client shall queue it."]
        self.call("init", key="sample", title="Divide", spec={"outcome": "Divide", "requirements": accepted},
                  tasks=[{**task(), "requirements": accepted}])
        self.assertValidState()
        for bad in ("Divide two numbers.", "When b is 0 div shall raise.", "The system must persist changes.",
                    "1 shall .", "TODO shall be discussed.", "When data arrives, then the system shall .",
                    "The system shall TBD.", "<subject> shall <response>.", "The linter shall flag TODO."):
            error = self.call("init", key="other", title="Bad", spec={"outcome": "Ship", "requirements": [bad]},
                              error="invalid_request")["error"]
            self.assertEqual(error["value"], bad)
        self.assertEqual(len(error["patterns"]), 5)
        self.assertIn("placeholder", error["hint"])
        quoted = 'The linter shall flag "TODO" comments.'
        self.call("init", key="quoted", title="Quoted", spec={"outcome": "Lint", "requirements": [quoted]})
        examples = [entry["example"] for entry in error["patterns"]]
        self.call("init", key="examples", title="Examples", spec={"outcome": "Ship", "requirements": examples})
        self.assertValidState("examples")

    def test_no_route_names_the_inline_request_and_a_models_template(self):
        self.init([task(), task("T-002"), task("T-003")])
        self.call("orchestrate", action="start", coordinator="lead")
        self.assertEqual(self.call("orchestrate")["models_json"], "missing")
        request = {"delegated": True, "coordinator": "lead", "parallel": True, "capabilities": REAL_CAPABILITIES}
        # Without models.json, delegation routes on defaults derived from capabilities and says so.
        default = self.call("next", task_id="T-001", **request)
        self.assertEqual((default["route"]["provider"], default["route"]["model"]), ("codex", "gpt-6.2-sol"))
        self.assertEqual([candidate["provider"] for candidate in default["route"]["candidates"]],
                         ["codex", "claudeAgent"])
        self.assertEqual(default["model_policy"], "defaults")
        self.assertIn("defaults", default["model_policy_note"])
        models = self.home / ".config/quantum-planning/models.json"
        models.parent.mkdir(parents=True)
        models.write_text(json.dumps({"version": 1, "tiers": {"fast": {"primary": "codex"}}}))
        error = self.call("next", task_id="T-002", **request, error="no_route")["error"]
        worker = error["request"]["worker"]
        self.assertEqual(error["request"], {"key": "sample", "task_id": "T-002", "worker": worker,
                                            "coordinator": "lead", "parallel": True, "storage": "persistent"})
        self.assertIn("inline", error["hint"])
        self.assertEqual(Path(error["models_path"]), models)
        self.assertIn("template", error["hint"])
        # The suggested map routes like the defaults, fallback included.
        self.assertEqual(error["template"]["tiers"]["fast"], {
            "primary": [{"provider": "codex", "model": "gpt-6.2-sol"}],
            "fallback": [{"provider": "claudeAgent", "model": "claude-sonnet-5-5"}]})
        self.assertEqual(self.call("next", **error["request"])["worker"], worker)
        models.write_text(json.dumps(error["template"]))
        self.assertEqual(self.call("orchestrate")["models_json"], "valid")
        routed = self.call("next", task_id="T-003", **request)
        self.assertEqual((routed["route"]["provider"], routed["route"]["model"]), ("codex", "gpt-6.2-sol"))
        self.assertEqual(routed["model_policy"], "models.json")
        self.assertNotIn("model_policy_note", routed)
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        jsonschema.Draft202012Validator(json.loads(doc_text("schema/models.schema.json"))).validate(error["template"])

    def test_model_map_without_version_routes_and_a_bad_shape_explains_the_fix(self):
        self.init([task()])
        self.call("orchestrate", action="start", coordinator="lead")
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        request = {"task_id": "T-001", "delegated": True, "coordinator": "lead", "capabilities": REAL_CAPABILITIES}
        models = self.home / ".config/quantum-planning/models.json"
        models.parent.mkdir(parents=True)
        models.write_text(json.dumps({"fast": {"primary": [sol]}}))
        self.assertEqual(self.call("orchestrate")["models_json"], "invalid")
        error = self.call("next", **request, error="no_route")["error"]
        self.assertIn("Cannot load model map", error["reason"])
        self.assertEqual((error["fields"], error["allowed"]), (["fast"], ["allow_catalog_fallback", "tiers", "version"]))
        self.assertEqual(error["template"]["version"], 1)
        delegate = self.call("delegate", task_id="T-001", capabilities=REAL_CAPABILITIES)
        self.assertEqual((delegate["delegation_fallback"], delegate["allowed"]), ("inline", ["allow_catalog_fallback", "tiers", "version"]))
        self.assertIn("template", delegate)
        models.write_text(json.dumps({"tiers": {"fast": {"primary": [sol]}}}))
        self.assertEqual(self.call("next", **request)["route"]["model"], sol["model"])

    def test_missing_coordinator_error_names_the_field_to_add(self):
        self.init([task()])
        self.call("orchestrate", action="start", coordinator="lead")
        request = {"task_id": "T-001", "worker": "inline"}
        error = self.call("next", **request, error="not_coordinator")["error"]
        self.assertEqual(error["coordinator"], "lead")
        self.assertIn('"coordinator": "lead"', error["hint"])
        wrong = self.call("next", **request, coordinator="other", error="not_coordinator")["error"]
        self.assertIn("takeover", wrong["hint"])
        self.assertEqual(self.call("next", **request, coordinator=error["coordinator"])["worker"], "inline")

    def test_own_invariant_needs_preserved_and_its_note_returns_the_refreshed_complete(self):
        self.init([task("T-001", files=["src/a.py"]), task("T-002", files=["src/a.py"], depends=["T-001"])])
        self.call("orchestrate", action="start", coordinator="lead")
        commands = self.call("next", task_id="T-001", worker="w1", coordinator="lead")["brief"]["commands"]
        fact = self.call("note", **{**commands["note"], "kind": "fact", "text": "a.py has no imports"})
        self.assertNotIn("commands", fact)
        noted = self.call("note", **{**commands["note"], "kind": "invariant", "text": "a.py stays pure"})
        # The worker may have broken its own invariant since, so recording it never confirms it.
        self.assertEqual(self.call("complete", **fill(commands["complete"]),
                                   error="invariants_unacknowledged")["error"]["missing"], ["F-002"])
        refreshed = noted["commands"]["complete"]
        self.assertEqual((refreshed["preserved"], refreshed["storage"]), (["F-002"], "persistent"))
        self.assertIn("F-002", noted["hint"])
        replay = self.call("next", task_id="T-001", worker="w1", coordinator="lead")["brief"]["commands"]["complete"]
        self.assertEqual(replay, refreshed)
        # A coordinator note attributed to the worker's ID is not the worker's confirmation either.
        lead = self.call("note", coordinator="lead", worker="w1", task_id="T-001", kind="invariant", paths=["src"],
                         text="src stays typed")
        self.call("complete", **fill(refreshed), error="invariants_unacknowledged")
        self.assertEqual(lead["commands"]["complete"]["preserved"], ["F-002", "F-003"])
        self.assertEqual(self.call("complete", **fill(lead["commands"]["complete"]))["status"], "done")
        later = self.call("next", task_id="T-002", worker="w2", coordinator="lead")["brief"]
        self.assertEqual([entry["id"] for entry in later["preserve"]], ["F-002", "F-003"])
        self.call("complete", **{**fill(later["commands"]["complete"]), "preserved": []},
                  error="invariants_unacknowledged")
        pending = self.call("note", coordinator="lead", task_id="T-002", kind="invariant", paths=["docs"],
                            text="docs stay English")
        self.assertNotIn("commands", pending)
        self.assertValidState()

    def test_skill_md_init_example_runs_verbatim(self):
        example = re.search(r"plan\.py init --json '(.*?)'", doc_text("SKILL.md"), re.S)
        self.assertIsNotNone(example, "SKILL.md needs a copy-pasteable init example")
        data = json.loads(example.group(1))
        created = self.call("init", **data)
        self.assertEqual(created["phase"], "ready")
        claim = self.call("next", key=data["key"], worker="w1")
        spec = data["tasks"][0]
        self.assertEqual((claim["brief"]["route"], claim["brief"]["verify"]), (spec["context"]["route"], spec["verify"]))
        evidence = {"test": "test_zero_divisor", "command": spec["verify"]["command"],
                    "red": {"exit_code": 1, "result": "ZeroDivisionError was not raised"},
                    "green": {"exit_code": 0, "result": "OK"}}
        done = self.call("complete", **fill(claim["brief"]["commands"]["complete"], evidence))
        self.assertEqual(done["next_action"], "complete")
        self.assertValidState(data["key"])

    def test_delegation_md_models_json_is_valid_and_routes(self):
        blocks = [block for block in re.findall(r"```json\n(.*?)```", doc_text("references/delegation.md"), re.S)
                  if '"tiers"' in block]
        self.assertEqual(len(blocks), 1, "delegation.md needs one full models.json example")
        document = json.loads(blocks[0])
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        jsonschema.Draft202012Validator(json.loads(doc_text("schema/models.schema.json"))).validate(document)
        self.models(document["tiers"])
        self.init([task()])
        self.call("orchestrate", action="start", coordinator="lead")
        route = self.call("next", task_id="T-001", delegated=True, coordinator="lead",
                          capabilities=REAL_CAPABILITIES)["route"]
        self.assertEqual(route["model"], document["tiers"]["fast"]["primary"][0]["model"])


    # Regression tests for the adversarial review r1 of the coordinator guidance (findings P1-1 to Minor-7).

    def test_replayed_delegated_next_returns_the_stored_route_and_never_redispatches(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}, {"provider": "q", "model": "m2"}]}})
        self.init([task(), task("T-002")])
        self.call("orchestrate", action="start", coordinator="lead")
        both = {"providers": [capability("p", "m1"), capability("q", "m2")]}
        only_q = {"providers": [capability("q", "m2")]}
        request = {"task_id": "T-001", "delegated": True, "coordinator": "lead", "parallel": True}
        first = self.call("next", **request, capabilities=both)
        self.assertEqual((first["dispatch"], first["route"]["model"]), (True, "m1"))
        replay = self.call("next", **request, capabilities=only_q)
        self.assertEqual((replay["worker"], replay["route"], replay["launch_id"], replay["dispatch"]),
                         (first["worker"], first["route"], first["launch_id"], True))
        self.track(first, "run-1")
        tracked = self.call("next", **request, capabilities=only_q)
        self.assertEqual((tracked["worker"], tracked["route"], tracked["dispatch"]), (first["worker"], None, False))
        self.assertIn("run-1", tracked["dispatch_reason"])
        self.assertNotIn("launch_id", tracked)
        self.call("next", task_id="T-002", worker="one", coordinator="lead", parallel=True)
        inline = self.call("next", task_id="T-002", worker="one", delegated=True, coordinator="lead", parallel=True,
                           capabilities=both)
        self.assertEqual((inline["route"], inline["dispatch"]), (None, False))
        self.assertIn("inline", inline["dispatch_reason"])
        self.assertEqual(self.call("progress")["in_progress"], ["T-001", "T-002"])
        self.call("init", key="bare", title="Bare", spec={"outcome": "Save changes"}, tasks=[task()])
        self.call("orchestrate", key="bare", action="start", coordinator="lead")
        # A launch without a route names no model to start, so a claim without the catalog is refused (review-r7 P2-7).
        bare = self.call("next", key="bare", **request, without_catalog=True, error="invalid_request")["error"]
        self.assertEqual((bare["field"], bare["next_request"]["request"]["capabilities"]), ("capabilities", None))
        self.assertEqual(self.call("progress", key="bare")["in_progress"], [])
        routed = self.call("next", key="bare", **request, capabilities=both)
        self.assertTrue(routed["dispatch"])
        self.assertIsNotNone(routed["route"])
        self.assertValidState()

    def test_generated_attempt_ids_are_unique_across_plans_and_never_reused(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}],
                              "fallback": [{"provider": "q", "model": "m2"}]}})
        both = {"providers": [capability("p", "m1"), capability("q", "m2")]}
        for key in ("alpha", "beta"):
            self.call("init", key=key, title=key, spec={"outcome": "Save changes"}, tasks=[task(), task("T-002")])
            self.call("orchestrate", key=key, action="start", coordinator="lead")
        claims = {key: self.call("next", key=key, task_id="T-001", delegated=True, coordinator="lead",
                                 parallel=True, capabilities=both) for key in ("alpha", "beta")}
        self.assertNotEqual(claims["alpha"]["worker"], claims["beta"]["worker"])
        self.assertNotEqual(claims["alpha"]["launch_id"], claims["beta"]["launch_id"])
        first = claims["alpha"]["worker"]
        self.call("orchestrate", key="alpha", action="requeue", coordinator="lead", task_id="T-001", worker=first,
                  stopped=True, reason="Launch never confirmed")
        retry = self.call("next", key="alpha", task_id="T-001", delegated=True, coordinator="lead", parallel=True)
        self.assertNotEqual(retry["worker"], first)
        self.call("orchestrate", key="alpha", action="requeue", coordinator="lead", task_id="T-001",
                  worker=retry["worker"], stopped=True, reason="Run it inline")
        # A manual ID shaped like another task's attempt must not capture that task's generated ID.
        self.call("next", key="alpha", task_id="T-001", worker="T-002-w1", coordinator="lead", parallel=True)
        second = self.call("next", key="alpha", task_id="T-002", delegated=True, coordinator="lead", parallel=True,
                           capabilities=both)
        self.assertNotIn(second["worker"], {"T-002-w1", first, retry["worker"]})
        failed = self.call("delegate", key="alpha", action="launch-failed", task_id="T-002",
                           launch_id=second["launch_id"], candidate=second["route"], failure="other")
        self.assertEqual((failed["dispatch"], failed["route"]["model"]), (True, "m2"))
        self.assertNotEqual(failed["launch_id"], second["launch_id"])
        replay = self.call("next", key="alpha", task_id="T-002", delegated=True, coordinator="lead", parallel=True)
        self.assertEqual((replay["route"], replay["launch_id"]), (failed["route"], failed["launch_id"]))
        exhausted = self.call("delegate", key="alpha", action="launch-failed", task_id="T-002",
                              launch_id=failed["launch_id"], candidate=failed["route"], failure="other")
        self.assertEqual((exhausted["route"], exhausted["dispatch"]), (None, False))
        self.assertIn("requeue", exhausted["dispatch_reason"])
        self.assertValidState("alpha")

    def test_runtime_catalog_keeps_disabled_providers_off_and_prefers_t3_options(self):
        grok = {"provider": "cursor", "model": "grok-4.7"}
        pickle = {"provider": "opencode", "model": "opencode/big-pickle"}
        sonnet = {"provider": "claudeAgent", "model": "claude-sonnet-5-5"}
        auto = {"provider": "opencode", "model": "github-copilot/auto"}
        self.models({"standard": {"primary": [grok, auto, pickle, sonnet]}})
        entry = task()
        entry["delegation"] = {"context_percent": 45}
        self.init([entry])
        self.call("orchestrate", action="start", coordinator="lead")
        # A supplement can add models T3 omits, but never revive a provider T3 disabled or override T3's options.
        supplement = [{**grok, "efforts": ["medium"], "option": "reasoning_effort"},
                      {**auto, "efforts": ["medium"], "option": "variant"},
                      {**pickle, "efforts": ["low"], "option": "wrong"},
                      {**sonnet, "efforts": ["medium"], "option": "wrong"}]
        preview = self.call("delegate", task_id="T-001", role="implement", capabilities=REAL_CAPABILITIES,
                            available=supplement)["roles"]["implement"]["candidates"]
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", capabilities=REAL_CAPABILITIES,
                          available=supplement)["route"]["candidates"]
        expected = [{**pickle, "effort": "medium", "pool": "primary"},
                    {**sonnet, "effort": "medium", "pool": "primary", "native_option": {"id": "effort", "value": "medium"}}]
        self.assertEqual((preview, claim), (expected, expected))

    def test_every_next_action_names_a_request_the_cli_accepts_during_exploration(self):
        self.init()
        self.assertEqual(self.guide(), "explore")
        self.step("wave-open", hypothesis="The cache is stale", criterion="Reproduce once")
        self.assertEqual(self.guide(), "explore")
        for number in range(3):
            self.step("wave-probe", probe=f"Probe {number}")
        self.assertEqual(self.guide(), "record_probes")
        for number in range(1, 4):
            self.step("wave-probe", probe_id=number, evidence="Nothing stale")
        self.assertEqual(self.guide(), "close_wave")
        self.step("wave-close", decision="kill", evidence="Cache is fresh")
        self.assertEqual(self.guide(), "explore")
        self.step("wave-open", hypothesis="The queue drops writes", criterion="Lose one write")
        self.step("wave-probe", probe="Replay the queue")
        self.age_wave()
        self.assertEqual(self.guide(), "record_probes")
        self.step("wave-probe", probe_id=1, evidence="Interrupted at the time budget")
        self.assertEqual(self.guide(), "close_wave")
        self.step("wave-close", decision="pivot", evidence="Writes survive")
        self.step("wave-open", hypothesis="The client retries twice", criterion="See two requests")
        self.age_wave()
        self.assertEqual(self.guide(), "close_wave")
        self.step("wave-close", decision="kill", evidence="One request")
        self.assertEqual(self.guide(), "escalate")
        self.follow(self.step("progress"))
        self.assertEqual(self.guide(), "approve_requirements")

    def test_every_next_action_names_a_request_the_cli_accepts_during_execution(self):
        self.init()
        self.step("wave-open", hypothesis="Saving drops a field", criterion="Lose the field once")
        self.step("wave-close", decision="keep", evidence="Field lost on save")
        self.assertEqual(self.guide(), "converge")
        self.step("converge", evidence="Root cause known", tasks=[task(), task("T-002")])
        self.assertEqual(self.guide(), "dispatch")
        self.step("orchestrate", action="start", coordinator="lead")
        self.step_claim("w1", task_id="T-001", coordinator="lead", parallel=True)
        self.step_claim("w2", task_id="T-002", coordinator="lead", parallel=True)
        # Inline claims are the coordinator's own work; progress names the step orchestrate names.
        self.assertEqual(self.guide(), "resume_inline")
        self.step("task-status", task_id="T-002", worker="w2", status="blocked", reason="Fixture missing")
        self.assertEqual(self.guide(), "revise_blocked")
        self.step("revise", task_id="T-002", reason="Fixture added")
        self.step_claim("w3", task_id="T-002", coordinator="lead", parallel=True)
        self.step("drift", task_id="T-002", worker="w3", reason="Field must be optional")
        # A drift sent without its change names the drift that carries one, which running claims never block.
        self.assertEqual(self.guide(), "revise_spec")
        self.follow(self.step("progress"))
        self.assertEqual(self.guide(), "dispatch")
        self.step("complete", task_id="T-001", worker="w1", coordinator="lead", checked="all", evidence=VERIFIED)
        self.assertEqual(self.guide(), "dispatch")

    def test_every_next_action_names_a_request_the_cli_accepts_through_gates_and_drift(self):
        self.init(hard=["public-contract"])
        self.assertEqual(self.guide(), "approve_requirements")
        self.step("approve", phase="requirements")
        self.assertEqual(self.guide(), "propose_design")
        self.step("revise", spec={"design": "Use the existing store"})
        self.assertEqual(self.guide(), "approve_design")
        self.step("approve", phase="design")
        self.assertEqual(self.guide(), "add_tasks")
        self.step("revise", tasks=[task(), task("T-002")])
        self.step("orchestrate", action="start", coordinator="lead")
        self.step_claim("w1", task_id="T-001", coordinator="lead", parallel=True)
        self.step_claim("w2", task_id="T-002", coordinator="lead", parallel=True)
        self.step("drift", task_id="T-002", worker="w2", reason="Needs a migration", hard=["migration"])
        # The approval waits for the running claim to settle: the precedence orchestrate reports and approve enforces.
        self.assertEqual(self.guide(), "reconcile_phase")
        self.assertEqual(self.call("approve", phase="requirements", error="wrong_phase")["error"]["next_action"],
                         "reconcile_phase")
        self.step("complete", task_id="T-001", worker="w1", coordinator="lead", checked="all", evidence=VERIFIED)
        # A hard drift of approved requirements owes changed requirements before their approval.
        self.assertEqual(self.guide(), "propose_requirements")
        self.call("approve", phase="requirements", error="wrong_phase")
        self.call("revise", spec={"design": "Migrate in place"}, error="wrong_phase")
        self.step("revise", spec={"requirements": [REQ, "When a record migrates, the system shall keep its data."]})
        self.assertEqual(self.guide(), "approve_requirements")
        self.step("approve", phase="requirements")
        self.assertEqual(self.guide(), "propose_design")
        # A spec revision counts for every open drift, so the design needs no task_id.
        self.step("revise", spec={"design": "Migrate in place"})
        self.step("approve", phase="design")
        self.assertEqual(self.guide(), "approve_drift")
        self.step("approve", phase="drift", task_id="T-002")
        self.assertEqual(self.guide(), "dispatch")
        self.step_claim("w3", task_id="T-002", coordinator="lead", parallel=True)
        # The drift reopened T-002 at revision 2; its evidence names that revision.
        self.step("complete", task_id="T-002", worker="w3", coordinator="lead", checked="all",
                  evidence={**VERIFIED, "revision": 2})
        # T-001 was done before the drift's owed revise changed the approved requirements (review-r9 P1).
        self.assertEqual(self.guide(), "check_dependents")
        self.step("revise", acknowledge=["T-001"], reason="T-001 holds under the migration requirement")
        self.assertEqual(self.guide(), "finalize")
        self.follow(self.step("progress"))
        self.assertEqual(self.guide(), "complete")

    def test_every_orchestrate_action_names_a_request_the_cli_accepts(self):
        self.init([task("T-001"), task("T-002")])
        self.step("orchestrate", action="start", coordinator="lead")
        delegated = self.step("next", task_id="T-001", delegated=True, coordinator="lead", parallel=True)
        self.assertEqual(self.guide("orchestrate"), "dispatch")
        inline = self.step_claim("inline", task_id="T-002", coordinator="lead", parallel=True)
        # A claim names the coordinator's next step: track the pending launch, not an empty wait.
        self.assertEqual(inline["next_action"], "track_launch")
        self.assertEqual(self.guide("orchestrate"), "track_launch")
        self.step("orchestrate", action="track", coordinator="lead", task_id="T-001", worker=delegated["worker"],
                  launch_id=delegated["launch_id"], run_id="run-1")
        self.assertEqual(self.guide("orchestrate"), "resume_inline")
        self.step("complete", task_id="T-002", worker="inline", coordinator="lead", checked="all", evidence=VERIFIED)
        self.assertEqual(self.guide("orchestrate"), "await_event")
        status = self.call("orchestrate")
        self.assertEqual((status["next_action"], status["next_request"]), ("await_event", None))
        self.age_claim("T-001")
        self.assertEqual(self.guide("orchestrate"), "recover_overdue")
        self.step("orchestrate", action="takeover", coordinator="next-lead", previous="lead", stopped=True,
                  reason="Lead stopped")
        self.assertEqual(self.guide("orchestrate"), "reconcile_takeover")
        self.step("orchestrate", action="requeue", coordinator="next-lead", task_id="T-001",
                  worker=delegated["worker"], run_id="run-1", stopped=True, reason="Previous lead's run")
        retry = self.step("next", task_id="T-001", delegated=True, coordinator="next-lead", parallel=True)
        self.step("orchestrate", action="track", coordinator="next-lead", task_id="T-001", worker=retry["worker"],
                  launch_id=retry["launch_id"], run_id="run-2")
        self.step("orchestrate", action="cancel-requested", coordinator="next-lead", task_id="T-001",
                  worker=retry["worker"], run_id="run-2")
        self.assertEqual(self.guide("orchestrate"), "cancellation_pending")

    def test_a_claim_stored_without_execution_or_coordinator_resumes_inline(self):
        path = Path(self.init([task("T-001"), task("T-002", depends=["T-001"])])["path"]) / "plan.json"
        document = json.loads(path.read_text())
        document["tasks"]["T-001"].update(status="in_progress", worker="old")
        document.pop("orchestration", None)
        path.write_text(json.dumps(document))
        status = self.call("orchestrate")
        self.assertEqual((status["next_action"], status["next_request"]["request"]["worker"]), ("resume_inline", "old"))
        self.assertGuidanceAccepted(status)
        noted = self.call("note", task_id="T-001", worker="old", kind="fact", paths=["T-001.txt"], text="Old claim")
        self.assertTrue(noted["created"])
        # The claim's worker registered as the implicit coordinator, as a claim does now, and finishes its work.
        self.finish("T-001", "old")

    def test_resume_and_orchestrate_agree_on_an_implicit_inline_coordinator(self):
        """dogfood-r9: with an implicit coordinator the next claim needs no orchestrate start, and without one
        nothing reports a coordinator."""
        self.init([task("T-001"), task("T-002")])
        fresh = [self.call("resume")["plans"][0], self.call("orchestrate"), self.call("progress")]
        self.assertEqual({entry["next_request"]["request"].get("action") for entry in fresh}, {"start"}, fresh)
        self.assertNotIn("coordinator", fresh[0])
        self.assertIsNone(fresh[1]["coordinator"])
        self.claim("w1", task_id="T-001")
        views = [self.call("resume")["plans"][0], self.call("orchestrate"), self.call("progress")]
        for view in views:
            self.assertEqual((view["next_action"], view["next_request"]["command"]), ("dispatch", "next"), view)
            self.assertEqual(view["next_request"]["request"]["task_id"], "T-002", view)
            self.assertNotIn("coordinator", view["next_request"]["request"], view)
        self.assertEqual(self.guide(), "dispatch")

    def test_guided_actions_are_documented(self):
        # The next_action table rows and the recovery bullets name every action the CLI can return.
        heads = [line.split("|")[1] for line in doc_text("references/execute.md").splitlines() if line.startswith("| `")]
        heads += re.findall(r"^- (`.*?):", doc_text("references/execute.md"), re.M)
        documented = {name for head in heads for name in re.findall(r"`([a-z_]+)`", head)}
        self.assertEqual(set(GUIDED) - documented, set())

    def test_brief_and_guidance_templates_carry_the_selected_storage(self):
        created = self.init([task(), task("T-002")])
        duplicate = self.temp / f"quantum-planning-{os.getuid()}" / created["project_key"] / "sample"
        shutil.copytree(created["path"], duplicate)
        os.chmod(duplicate.parent, 0o700)
        os.chmod(duplicate.parent.parent, 0o700)
        self.call("progress", error="ambiguous")
        progress = self.call("progress", storage="persistent")
        self.assertEqual(progress["next_request"]["request"]["storage"], "persistent")
        claim = self.call("next", storage="persistent", key="sample", task_id="T-001", worker="w1")
        commands = claim["brief"]["commands"]
        self.assertEqual((commands["complete"]["storage"], commands["note"]["storage"]), ("persistent", "persistent"))
        self.call("note", **{**commands["note"], "kind": "fact", "text": "Plain file"})
        self.assertEqual(self.call("complete", **fill(commands["complete"]))["status"], "done")
        self.call("orchestrate", storage="persistent", action="start", coordinator="lead")
        # A broken models.json leaves no route, so the error names the inline request.
        models = self.home / ".config/quantum-planning/models.json"
        models.parent.mkdir(parents=True)
        models.write_text("{")
        error = self.call("next", storage="persistent", task_id="T-002", delegated=True, coordinator="lead",
                          capabilities=REAL_CAPABILITIES, error="no_route")["error"]
        self.assertEqual(error["request"]["storage"], "persistent")
        self.assertEqual(self.call("next", **error["request"])["state"], "ready")

    def test_delegate_next_and_launch_failed_share_one_routing_policy(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m"}]},
                     "ultra": {"primary": [{"provider": "ultra-p", "model": "u"}]},
                     "deep": {"primary": [{"provider": "deep-p", "model": "d"}]}})
        catalog = {"providers": [capability("p", "m"), capability("ultra-p", "u"), capability("deep-p", "d")]}
        self.init([task("T-001")])
        self.call("orchestrate", action="start", coordinator="lead")
        preview = self.call("delegate", task_id="T-001", role="implement", capabilities=catalog)
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", capabilities=catalog)
        self.assertEqual(preview["roles"]["implement"]["candidates"], claim["route"]["candidates"])
        self.assertEqual(preview["mode"], "single")
        self.call("init", key="wide", title="Wide", spec={"outcome": "Save changes"},
                  tasks=[{**task(f"T-00{index}"), "delegation": {"modules": 3}} for index in range(1, 4)])
        self.call("orchestrate", key="wide", action="start", coordinator="lead")
        routes = [self.call("next", key="wide", task_id=f"T-00{index}", delegated=True, coordinator="lead",
                            parallel=True, capabilities=catalog)["route"] for index in range(1, 4)]
        self.assertEqual([route["model"] for route in routes], ["u", "u", "d"])
        claims = [self.call("next", key="wide", task_id=f"T-00{index}", delegated=True, coordinator="lead",
                            parallel=True) for index in range(1, 4)]
        failed = self.call("delegate", key="wide", action="launch-failed", task_id="T-001", candidate=routes[0],
                           launch_id=claims[0]["launch_id"], failure="quota")
        replay = self.call("next", key="wide", task_id="T-001", delegated=True, coordinator="lead", parallel=True,
                           capabilities=catalog)
        self.assertEqual((failed["route"]["model"], replay["route"]), ("d", failed["route"]))

    def test_every_result_names_next_action_and_action_fields_report_missing(self):
        self.init([task("T-001", discipline="EDD")])
        self.assertEqual(self.call("orchestrate", action="start", error="invalid_request")["error"]["missing"],
                         ["coordinator"])
        self.assertEqual(self.call("orchestrate", action="track", coordinator="lead", task_id="T-001",
                                   error="invalid_request")["error"]["missing"], ["launch_id", "run_id"])
        self.assertEqual(self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-001", worker="w",
                                   error="invalid_request")["error"]["missing"], ["reason"])
        self.assertEqual(self.call("delegate", action="launch-failed", task_id="T-001",
                                   error="invalid_request")["error"]["missing"], ["candidate", "failure"])
        self.assertEqual(self.call("approve", phase="drift", error="invalid_request")["error"]["missing"], ["task_id"])
        self.claim("w1", task_id="T-001")
        baseline = {"dataset": "cases.jsonl", "graders": "exact", "baseline": 0.5, "threshold": 0.8, "runs": 2}
        prepared = self.call("prepare-edd", task_id="T-001", worker="w1", baseline=baseline)
        self.assertEqual((prepared["next_action"], prepared["next_request"]["command"]), ("resume_inline", "complete"))
        self.assertEqual(prepared["next_request"]["request"]["evidence"], {**baseline, "pass_rate": None})
        # Every result names the step status names: here, finishing the held inline claim.
        unsupported = self.call("delegate", task_id="T-001", supported=False)
        self.assertEqual((unsupported["next_action"], unsupported["next_request"]["command"]),
                         ("resume_inline", "complete"))
        self.call("init", key="explore", title="Explore", spec={"outcome": "Find the cause"})
        self.assertEqual(self.call("wave-probe", key="explore", error="invalid_request")["error"]["missing"], ["probe"])
        opened = self.call("wave-open", key="explore", hypothesis="H", criterion="C")
        probed = self.call("wave-probe", key="explore", probe="P")
        self.assertEqual((opened["next_action"], probed["next_action"]), ("explore", "explore"))
        self.assertEqual(self.call("wave-probe", key="explore", probe_id=1,
                                   error="invalid_request")["error"]["missing"], ["evidence"])
        self.call("wave-probe", key="explore", probe_id=1, evidence="Seen")
        self.assertEqual(self.call("wave-close", key="explore", decision="keep", evidence="Seen")["next_action"],
                         "converge")

    def test_schemas_accept_exactly_what_the_code_accepts(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        from qp.ears import ears
        from qp.store import PlanError
        plan_schema = json.loads(doc_text("schema/plan.schema.json"))
        schema_ears = jsonschema.Draft202012Validator({**plan_schema["$defs"]["ears"], "$defs": plan_schema["$defs"]})
        samples = [REQ, DIVIDE_REQ, "The system SHALL persist each change.", "WHEN b is 0, div(a, b) SHALL raise.",
                   "IF the file is missing, THEN the loader shall return an empty plan.", "while offline, the client shall queue.",
                   "Where audit is on, the service Shall log.", "When b is 0 the system shall fail.",
                   "The system persists changes.", "WHEN x, WHEN y shall z.", "shall persist", "1 shall .",
                   "TODO shall be discussed.", "When data arrives, then the system shall .", "The system shall TBD.",
                   "The system shall FIXME.", "<subject> shall <response>.", "The linter shall flag TODO comments.",
                   'The linter shall flag "TODO" comments.', "The app shall add a todo item.", "The system shall x."]
        for sample in samples:
            try:
                accepted = bool(ears(sample))
            except PlanError:
                accepted = False
            self.assertEqual(schema_ears.is_valid(sample), accepted, sample)
        models_schema = jsonschema.Draft202012Validator(json.loads(doc_text("schema/models.schema.json")))
        sol = {"provider": "codex", "model": "gpt-6.2-sol"}
        maps = [{"tiers": {"standard": {"primary": [sol]}}}, {"version": 1, "tiers": {}},
                {"tiers": {"deep": {"fallback": [sol]}}}, {"tiers": {"fast": {"primary": [{**sol, "effort": "high"}]}}},
                {"tiers": {"fast": {"primary": [{**sol, "effort": "max"}]}}}, {"tiers": {"huge": {"primary": [sol]}}},
                {"tiers": {"fast": {"primary": [{**sol, "provider": " "}]}}}, {"version": 2, "tiers": {}},
                {"fast": {"primary": [sol]}}]
        self.init([task()])
        for document in maps:
            (self.home / ".config/quantum-planning").mkdir(parents=True, exist_ok=True)
            (self.home / ".config/quantum-planning/models.json").write_text(json.dumps(document))
            state = self.call("orchestrate")["models_json"]
            self.assertEqual(models_schema.is_valid(document), state == "valid", document)

    # Each test below replays a finding of the second adversarial review or a second docs-only dogfood run.

    def test_launch_ids_are_unique_per_launch_and_stale_reports_are_rejected(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}],
                              "fallback": [{"provider": "q", "model": "m2"}]}})
        both = {"providers": [capability("p", "m1"), capability("q", "m2")]}
        self.init([task(), task("T-002")])
        self.call("orchestrate", action="start", coordinator="lead")
        request = {"delegated": True, "coordinator": "lead", "parallel": True, "capabilities": both}
        first = self.call("next", task_id="T-001", worker="caller-worker", **request)
        self.call("complete", **fill(first["brief"]["commands"]["complete"], integration="Merged"))
        second = self.call("next", task_id="T-002", worker="caller-worker", **request)
        self.assertNotEqual(first["launch_id"], second["launch_id"])
        self.assertLaunchId(second["launch_id"], "T-002-a1-l1")
        self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-002", worker="caller-worker",
                  stopped=True, reason="Stopped before launch")
        retry = self.call("next", task_id="T-002", **request)
        self.assertLaunchId(retry["launch_id"], "T-002-a2-l1")
        report = {"action": "launch-failed", "task_id": "T-002", "failure": "quota"}
        # A failure from the retired attempt names its own launch, so it can neither defer nor reroute this one.
        stale = self.call("delegate", **report, launch_id=second["launch_id"], candidate=second["route"],
                          error="stale_launch")["error"]
        self.assertEqual(stale["launch_id"], retry["launch_id"])
        self.assertEqual(self.call("delegate", **report, candidate=retry["route"],
                                   error="invalid_request")["error"]["missing"], ["launch_id"])
        self.assertEqual(self.call("next", task_id="T-002", **request)["route"]["model"], "m1")
        failed = self.call("delegate", **report, launch_id=retry["launch_id"], candidate=retry["route"])
        self.assertEqual((failed["dispatch"], failed["route"]["model"]), (True, "m2"))
        self.assertLaunchId(failed["launch_id"], "T-002-a2-l2")
        again = self.call("delegate", **report, launch_id=retry["launch_id"], candidate=retry["route"])
        self.assertEqual((again["route"], again["launch_id"]), (failed["route"], failed["launch_id"]))
        late = self.call("orchestrate", action="track", coordinator="lead", task_id="T-002", worker=retry["worker"],
                         launch_id=retry["launch_id"], run_id="late-run", error="stale_launch")["error"]
        self.assertEqual(late["launch_id"], failed["launch_id"])
        self.assertIn("late-run", late["hint"])
        self.track({**retry, "launch_id": failed["launch_id"]}, "run-2")
        replay = self.call("next", task_id="T-002", **request)
        self.assertEqual((replay["dispatch"], replay["route"]), (False, None))
        active = self.call("orchestrate")["active"]
        self.assertEqual([entry["launch_id"] for entry in active], [failed["launch_id"]])
        self.assertValidState()

    # Each test below replays a finding of the third adversarial review or a third docs-only dogfood run.

    def test_every_complete_template_is_accepted_once_filled(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}],
                              "fallback": [{"provider": "q", "model": "m2"}]}})
        both = {"providers": [capability("p", "m1"), capability("q", "m2")]}
        self.init([task(), task("T-002"), task("T-003"), task("T-004", discipline="EDD")])
        self.call("orchestrate", action="start", coordinator="lead")
        claim = {"coordinator": "lead", "parallel": True}
        first = self.call("next", task_id="T-001", delegated=True, capabilities=both, **claim)
        failed = self.call("delegate", action="launch-failed", task_id="T-001", role="implement",
                           launch_id=first["launch_id"], candidate=first["route"], failure="quota")
        # The brief issued before the failure is stale: refused with the current launch's template.
        stale = self.call("complete", **fill(first["brief"]["commands"]["complete"], integration="Merged"),
                          error="stale_brief")["error"]
        self.assertEqual(stale["launch_id"], failed["launch_id"])
        unrouted = self.call("next", task_id="T-002", delegated=True, **claim)
        inline = self.call("next", task_id="T-003", worker="w3", **claim)
        noted = self.call("note", **{**inline["brief"]["commands"]["note"], "kind": "invariant",
                                     "text": "Saving keeps the field order"})
        baseline = {"dataset": "cases.jsonl", "graders": "exact", "baseline": 0.5, "threshold": 0.8, "runs": 2}
        self.call("next", task_id="T-004", worker="w4", **claim)
        prepared = self.call("prepare-edd", task_id="T-004", worker="w4", baseline=baseline)
        replay = self.call("next", task_id="T-003", worker="w3", **claim)
        templates = [("launch-failed brief", failed["brief"]["commands"]["complete"], True),
                     ("stale_brief error", stale["commands"]["complete"], True),
                     ("brief without a catalog", unrouted["brief"]["commands"]["complete"], True),
                     ("inline brief replayed after a note", replay["brief"]["commands"]["complete"], False),
                     ("note", noted["commands"]["complete"], False),
                     ("prepare-edd", prepared["commands"]["complete"], False)]
        evidence = {"T-004": {**baseline, "pass_rate": 0.9}}
        # integration and launch_id appear exactly when the CLI requires them, so a template never under- or
        # over-asks; every refusal below runs before any completion.
        for name, template, delegated in templates:
            with self.subTest(name):
                self.assertEqual(("integration" in template, "launch_id" in template), (delegated, delegated))
                if delegated:
                    without = {key: value for key, value in template.items() if key != "integration"}
                    self.call("complete", **fill(without, evidence.get(template["task_id"], VERIFIED)),
                              error="invalid_request")
        for name, template, delegated in templates:
            with self.subTest(name):
                extra = {"integration": "Merged"} if delegated else {}
                done = self.call("complete", **fill(template, evidence.get(template["task_id"], VERIFIED), **extra))
                self.assertEqual(done["status"], "done")
        self.assertValidState()

    def test_rejected_launch_reports_write_nothing(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}],
                              "fallback": [{"provider": "q", "model": "m2"}]}})
        both = {"providers": [capability("p", "m1"), capability("q", "m2")]}
        path = Path(self.init([task(), task("T-002")])["path"]) / "plan.json"
        deferrals = self.home / ".local/state/plans/.model-deferrals.json"
        self.call("orchestrate", action="start", coordinator="lead")
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", parallel=True,
                          capabilities=both)
        report = {"action": "launch-failed", "task_id": "T-001", "role": "implement", "failure": "quota"}
        before = path.read_bytes()
        mismatch = self.call("delegate", **report, launch_id=claim["launch_id"],
                             candidate={"provider": "q", "model": "m2"}, error="candidate_mismatch")["error"]
        self.assertEqual(mismatch["candidate"], {"provider": "p", "model": "m1"})
        # A malformed catalog rejects the report before the deferral store is touched.
        self.call("delegate", **report, launch_id=claim["launch_id"], candidate=claim["route"],
                  capabilities={"providers": "none"}, error="invalid_request")
        self.assertEqual((path.read_bytes(), deferrals.exists()), (before, False))
        self.track(claim, "run-1")
        tracked = path.read_bytes()
        # An exact resend of the track is a no-op: it neither moves the deadline nor writes the plan.
        self.track(claim, "run-1", timeout_seconds=3600)
        self.assertEqual(path.read_bytes(), tracked)
        # A tracked run cannot fail over: the coordinator defers its model and requeues the claim instead.
        crashed = self.call("delegate", action="launch-failed", task_id="T-001", failure="other",
                            launch_id=claim["launch_id"], candidate=claim["route"], error="launch_tracked")["error"]
        # A crash defers nothing, so its recovery is the requeue alone.
        self.assertEqual(set(crashed["commands"]), {"orchestrate"})
        refused = self.call("delegate", **report, launch_id=claim["launch_id"], candidate=claim["route"],
                            error="launch_tracked")["error"]
        self.assertEqual((path.read_bytes(), deferrals.exists()), (tracked, False))
        self.assertNotEqual(before, tracked)
        # The recovery the refusal names: defer the run's model, then requeue the stopped claim.
        self.assertIn("commands.delegate", refused["hint"])
        deferred = self.call("delegate", **refused["commands"]["delegate"])
        self.assertGreater(deferred["deferred_until_unix"], 0)
        deferred_bytes = deferrals.read_bytes()
        requeue = refused["commands"]["orchestrate"]
        self.assertEqual((requeue["action"], requeue["run_id"], requeue["stopped"]), ("requeue", "run-1", None))
        requeued = self.call("orchestrate", **{**requeue, "stopped": True, "reason": "Run failed on quota"})
        self.assertEqual(requeued["next_action"], "dispatch")
        settled = path.read_bytes()
        # A late report from the requeued attempt neither defers its model nor extends anything.
        for event in ({**report, "launch_id": claim["launch_id"], "candidate": claim["route"]},):
            self.call("delegate", **event, error="stale_launch")
        self.call("orchestrate", action="track", coordinator="lead", task_id="T-001", worker=claim["worker"],
                  launch_id=claim["launch_id"], run_id="run-1", error="stale_launch")
        self.assertEqual((path.read_bytes(), deferrals.read_bytes()), (settled, deferred_bytes))
        retry = self.call("next", task_id="T-001", delegated=True, coordinator="lead", parallel=True,
                          capabilities=both)
        self.assertEqual(retry["route"]["model"], "m2")

    def test_a_claim_with_no_route_left_is_requeued_before_other_work(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}]}})
        catalog = {"providers": [capability("p", "m1")]}
        self.init([task(), task("T-002")])
        self.call("orchestrate", action="start", coordinator="lead")
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", parallel=True,
                          capabilities=catalog)
        exhausted = self.call("delegate", action="launch-failed", task_id="T-001", role="implement",
                              launch_id=claim["launch_id"], candidate=claim["route"], failure="quota")
        self.assertEqual((exhausted["dispatch"], exhausted["route"]), (False, None))
        self.assertNotIn("brief", exhausted)
        # T-002 is runnable, yet the claim with no route is released first.
        status = self.call("orchestrate")
        self.assertEqual(status["runnable"], ["T-002"])
        self.assertEqual((status["next_action"], status["next_request"]["request"]["action"],
                          status["next_request"]["request"]["task_id"]), ("reconcile_launch", "requeue", "T-001"))
        self.assertEqual(exhausted["next_action"], "reconcile_launch")
        complete = fill(claim["brief"]["commands"]["complete"], integration="Merged")
        self.assertIn("inline", self.call("complete", **complete, error="routes_exhausted")["error"]["hint"])

    def test_validator_independence_uses_the_route_that_ran(self):
        p, q, r = ({"provider": name, "model": f"{name}1"} for name in "pqr")
        self.models({"fast": {"primary": [p, q], "allow_shared_provider": True},
                     "deep": {"primary": [p, q, r], "allow_shared_provider": True}})
        catalog = {"providers": [capability(route["provider"], route["model"]) for route in (p, q, r)]}
        self.init([{**task(), "delegation": {"hard": ["security-or-payments"]}}])
        self.call("orchestrate", action="start", coordinator="lead")
        request = {"task_id": "T-001", "delegated": True, "coordinator": "lead", "capabilities": catalog}
        first = self.call("next", **request)
        # Attempt 1 records q explicitly for its launch, then is requeued; that record no longer speaks for the task.
        record = {"action": "record", "task_id": "T-001", "role": "implement", "actual": {**q, "effort": "low"}}
        self.call("delegate", **record, launch_id=first["launch_id"])
        self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-001", worker=first["worker"],
                  stopped=True, reason="Stopped before launch")
        retry = self.call("next", **request)
        self.assertEqual(retry["route"]["model"], "p1")
        self.track(retry, "run-2")
        # A late record from the requeued attempt is refused like any stale report, and one must name its launch.
        self.call("delegate", **record, launch_id=first["launch_id"], error="stale_launch")
        self.call("delegate", **record, error="invalid_request")
        self.call("complete", **fill(retry["brief"]["commands"]["complete"], integration="Merged"))
        state = json.loads((self.home / ".local/state/plans").glob("*/sample/plan.json").__next__().read_text())
        self.assertEqual(state["delegation_records"]["T-001/implement"]["actual"]["model"], "p1")
        # The validator pool drops the model that ran, not the one the retired attempt recorded.
        validators = self.call("delegate", task_id="T-001", role="validate", capabilities=catalog)
        self.assertEqual([candidate["model"] for candidate in validators["roles"]["validate"]["candidates"]],
                         ["q1", "r1"])
        self.call("delegate", action="record", task_id="T-001", role="validate", actual={**p, "effort": "high"},
                  error="not_resolved")
        self.call("delegate", action="record", task_id="T-001", role="validate", actual={**q, "effort": "high"})

    def test_claim_launched_before_launch_ids_were_stored_keeps_its_derived_id(self):
        path = Path(self.init([task()])["path"]) / "plan.json"
        self.call("orchestrate", action="start", coordinator="lead")
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead")
        document = json.loads(path.read_text())
        # The shape stored before launch records: a launch count on the claim and no ID.
        document["tasks"]["T-001"].pop("launches")
        document["tasks"]["T-001"]["execution"]["launches"] = 1
        path.write_text(json.dumps(document))
        legacy = f"{claim['worker']}-l1"
        self.assertEqual(self.call("orchestrate")["active"][0]["launch_id"], legacy)
        self.assertEqual(self.call("next", task_id="T-001", delegated=True, coordinator="lead")["launch_id"], legacy)
        self.track({**claim, "launch_id": legacy}, "run-1")
        # Its worker's brief named no launch, so its completion needs none, and an exact resend changes nothing.
        complete = {key: value for key, value in claim["brief"]["commands"]["complete"].items() if key != "launch_id"}
        self.assertEqual(self.call("complete", **fill(complete, integration="Merged"))["status"], "done")
        self.assertEqual(self.call("complete", **fill(complete, integration="Merged"))["status"], "done")
        self.assertValidState()

    def test_untracked_replay_moves_off_a_disabled_or_deferred_route(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}, {"provider": "q", "model": "m2"}],
                              "allow_shared_provider": True}})
        both = {"providers": [capability("p", "m1"), capability("q", "m2")]}
        p_off = {"providers": [{**capability("p", "m1"), "canRunChildTask": False}, capability("q", "m2")]}
        self.init([task(), task("T-002"), task("T-003")])
        self.call("orchestrate", action="start", coordinator="lead")
        request = {"delegated": True, "coordinator": "lead", "parallel": True}
        first = self.call("next", task_id="T-001", **request, capabilities=both)
        moved = self.call("next", task_id="T-001", **request, capabilities=p_off)
        self.assertEqual((moved["dispatch"], moved["route"]["provider"]), (True, "q"))
        self.assertNotEqual(moved["launch_id"], first["launch_id"])
        self.assertEqual(self.call("next", task_id="T-001", **request, capabilities=both)["launch_id"],
                         moved["launch_id"])
        self.call("orchestrate", action="track", coordinator="lead", task_id="T-001", worker=first["worker"],
                  launch_id=first["launch_id"], run_id="superseded", error="stale_launch")
        second = self.call("next", task_id="T-002", **request, capabilities=both)
        third = self.call("next", task_id="T-003", **request, capabilities=both)
        self.call("delegate", action="launch-failed", task_id="T-003", launch_id=third["launch_id"],
                  candidate=third["route"], failure="quota")
        # Another task's failure deferred p, so this replay must not launch p, even without a catalog.
        sibling = self.call("next", task_id="T-002", **request)
        self.assertEqual((sibling["dispatch"], sibling["route"]["provider"]), (True, "q"))
        self.assertNotEqual(sibling["launch_id"], second["launch_id"])
        self.call("delegate", action="launch-failed", task_id="T-001", launch_id=moved["launch_id"],
                  candidate=moved["route"], failure="quota")
        exhausted = self.call("next", task_id="T-002", **request, capabilities=both)
        self.assertEqual((exhausted["dispatch"], exhausted["route"]), (False, None))
        self.assertIn("requeue", exhausted["dispatch_reason"])
        guidance = exhausted["next_request"]
        self.assertEqual((guidance["command"], guidance["request"]["action"]), ("orchestrate", "requeue"))
        self.assertValidState()

    def test_every_next_action_names_a_request_the_cli_accepts_during_recovery(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}]}})
        self.init([task(), *(task(f"T-00{index}", depends=["T-001"]) for index in (2, 3, 4))])
        self.step("orchestrate", action="start", coordinator="lead")
        claim = self.step("next", task_id="T-001", delegated=True, coordinator="lead", parallel=True,
                          capabilities={"providers": [capability("p", "m1")]})
        failed = self.step("delegate", action="launch-failed", task_id="T-001", launch_id=claim["launch_id"],
                           candidate=claim["route"], failure="other")
        # With every route exhausted, the guidance releases the claim instead of tracking a run that never started.
        self.assertEqual((failed["dispatch"], failed["next_action"]), (False, "reconcile_launch"))
        self.assertEqual(failed["next_request"]["request"]["action"], "requeue")
        self.assertEqual(self.guide("orchestrate"), "reconcile_launch")
        self.follow(self.call("orchestrate"))
        self.assertEqual(self.guide("orchestrate"), "dispatch")
        self.step("complete", task_id="T-001", worker="w1", coordinator="lead", checked="all", evidence=VERIFIED)
        self.step_claim("inline", task_id="T-002", coordinator="lead", parallel=True)
        # p/m1 is deferred by the failure above; a second fast model routes the tracked claim.
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}, {"provider": "q", "model": "m2"}]}})
        tracked = self.step("next", task_id="T-003", delegated=True, coordinator="lead", parallel=True)
        self.step("orchestrate", action="track", coordinator="lead", task_id="T-003", worker=tracked["worker"],
                  launch_id=tracked["launch_id"], run_id="run-3")
        self.step_claim("drifter", task_id="T-004", coordinator="lead", parallel=True)
        self.step("drift", task_id="T-004", worker="drifter", hard=["migration"], reason="Needs a migration")
        # The phase changed while work runs: finish the inline claim first, and its holder still gets its brief.
        status = self.call("orchestrate")
        self.assertEqual((status["next_action"], status["next_request"]["command"]), ("reconcile_phase", "complete"))
        self.assertEqual(self.guide("orchestrate"), "reconcile_phase")
        held = self.call("next", task_id="T-002", worker="inline", coordinator="lead")
        self.assertEqual((held["state"], held["brief"]["commands"]["complete"]),
                         ("ready", status["next_request"]["request"]))
        self.follow(status)
        # A tracked worker keeps running through the phase change: await its event, then finish it from its brief.
        status = self.call("orchestrate")
        self.assertEqual((status["next_action"], status["next_request"]), ("await_event", None))
        self.assertEqual(self.guide("orchestrate"), "await_event")
        self.step("complete", **fill(tracked["brief"]["commands"]["complete"], integration="Merged"))
        # Promotion of an ungated plan gates its existing requirements, so their approval comes next.
        self.assertEqual(self.guide("orchestrate"), "approve_requirements")

    def test_inline_edd_guidance_saves_the_baseline_before_completing(self):
        self.init([task("T-001", discipline="EDD")])
        self.call("orchestrate", action="start", coordinator="lead")
        dispatch = self.call("orchestrate")["next_request"]
        claim = self.step("next", **{**dispatch["request"], "worker": "edd-inline"})
        self.assertEqual((claim["next_action"], claim["next_request"]["command"]), ("resume_inline", "prepare-edd"))
        self.assertEqual(claim["brief"]["commands"]["prepare_edd"], claim["next_request"]["request"])
        self.assertEqual(self.guide("orchestrate"), "resume_inline")
        baseline = SAMPLES["baseline"]
        prepared = self.step("prepare-edd", **{**claim["next_request"]["request"], "baseline": baseline})
        complete = prepared["next_request"]["request"]
        self.assertEqual(complete, prepared["commands"]["complete"])
        self.assertEqual(complete["evidence"], {**baseline, "pass_rate": None})
        self.assertNotIn("prepare_edd", self.call("next", task_id="T-001", worker="edd-inline",
                                                  coordinator="lead")["brief"]["commands"])
        self.assertEqual(self.call("complete", **{**complete, "evidence": {**baseline, "pass_rate": 0.9}})["status"],
                         "done")

    def test_models_template_routes_once_saved(self):
        partial = {"providers": [
            {"providerInstanceId": "p", "canRunChildTask": True,
             "models": [{"id": "only-high", "options": [{"id": "effort", "values": ["high"]}]}]},
            capability("q", "all")]}
        self.init([task(), task("T-002")])
        self.call("orchestrate", action="start", coordinator="lead")
        request = {"delegated": True, "coordinator": "lead", "parallel": True, "capabilities": partial}
        self.assertEqual(self.call("next", task_id="T-001", **request)["route"]["model"], "all")
        path = self.home / ".config/quantum-planning/models.json"
        path.parent.mkdir(parents=True)
        path.write_text("{")
        error = self.call("next", task_id="T-002", **request, error="no_route")["error"]
        tiers = error["template"]["tiers"]
        # Each tier names a model that runs at that tier's effort, as the router filters it, preferring one that
        # reaches the exact level: ultra runs xhigh on "all" rather than high on "only-high".
        self.assertEqual({tier: pools["primary"][0]["model"] for tier, pools in tiers.items()},
                         {"fast": "all", "standard": "all", "deep": "only-high", "ultra": "all"})
        self.assertEqual(tiers["ultra"]["fallback"], [{"provider": "p", "model": "only-high"}])
        self.assertEqual(tiers["deep"]["fallback"], [{"provider": "q", "model": "all"}])
        self.assertEqual(Path(error["models_path"]), path)
        path.write_text(json.dumps(error["template"]))
        self.assertEqual(self.call("next", task_id="T-002", **request)["route"]["model"], "all")

    def test_replayed_claim_checks_the_coordinator_like_the_first_claim(self):
        self.init([task(), task("T-002")])
        self.call("orchestrate", action="start", coordinator="lead")
        delegated = self.call("next", task_id="T-001", delegated=True, coordinator="lead")
        self.call("next", task_id="T-001", worker=delegated["worker"], coordinator="different",
                  error="not_coordinator")
        self.call("next", task_id="T-001", delegated=True, coordinator="different", error="not_coordinator")
        self.call("next", task_id="T-002", worker="inline", coordinator="lead", parallel=True)
        self.call("next", task_id="T-002", worker="inline", error="not_coordinator")
        self.call("next", task_id="T-002", worker="inline", coordinator="different", error="not_coordinator")
        self.assertEqual(self.call("next", task_id="T-002", worker="inline", coordinator="lead")["state"], "ready")

    def test_integration_accepts_a_file_list_and_completion_records_the_route(self):
        self.models({"fast": {"primary": [{"provider": "p", "model": "m1"}]}})
        path = Path(self.init([task(), task("T-002"), task("T-003")])["path"]) / "plan.json"
        self.call("orchestrate", action="start", coordinator="lead")
        request = {"delegated": True, "coordinator": "lead", "parallel": True,
                   "capabilities": {"providers": [capability("p", "m1")]}}
        claim = self.call("next", task_id="T-001", **request)
        complete = fill(claim["brief"]["commands"]["complete"])
        for bad in ([], ["stats.py", ""], [3]):
            self.call("complete", **{**complete, "integration": bad}, error="invalid_request")
        self.call("complete", **{**complete, "integration": ["stats.py", "test_stats.py"]})
        explicit = self.call("next", task_id="T-002", **request)
        self.call("delegate", action="record", task_id="T-002", role="implement", actual={}, reason="Ran inline",
                  launch_id=explicit["launch_id"])
        self.call("complete", **fill(explicit["brief"]["commands"]["complete"], integration="Merged"))
        plain = self.call("next", task_id="T-003", **request)
        self.call("complete", **fill(plain["brief"]["commands"]["complete"], integration="Merged"))
        document = json.loads(path.read_text())
        self.assertEqual(document["tasks"]["T-001"]["execution"]["integration"], "stats.py, test_stats.py")
        records = document["delegation_records"]
        self.assertEqual(records["T-001/implement"]["actual"], {"provider": "p", "model": "m1", "effort": "low"})
        self.assertEqual(records["T-002/implement"]["delegation_fallback"], "inline")
        self.assertEqual(records["T-003/implement"]["launch_id"], plain["launch_id"])
        self.assertValidState()

    def test_init_guidance_registers_the_coordinator_before_claims(self):
        created = self.init([task()])
        self.assertEqual(created["next_request"], {"command": "orchestrate", "request": {
            "key": "sample", "action": "start", "coordinator": None, "storage": "persistent"}})
        self.assertEqual(self.guide(), "dispatch")
        started = self.step("orchestrate", **{**created["next_request"]["request"], "coordinator": "lead"})
        self.assertEqual(started["next_request"]["request"]["coordinator"], "lead")
        self.assertEqual(self.call("progress")["next_request"]["command"], "next")

    def test_execute_md_names_every_field_track_and_launch_failed_take(self):
        execute = doc_text("references/execute.md")
        track = next(line for line in execute.splitlines() if '"track"' in line)
        failed = next(line for line in execute.splitlines() if '"launch-failed"' in line)
        for field in ("coordinator", "task_id", "worker", "run_id", "launch_id", "timeout_seconds"):
            self.assertIn(f"`{field}`", track, field)
        for field in ("task_id", "launch_id", "candidate", "failure", "retry_after_seconds", "capabilities"):
            self.assertIn(f"`{field}`", failed, field)
        self.assertNotIn("count as acknowledged", execute)

    # Each test below replays a finding of the fourth adversarial review or a fourth docs-only dogfood run.

    def failover_claim(self, *tasks, capabilities=None):
        """A plan with tasks, a registered lead and T-001 claimed delegated, then failed over from p to q."""
        catalog = capabilities or {"providers": [capability("p", "m1"), capability("q", "m2"), capability("r", "m3")]}
        path = Path(self.init(list(tasks) or [task()])["path"]) / "plan.json"
        self.call("orchestrate", action="start", coordinator="lead")
        request = {"task_id": "T-001", "delegated": True, "coordinator": "lead", "parallel": True,
                   "capabilities": catalog}
        first = self.call("next", **request)
        newer = self.call("delegate", action="launch-failed", task_id="T-001", launch_id=first["launch_id"],
                          candidate=first["route"], failure="quota")
        self.assertEqual((first["route"]["provider"], newer["route"]["provider"]), ("p", "q"))
        return path, request, first, newer

    def test_a_stale_edd_brief_is_refused_and_its_recovery_saves_the_baseline_first(self):
        baseline = {"dataset": "cases.jsonl", "graders": "exact", "baseline": 0.5, "threshold": 0.8, "runs": 2}
        path, _, first, newer = self.failover_claim(task(discipline="EDD"))
        old = first["brief"]["commands"]
        self.assertEqual((old["prepare_edd"]["launch_id"], old["note"]["launch_id"]), (first["launch_id"],) * 2)
        before = path.read_bytes()
        stale = self.call("prepare-edd", **{**old["prepare_edd"], "baseline": baseline}, error="stale_brief")["error"]
        self.call("note", **{**old["note"], "kind": "fact", "text": "Old run"}, error="stale_brief")
        self.assertEqual(path.read_bytes(), before)
        refused = self.call("complete", **fill(old["complete"], {**baseline, "pass_rate": 0.9}, integration="Merged"),
                            error="stale_brief")["error"]
        for recovery in (stale["commands"], refused["commands"]):
            # The recovery is the claim's current steps in order, each naming the fallback launch.
            self.assertEqual(list(recovery), ["prepare_edd", "complete"])
            self.assertEqual({step["launch_id"] for step in recovery.values()}, {newer["launch_id"]})
        prepared = self.call("prepare-edd", **{**refused["commands"]["prepare_edd"], "baseline": baseline})
        done = self.call("complete", **fill(prepared["commands"]["complete"], {**baseline, "pass_rate": 0.9},
                                            integration="Merged"))
        self.assertEqual(done["status"], "done")

    def test_an_implementer_record_names_a_current_launch_and_survives_only_its_own_completion(self):
        path, request, first, newer = self.failover_claim(task(), task("T-002"))
        record = {"action": "record", "role": "implement"}
        stored = lambda: json.loads(path.read_text())["delegation_records"]
        # The failed launch no longer speaks for the claim.
        off_route = {k: first["route"][k] for k in ("provider", "model", "effort")}
        self.call("delegate", **record, task_id="T-001", launch_id=first["launch_id"], actual=off_route,
                  error="stale_launch")
        # The current launch ran on another pool model than its route: the record names it and survives completion.
        self.call("delegate", **record, task_id="T-001", launch_id=newer["launch_id"], actual=off_route)
        self.call("complete", **fill(newer["brief"]["commands"]["complete"], integration="Merged"))
        kept = stored()["T-001/implement"]
        self.assertEqual((kept["launch_id"], kept["actual"]), (newer["launch_id"], off_route))
        # A record made for a launch that later failed over is replaced by the route that completed.
        second = self.call("next", **{**request, "task_id": "T-002"})
        self.call("delegate", **record, task_id="T-002", launch_id=second["launch_id"],
                  actual={k: second["route"][k] for k in ("provider", "model", "effort")})
        fallback = self.call("delegate", action="launch-failed", task_id="T-002", launch_id=second["launch_id"],
                             candidate=second["route"], failure="other")
        self.call("complete", **fill(fallback["brief"]["commands"]["complete"], integration="Merged"))
        replaced = stored()["T-002/implement"]
        self.assertEqual((replaced["actual"]["provider"], replaced["launch_id"]),
                         (fallback["route"]["provider"], fallback["launch_id"]))

    def test_a_record_from_a_requeued_attempt_writes_nothing(self):
        path = Path(self.init([task()])["path"]) / "plan.json"
        self.call("orchestrate", action="start", coordinator="lead")
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", parallel=True,
                          capabilities={"providers": [capability("p", "m1"), capability("q", "m2")]})
        self.call("orchestrate", action="requeue", coordinator="lead", task_id="T-001", worker=claim["worker"],
                  stopped=True, reason="Native run stopped")
        before = path.read_bytes()
        self.call("delegate", action="record", role="implement", task_id="T-001", launch_id=claim["launch_id"],
                  actual={k: claim["route"][k] for k in ("provider", "model", "effort")}, error="stale_launch")
        self.assertEqual(path.read_bytes(), before)

    def test_a_resent_failure_never_offers_a_route_deferred_since(self):
        _, request, first, newer = self.failover_claim(task(), task("T-002"))
        peer = self.call("next", **{**request, "task_id": "T-002"})
        self.assertEqual(peer["route"]["provider"], "q")
        self.call("delegate", action="launch-failed", task_id="T-002", launch_id=peer["launch_id"],
                  candidate=peer["route"], failure="quota")
        again = self.step("delegate", action="launch-failed", task_id="T-001", launch_id=first["launch_id"],
                          candidate=first["route"], failure="quota")
        self.assertEqual((again["dispatch"], again["route"]), (False, None))
        self.assertIn(newer["launch_id"], again["dispatch_reason"])
        self.assertEqual((again["next_action"], again["next_request"]["command"]), ("reconcile_launch", "next"))
        replayed = self.call("next", **{**again["next_request"]["request"]})
        self.assertEqual((replayed["dispatch"], replayed["next_action"]), (False, "reconcile_launch"))

    def test_a_tracked_run_reported_with_another_route_defers_nothing(self):
        path, _, _, newer = self.failover_claim(task())
        self.track({**newer, "task": {"id": "T-001"}}, "run-2")
        deferrals = self.home / ".local/state/plans/.model-deferrals.json"
        before = (path.read_bytes(), deferrals.read_bytes())
        report = {"action": "launch-failed", "task_id": "T-001", "launch_id": newer["launch_id"], "failure": "quota"}
        wrong = self.call("delegate", **report, candidate={"provider": "r", "model": "m3"},
                          error="candidate_mismatch")["error"]
        self.assertNotIn("commands", wrong)
        self.assertEqual((path.read_bytes(), deferrals.read_bytes()), before)
        right = self.call("delegate", **report, candidate=newer["route"], error="launch_tracked")["error"]
        self.assertEqual(right["commands"]["delegate"]["candidate"], {"provider": "q", "model": "m2"})

    def test_default_pools_follow_the_roles_effort_and_exclusions(self):
        low = {**task(), "delegation": {"roles": {"implement": {"tier": "deep", "effort": "low"}}}}
        self.init([low, task("T-002", discipline="EDD")])
        self.call("orchestrate", action="start", coordinator="lead")
        catalog = {"providers": [capability("p", "m1"), capability("q", "m2"), capability("r", "m3")]}
        for provider in catalog["providers"][:2]:
            provider["models"][0]["options"][0]["values"] = ["high"]
        claim = self.call("next", task_id="T-001", delegated=True, coordinator="lead", capabilities=catalog)
        self.assertEqual((claim["route"]["provider"], claim["route"]["effort"], claim["model_policy"]),
                         ("r", "low", "defaults"))
        full = {"providers": [capability("p", "m1"), capability("q", "m2"), capability("r", "m3")]}
        edd = self.call("next", task_id="T-002", delegated=True, coordinator="lead", parallel=True, capabilities=full)
        validators = self.call("delegate", task_id="T-002", role="validate", capabilities=full,
                               implementer={"provider": "q", "model": "m2"})
        self.assertEqual(edd["route"]["provider"], "p")
        self.assertEqual([c["provider"] for c in validators["roles"]["validate"]["candidates"]], ["r"])

    def test_a_late_track_records_the_first_run_and_refuses_a_second(self):
        self.init([task(), task("T-002")])
        self.call("orchestrate", action="start", coordinator="lead")
        catalog = {"providers": [capability("p", "m1"), capability("q", "m2")]}
        first = self.call("next", task_id="T-001", delegated=True, coordinator="lead", parallel=True,
                          capabilities=catalog)
        peer = self.call("next", task_id="T-002", delegated=True, coordinator="lead", parallel=True,
                         capabilities=catalog)
        self.call("complete", **fill(first["brief"]["commands"]["complete"], integration="Merged"))
        self.track(first, "native-a")
        self.track(first, "native-a")
        self.track(first, "native-b", error="run_mismatch")
        self.track(peer, "native-a", error="run_mismatch")
        self.assertValidState()

    def test_tracked_workers_within_their_deadline_await_their_events(self):
        self.init([task(), task("T-002"), task("T-003", depends=["T-001"])])
        self.call("orchestrate", action="start", coordinator="lead")
        catalog = {"providers": [capability("p", "m1"), capability("q", "m2")]}
        claims = [self.call("next", task_id=tid, delegated=True, coordinator="lead", parallel=True,
                            capabilities=catalog) for tid in ("T-001", "T-002")]
        tracked = [self.track(claim, f"run-{n}", timeout_seconds=600 * n) for n, claim in enumerate(claims, 1)]
        status = self.call("orchestrate")
        for result in (tracked[-1], status):
            self.assertEqual((result["next_action"], result["next_request"]), ("await_event", None))
            self.assertIn("End the turn", result["await"]["hint"])
        deadlines = [entry["deadline_at"] for entry in status["active"]]
        self.assertEqual(status["await"]["deadline_at"], min(deadlines))
        self.age_claim("T-002")
        overdue = self.call("orchestrate")
        self.assertEqual(overdue["next_action"], "recover_overdue")
        self.assertEqual(overdue["next_request"]["request"]["action"], "cancel-requested")
        self.assertEqual(overdue["next_request"]["request"]["task_id"], "T-002")
        self.assertGuidanceAccepted(overdue)

    def test_exploration_needs_no_coordinator_until_dispatch(self):
        explored = self.call("init", key="sample", title="Explore", spec={"outcome": "Find the cause"})
        self.assertEqual(explored["next_request"]["command"], "wave-open")
        self.call("wave-open", hypothesis="H", criterion="C")
        self.call("wave-close", decision="keep", evidence="Seen")
        converged = self.call("converge", evidence="Known", tasks=[task()])
        # The waves registered an implicit inline coordinator, so dispatch claims without a start (dogfood-r9).
        self.assertEqual((converged["next_action"], converged["next_request"]["command"]), ("dispatch", "next"))
        self.assertNotIn("coordinator", converged["next_request"]["request"])
        execute = doc_text("references/execute.md")
        self.assertIn("required before execution only", execute)
        self.assertIn("ODD exploration needs no registration", execute)

    def test_docs_answer_the_fourth_docs_only_runs_questions(self):
        execute, odd, tdd = (doc_text(f"references/{name}.md") for name in ("execute", "odd", "tdd"))
        skill = doc_text("SKILL.md")
        self.assertNotIn("reclaim_for_inline", execute)
        self.assertIn("End the turn", execute)
        # status asks to track an unconfirmed launch; one the coordinator never started has no run to track.
        self.assertIn("If you never started it, send `next` for its task", execute)
        # dispatch's next_request is the inline claim; the coordinator swaps worker for a delegated claim's fields.
        self.assertRegex(execute, r"drop `worker` and add `delegated: true` and `capabilities`")
        self.assertRegex(odd, r"`wave-probe` with `probe_id` and `evidence`")
        self.assertIn("one to three probes", odd)
        self.assertRegex(tdd, r"ImportError")
        self.assertIn("stub", tdd)
        self.assertIn("absolute path", skill)
        self.assertIn("choose a new key", skill)
        self.assertIn("delegated or non-interactive", skill)
        self.assertIn("the `route` object", execute)

    def guide(self, source="progress"):
        """Check that the next_request of progress, resume and orchestrate is accepted, and return the action."""
        responses = [self.call(source)]
        if source == "progress":
            entry = self.call("resume")["plans"]
            responses.append(self.call("orchestrate"))
            if entry:
                self.assertEqual((entry[0]["next_action"], entry[0]["next_request"]),
                                 (responses[0]["next_action"], responses[0]["next_request"]))
        for response in responses:
            self.assertGuidanceAccepted(response)
        return responses[0]["next_action"]

    def step(self, command, **data):
        """Send a request and check that the guidance its own result names is accepted."""
        response = self.call(command, **data)
        self.assertGuidanceAccepted(response)
        return response

    def step_claim(self, worker, **data):
        return self.step("next", worker=worker, **data)

    def assertGuidanceAccepted(self, response):
        action, guidance = response["next_action"], response["next_request"]
        self.assertIn(action, GUIDED)
        if GUIDED[action] is None:
            self.assertIsNone(guidance, action)
            return
        self.assertIn(guidance["command"], GUIDED[action], action)
        snapshot = {path: path.read_bytes() for path in self.home.rglob("plan.json")}
        try:
            self.follow(response)
        finally:
            for path, content in snapshot.items():
                path.write_bytes(content)

    def follow(self, response):
        guidance = response["next_request"]
        return self.call(guidance["command"], **sample_values(guidance["command"], guidance["request"]))

    def age_wave(self):
        state = next(self.home.rglob("plan.json"))
        document = json.loads(state.read_text())
        document["waves"][-1]["opened_at"] = "2000-01-01T00:00:00+00:00"
        state.write_text(json.dumps(document))

    def age_claim(self, task_id):
        state = next(self.home.rglob("plan.json"))
        document = json.loads(state.read_text())
        # The deadline belongs to the attempt's tracked launch.
        document["tasks"][task_id]["launches"][-1]["deadline_at"] = "2000-01-01T00:00:00+00:00"
        state.write_text(json.dumps(document))

if __name__ == "__main__":
    unittest.main()
