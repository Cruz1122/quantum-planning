"""Every guided request succeeds from every start state.

A seeded follower walks plans from each start state to completion, sending only the next_request each result names
(or the brief a simulated native worker received). Ported from the third adversarial review's guidance_follower.py.
Adaptations from that script:
- Its exec of the first review's helper is inlined (lab, config, available, route).
- Walks run in threads, one lab each, so the suite stays within its time budget.
- Its soft counters (drift guidance before reconcile, exhausted claim dispatching a peer) are hard failures.
- A worker keeps the brief from the latest response that issued its launch, a launch-failed fallback included.
- The edd-note walk follows the commands the note offers instead of assuming complete.
- New walks: stale brief complete, late launch-failed after requeue, disabled-provider replay, legacy IDs,
  zero-config delegation.
Folded in from the fourth review's expanded follower:
- Its zero-config walks (failover, chain, phase, EDD note, parallel tracking, EDD recovery after a stale brief)
  route with no models.json through a catalog that also lists a disabled and an out-of-range provider, shuffled.
- A failover walk sends the replaced brief's completion and follows the stale_brief rejection's commands; its
  recovery step gets its own variable, so the follower no longer reads a prepare-edd result as a completion.
- Phase walks with delegated workers now inject the stopped worker's drift, as the fourth review's did.
- await_event must say how to wait. The cancel walk ages its first tracked launch, so the coordinator reaches the
  run through recover_overdue and cancel-requested instead of a wait-time reclaim.
- QP_WALK_SEEDS=full runs the fourth review's 21 seeds, seed 7 included; the default seed keeps the suite fast.
Round six:
- Every response a walk receives, refusals included, goes through testkit.oracle once per walk case and response
  signature (its next_action and the steps it emits): each emitted step must run from a copy of that state.
- Lab is testkit.Lab, which adds the state snapshots the oracle needs.
"""
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import testkit
from testkit import Filler, emitted_steps, oracle, static_problems

CLI = Path(__file__).with_name("plan.py")
REQ = "When the user saves changes, the system shall persist them."
SPEC = {"outcome": "Save changes", "requirements": [REQ], "acceptance": ["Given a change, When saved, Then it persists"]}
VERIFIED = {"commands": [{"command": "true", "result": "Verified", "exit_code": 0}]}
BASELINE = {"dataset": "fixture set", "graders": "accuracy", "baseline": .4, "threshold": .8, "runs": 2}
FULL_SEEDS = (0, 1, 2, 3, 4, 5, 7, 9, 11, 13, 17, 19, 23, 29, 31, 37, 41, 42, 43, 47, 53)
# Seed 7 alone plans three tasks and draws all three disciplines. Full mode adds the two-task plans seed 1 drew,
# and every other shape; the verify command runs it, so the default suite stays within its time budget.
SEEDS = FULL_SEEDS if os.environ.get("QP_WALK_SEEDS") == "full" else (7,)
ZERO = ("zero-config", "zero-failover", "zero-chain", "zero-phase", "zero-edd-note", "zero-tracked",
        "zero-edd-post-failover")
CASES = ("odd-ready", "odd-wave", "odd-escalate", "gated", "delegated", "edd", "dependency-chain", "phase-inline",
         "phase-delegated", "exhausted-with-peer", "cancel-reclaim", "edd-note", "stale-brief-complete",
         "late-failure-after-requeue", "disabled-provider-replay", "legacy-ids", *ZERO)
DELEGATED = {"delegated", "phase-delegated", "exhausted-with-peer", "cancel-reclaim", "stale-brief-complete",
             "late-failure-after-requeue", "disabled-provider-replay", "legacy-ids", *ZERO}
FAILOVER = {"exhausted-with-peer", "delegated", "zero-failover", "zero-edd-post-failover"}
EDD_ONLY = {"edd-note", "zero-edd-note", "zero-edd-post-failover"}


def available(provider, model, can=True, values=None):
    return {"providerInstanceId": provider, "canRunChildTask": can, "models": [{"id": model, "options": [
        {"id": "effort", "values": values or ["low", "medium", "high", "xhigh"]}]}]}


def route(provider, model):
    return {"provider": provider, "model": model}


CAP = {"providers": [available("p", "m1"), available("q", "m2"), available("r", "m3")]}
ROUTES = [route("p", "m1"), route("q", "m2"), route("r", "m3")]


def task(tid, **extra):
    return {"id": tid, "title": tid, "discipline": "verify-only", "requirements": [REQ],
            "checklist": [{"id": "C-1", "text": "Verify"}], "files": [tid + ".txt"], **extra}


class Lab(testkit.Lab):
    """One disposable HOME, TMPDIR and git project. Every request goes through the real CLI."""


# Response signatures the oracle already executed, per walk case; walks run in threads.
ORACLE_SEEN = set()
ORACLE_LOCK = threading.Lock()


def guided(lab, name, response, problems):
    """Check every response statically; run testkit.oracle's execution only when this case has not already
    executed a response with the same signature. A payload or target defect never hides behind a seen signature."""
    body = response if response.get("ok", True) else response["error"]
    steps = tuple((label, command, request.get("action"), request.get("status"), request.get("phase"))
                  for label, command, request in emitted_steps(response))
    signature = (name, body.get("code"), response.get("next_action") or body.get("next_action"), steps)
    with ORACLE_LOCK:
        seen = signature in ORACLE_SEEN
        ORACLE_SEEN.add(signature)
    label = f"{name}: {signature[1] or signature[2]}"
    problems += static_problems(lab, response, label) if seen else oracle(lab, response, Filler(), label=label)
    return response


def templated(command, request, values):
    """Replace each null in a request template with an observed value, as the coordinator or worker would."""
    def fill(item, field=None, path=()):
        if isinstance(item, dict):
            return {key: fill(value, key, (*path, key)) for key, value in item.items()}
        if isinstance(item, list):
            return [fill(value, field, path) for value in item]
        if item is not None:
            return item
        if len(path) > 1 and path[0] == "evidence" and field in BASELINE:
            return BASELINE[field]
        if field == "exit_code":
            return 1 if "red" in path else 0
        if field == "evidence":
            return VERIFIED if command in {"finalize", "complete"} else "Observed the expected result"
        return values[field]
    return fill(request)


def check(condition, *detail):
    if not condition:
        raise AssertionError(detail)


def legacy_shape(lab, plan_path, task_ids):
    """Rewrite claims into the shape stored before launch records: an integer count and a derived ID."""
    document = json.loads(plan_path.read_text())
    for tid in task_ids:
        entry = document["tasks"][tid]
        launches = [launch for launch in entry.pop("launches", []) if launch["worker"] == entry["worker"]]
        execution = entry["execution"]
        candidates = execution.pop("candidates", None)
        execution.pop("unusable", None)
        current = launches[-1]
        execution["launches"] = len(launches)
        if candidates is not None:
            execution["route"] = {**{key: current["candidate"].get(key) for key in ("provider", "model", "effort")},
                                  "native_option": current["candidate"].get("native_option"),
                                  "candidates": candidates}
        for field in ("run_id", "deadline_at"):
            if field in current:
                execution[field] = current[field]
    plan_path.write_text(json.dumps(document))


def walk(name, seed, root):
    rand = random.Random(seed)
    lab = Lab(root / f"{name}-{seed}")
    problems = []

    def c(command, **data):
        return guided(lab, name, lab.send(command, **data), problems)

    def refuse(code, command, **data):
        error = lab.refuse(code, command, **data)
        guided(lab, name, {"ok": False, "error": error}, problems)
        return error

    routines = [task(f"T-{n:03}", discipline=rand.choice(["verify-only", "TDD", "EDD"]))
                for n in range(1, rand.randrange(3, 5))]
    if name in {"edd", *EDD_ONLY}:
        routines[0]["discipline"] = "EDD"
        if name in EDD_ONLY:
            routines = routines[:1]
    if name in {"phase-inline", "phase-delegated", "exhausted-with-peer", "cancel-reclaim", "legacy-ids",
                "zero-tracked"}:
        for routine in routines:
            routine["discipline"] = "verify-only"
    if name in {"phase-inline", "phase-delegated", "legacy-ids"}:
        routines = routines[:2]
    if name in {"dependency-chain", "legacy-ids", "zero-chain"}:
        for i, routine in enumerate(routines[1:]):
            routine["depends"] = [routines[i]["id"]]
    delegated = name in DELEGATED
    if delegated and name not in ZERO:
        pool = ROUTES[:1] if name == "exhausted-with-peer" else ROUTES
        lab.config(fast=pool, standard=pool, deep=pool)
    options = {"spec": SPEC, "tasks": routines}
    if name == "gated":
        options = {"signals": {"hard": ["migration"]}, "spec": SPEC}
    if name in {"odd-wave", "odd-escalate"}:
        options = {"spec": {"outcome": SPEC["outcome"]}}
    r = c("init", key="sample", title="Guidance lab", **options)
    plan_path = Path(r["path"]) / "plan.json" if "path" in r else None
    workers = {}
    tracked, most_tracked = set(), 0
    injected = aged = cancelled = False

    for turn in range(100):
        action = r.get("next_action")
        if action == "complete":
            check(not problems, "the oracle found emitted steps the CLI refuses without guidance", problems[:3])
            check(name != "cancel-reclaim" or cancelled, "an overdue run must be cancelled before its requeue")
            check(name != "zero-tracked" or most_tracked >= 2, "zero-config workers must run in parallel")
            return
        if action == "await_event":
            check("End the turn" in r.get("await", {}).get("hint", ""), "await_event must say how to wait", r)
        guid = r.get("next_request")
        # A tracked native worker returns an event. Model it with the brief it was launched with.
        if guid is not None:
            command, request = guid["command"], guid["request"]
        elif workers and action == "await_event":
            task_id, brief = workers.popitem()
            command = "prepare-edd" if "prepare_edd" in brief else "complete"
            request = brief.get("prepare_edd", brief["complete"])
        else:
            raise AssertionError(("stalled with no native event or request", action, lab.trace))
        values = {"worker": f"worker-{seed}-{turn}", "coordinator": "lead", "command": "test -e fixture",
                  "result": "Observed expected outcome", "reason": "Observed incompatibility", "hard": ["migration"],
                  "test": "test_fixture", "baseline": BASELINE, "pass_rate": .95, "integration": [" task.txt "],
                  "run_id": f"run-{request.get('task_id')}-{turn}", "stopped": True, "design": "Store before returning",
                  "requirements": SPEC["requirements"], "acceptance": SPEC["acceptance"], "tasks": routines,
                  "probe": "Inspect saved fixture", "hypothesis": "Input is recoverable",
                  "criterion": "Reload exact bytes", "decision": "kill" if name == "odd-escalate" else "keep",
                  "capabilities": CAP}
        if isinstance(request.get("evidence"), dict) and "revision" in request["evidence"]:
            # A redone task observes the changed requirement, never the discarded evidence verbatim.
            values["result"] += f" at revision {request['evidence']['revision']}"
        req = templated(command, request, values)
        if command == "next" and delegated and not (injected and name == "exhausted-with-peer"):
            req.pop("worker", None)
            capabilities = CAP
            if name in ZERO:
                capabilities = {"providers": [available("disabled", "m0", can=False),
                                              available("too-high", "m0", values=["ultra"]),
                                              *rand.sample(CAP["providers"], k=len(CAP["providers"]))]}
            req.update(delegated=True, capabilities=capabilities)
            if name == "legacy-ids":
                req["worker"] = "same"
        r = c(command, **req)
        if command == "next" and "brief" in r:
            task_id = r["task"]["id"]
            brief = r["brief"]["commands"]
            workers[task_id] = brief
            if name in ZERO and r.get("dispatch"):
                check(r.get("model_policy") == "defaults", "zero-config route must say defaults were used", r)
                check(brief["complete"]["launch_id"] == r["launch_id"], "a brief must name its launch", r)
                check({candidate["provider"] for candidate in r["route"]["candidates"]} <= {"p", "q", "r"},
                      "default routes must skip disabled and out-of-range providers", r)
            if name == "phase-inline" and task_id == "T-002" and not injected:
                injected = True
                hit = c("drift", task_id=task_id, worker=r["worker"], hard=["migration"], reason="Schema changed")
                workers.pop(task_id)
                # A mutation names the same step as status: settle the running claim before any approval.
                check(hit["next_action"] == "reconcile_phase", "drift guidance skipped reconcile_phase", hit)
                r = c("orchestrate")
                check(hit["next_request"] == r["next_request"], "a mutation and status must name one step", hit, r)
            elif name in {"edd-note", "zero-edd-note"} and not injected:
                injected = True
                r = c("note", **{**brief["note"], "kind": "invariant", "text": "Keep input bytes intact"})
                offered = r["commands"]
                check("prepare_edd" in offered and "complete" not in offered,
                      "a note before the EDD baseline must offer prepare-edd, not complete", offered)
                r = c("prepare-edd", **templated("prepare-edd", offered["prepare_edd"], values))
                r = c("complete", **templated("complete", r["commands"]["complete"], values))
            elif r.get("dispatch") and name in FAILOVER and not injected:
                injected = True
                r = c("delegate", action="launch-failed", task_id=task_id, candidate=r["route"],
                      launch_id=r["launch_id"], failure="quota")
                if r["dispatch"]:
                    workers[task_id] = r["brief"]["commands"]
                    # The replaced worker still reports. Its rejection names the steps of the launch that replaced it.
                    prior = templated("complete", brief["complete"], values)
                    if "prepare_edd" in brief:
                        prior["evidence"].update(BASELINE)
                    stale = refuse("stale_brief", "complete", **prior)
                    check(stale["commands"]["complete"]["launch_id"] == r["launch_id"],
                          "a stale brief's rejection must name the current template", stale)
                    if name == "zero-edd-post-failover":
                        recovery = stale["commands"]
                        check(list(recovery)[0] == "prepare_edd", "recovery must save the baseline first", recovery)
                        r = c("prepare-edd", **templated("prepare-edd", recovery["prepare_edd"], values))
                        r = c("complete", **templated("complete", r["commands"]["complete"], values))
                        workers.pop(task_id)
                        if r.get("next_request") is None and r.get("next_action") != "complete":
                            r = c("orchestrate")
                else:
                    workers.pop(task_id)
                    guidance = r["next_request"] or {}
                    check(guidance.get("request", {}).get("action") == "requeue"
                          and guidance["request"]["task_id"] == task_id,
                          "an exhausted claim must be requeued before other work is dispatched", r)
            elif name in {"phase-delegated", "zero-phase"} and task_id == "T-002" and not injected:
                injected = True
                c("drift", task_id=task_id, worker=r["worker"], coordinator="lead", stopped=True, hard=["migration"],
                  reason="Schema changed")
                workers.pop(task_id)
                r = c("orchestrate")
            elif r.get("dispatch") and name == "stale-brief-complete" and not injected:
                injected = True
                old = brief
                r = c("delegate", action="launch-failed", task_id=task_id, candidate=r["route"],
                      launch_id=r["launch_id"], failure="rate_limit")
                workers[task_id] = r["brief"]["commands"]
                stale = refuse("stale_brief", "complete", **templated("complete", old["complete"], values))
                check(stale["commands"]["complete"]["launch_id"] == r["launch_id"],
                      "a stale brief's rejection must name the current template", stale)
            elif r.get("dispatch") and name == "late-failure-after-requeue" and not injected:
                injected = True
                c("orchestrate", action="requeue", coordinator="lead", task_id=task_id, worker=r["worker"],
                  stopped=True, reason="Native launch stopped")
                workers.pop(task_id)
                before = lab.deferrals()
                refuse("stale_launch", "delegate", action="launch-failed", task_id=task_id,
                           candidate=r["route"], launch_id=r["launch_id"], failure="quota")
                check(lab.deferrals() == before, "a rejected report must not defer a model")
                r = c("orchestrate")
            elif r.get("dispatch") and name == "disabled-provider-replay" and not injected:
                injected = True
                head = r["route"]["provider"]
                cap = {"providers": [available(p["providerInstanceId"], p["models"][0]["id"],
                                               can=p["providerInstanceId"] != head) for p in CAP["providers"]]}
                moved = c("next", task_id=task_id, delegated=True, coordinator="lead", parallel=True, capabilities=cap)
                check(moved["dispatch"] and moved["route"]["provider"] != head
                      and moved["launch_id"] != r["launch_id"], "replay must leave a disabled provider", moved)
                workers[task_id] = moved["brief"]["commands"]
                failed = c("delegate", action="launch-failed", task_id=task_id, candidate=moved["route"],
                           launch_id=moved["launch_id"], failure="other")
                check(not failed["dispatch"] or failed["route"]["provider"] not in {head, moved["route"]["provider"]},
                      "a fallback must skip a provider the last catalog disabled", failed)
                if failed["dispatch"]:
                    workers[task_id] = failed["brief"]["commands"]
                else:
                    workers.pop(task_id)
                r = failed
            elif r.get("dispatch") and name == "legacy-ids" and task_id == "T-002" and not injected:
                injected = True
                first = json.loads(plan_path.read_text())["tasks"]["T-001"]
                legacy_shape(lab, plan_path, ["T-001", "T-002"])
                # A worker launched before launch IDs existed holds a brief that names none.
                workers["T-002"]["complete"].pop("launch_id")
                status = c("orchestrate")
                ids = {entry["id"]: entry.get("launch_id") for entry in status["active"]}
                check(ids["T-002"] != "same-l1", "a legacy ID shared by two tasks must not key a native launch", ids)
                # T-001's finished run cannot be attached to T-002, whatever their legacy IDs derive to.
                refuse("run_mismatch", "orchestrate", action="track", coordinator="lead", task_id="T-002",
                           worker="same", launch_id=ids["T-002"], run_id=first["launches"][0]["run_id"])
                r = status
        if command == "prepare-edd":
            workers[req["task_id"]] = r["commands"]
            if delegated and r["next_request"] is None:
                r = c("orchestrate")
        if command == "orchestrate" and req.get("action") == "track":
            tracked.add(req["task_id"])
            most_tracked = max(most_tracked, len(tracked))
            if name == "cancel-reclaim" and not aged:
                aged = True
                document = json.loads(plan_path.read_text())
                document["tasks"][req["task_id"]]["launches"][-1]["deadline_at"] = "2000-01-01T00:00:00+00:00"
                plan_path.write_text(json.dumps(document))
                r = c("orchestrate")
        if command == "complete":
            tracked.discard(req["task_id"])
            workers.pop(req["task_id"], None)
            if r.get("next_request") is None and r.get("next_action") != "complete":
                r = c("orchestrate")
        if command == "orchestrate" and req.get("action") == "cancel-requested":
            check(name == "cancel-reclaim" and aged, "a worker within its deadline is awaited, not cancelled", lab.trace)
            # A native completion event confirms the cancellation before the coordinator requeues.
            r = c("orchestrate", **{key: req[key] for key in ("key", "storage", "task_id", "worker", "run_id",
                                                              "coordinator")},
                  action="requeue", stopped=True, reason="Native cancellation event received")
            workers.pop(req["task_id"], None)
            tracked.discard(req["task_id"])
            delegated = False
            cancelled = True
        if command == "orchestrate" and req.get("action") == "requeue":
            workers.pop(req["task_id"], None)
            tracked.discard(req["task_id"])
            if name in {"phase-delegated", "exhausted-with-peer", "zero-phase"}:
                delegated = False
    raise AssertionError(("transition limit", lab.trace))


class GuidanceWalks(unittest.TestCase):
    def test_every_guided_request_succeeds_from_every_start_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            jobs = [(name, seed) for name in CASES for seed in SEEDS]

            def run(job):
                try:
                    walk(*job, root)
                    return None
                except Exception as exc:  # A crash in a walk is a failed walk, reported with the rest.
                    return job, type(exc).__name__, exc.args
            with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2)) as pool:
                failures = [result for result in pool.map(run, jobs) if result]
        summary = f"{len(jobs) - len(failures)}/{len(jobs)} walks complete, {len(ORACLE_SEEN)} response signatures checked"
        if SEEDS == FULL_SEEDS:
            sys.stderr.write(summary + "\n")
        self.assertEqual(failures, [], summary + "\n" + "\n".join(
            json.dumps(failure, ensure_ascii=False, default=str)[:1500] for failure in failures))


if __name__ == "__main__":
    unittest.main()
