"""Resolve optional delegation against a caller-provided runtime catalog."""
import json
from pathlib import Path

import plan_launch as launches
from plan_domain import (
    EFFORTS, NORMAL_TIERS, choice, disjoint, explicit_record, flag, get_task, items, kind_error, next_task, obj,
    require, require_coordinator, string, task_brief, unmet,
)
from plan_store import PlanError

TIERS = NORMAL_TIERS | {"ultra"}
ROLE_DEFAULTS = {"microplan": ("standard", "medium"), "implement": ("standard", "medium"),
                 "validate": ("deep", "high"), "orchestrate": ("deep", "high")}
# Option IDs that T3 providers use for reasoning effort, in lookup order.
EFFORT_OPTIONS = ("effort", "reasoningEffort", "reasoning", "reasoning_effort", "thought_level", "variant")
RETRY_SECONDS = {"quota": 7200, "rate_limit": 900, "other": 900}
# The effort each tier runs at by default: fast for verify-only implementers, the rest from ROLE_DEFAULTS and ultra.
TIER_EFFORTS = {"fast": "low", "standard": "medium", "deep": "high", "ultra": "xhigh"}


def candidates(catalog, mappings, tier, effort, exclude=(), native=None):
    result = []
    seen = set()
    for pool in ("primary", "fallback"):
        for entry in mappings.get(tier, {}).get(pool, []):
            route = entry["provider"], entry["model"]
            if route not in catalog or route in exclude or route in seen:
                continue
            supported = catalog[route]
            if requested := entry.get("effort"):
                allowed = [requested] if requested in supported else []
            else:
                allowed = [level for level in EFFORTS[:EFFORTS.index(effort) + 1] if level in supported]
            if not allowed:
                continue
            seen.add(route)
            candidate = {"provider": route[0], "model": route[1], "effort": allowed[-1], "pool": pool}
            if option := (native or {}).get(route):
                candidate["native_option"] = {"id": option, "value": allowed[-1]}
            result.append(candidate)
    return result


def models_path():
    return Path.home() / ".config/quantum-planning/models.json"


def default_pools(catalog, level, exclude=()):
    """The pools of a tier models.json does not name, for a role that runs at level and may not use exclude.

    The primary pool is the first catalog model that runs at level, preferring one that supports that exact level over
    one that only reaches a lower level. The fallback pool is the first such model on another provider, when the
    catalog has one, so the policy passes the same rule a saved map must. Excluded models never count, so excluding
    one moves the pool to the next eligible model instead of emptying it.
    """
    allowed = set(EFFORTS[:EFFORTS.index(level) + 1])
    fits = sorted((route for route, supported in catalog.items() if supported & allowed and route not in exclude),
                  key=lambda route: level not in catalog[route])
    primary = fits[:1]
    fallback = [route for route in fits if route[0] != primary[0][0]][:1] if primary else []
    return {pool: [{"provider": provider, "model": model} for provider, model in routes]
            for pool, routes in (("primary", primary), ("fallback", fallback))}


def default_tiers(catalog, efforts=None):
    """Every tier's default pools at its own effort, or at the effort efforts names for it."""
    return {name: default_pools(catalog, level) for name, level in {**TIER_EFFORTS, **(efforts or {})}.items()}


def models_template(catalog, tier=None, effort=None):
    """A models.json that routes every tier the catalog can run, with placeholders for a tier it cannot.

    It is the default policy written out, so saving it unchanged routes exactly as the defaults do; the tier that
    failed to route uses the effort it was asked for.
    """
    tiers = default_tiers(catalog, {tier: effort} if tier else None)
    for pools in tiers.values():
        pools["primary"] = pools["primary"] or [{"provider": "<providerInstanceId>", "model": "<model id>"}]
    return {"version": 1, "tiers": tiers}


def models_state():
    if not models_path().is_file():
        return "missing"
    try:
        model_config()
    except PlanError:
        return "invalid"
    return "valid"


def model_config():
    path = models_path()
    if not path.is_file():
        return {}
    try:
        with path.open(encoding="utf-8") as file:
            document = obj(json.load(file), "models.json", {"version", "tiers"})
        # Version 1 is the only format, so an omitted version means it.
        require(document.get("version", 1) == 1, "models.json version must be 1.")
        tiers = obj(document.get("tiers"), "tiers", TIERS)
        for tier, pools in tiers.items():
            obj(pools, tier, {"primary", "fallback", "allow_shared_provider"})
            allow_shared_provider = flag(pools, "allow_shared_provider")
            providers = {}
            for pool in ("primary", "fallback"):
                providers[pool] = set()
                for entry in items(pools.get(pool, []), pool):
                    model = obj(entry, "model", {"provider", "model", "effort"})
                    if "effort" in model:
                        choice(model["effort"], EFFORTS, "effort")
                    providers[pool].add(string(model.get("provider"), "provider"))
                    string(model.get("model"), "model")
            require(allow_shared_provider or not providers["primary"] & providers["fallback"],
                    f"Use a different fallback provider for {tier}.")
        return tiers
    except (OSError, ValueError, PlanError, RecursionError) as exc:
        raise PlanError("model_config_error", f"Cannot load model map at {path}: {exc}",
                        **getattr(exc, "details", {})) from exc


# The minimum shape of T3 orchestrator_capabilities, as references/delegation.md shows it; errors about capabilities
# carry it as expected_shape.
CAPABILITIES_SHAPE = {"providers": [{"providerInstanceId": "codex", "canRunChildTask": True, "models": [
    {"id": "gpt-6.2-sol", "options": [{"id": "reasoningEffort", "values": ["low", "medium", "high"]}]}]}]}
CAPABILITIES_HINT = ("Send capabilities as the raw object T3 orchestrator_capabilities returned this turn, unchanged; "
                     "expected_shape shows the fields the CLI reads (references/delegation.md).")


def capability_routes(value):
    """Translate T3 orchestrator_capabilities into catalog entries, the providers T3 disabled, and every route it lists.
    A provider or model entry the CLI cannot read is refused with its dotted path, never skipped."""
    try:
        return read_capabilities(value)
    except PlanError as exc:
        exc.details["expected_shape"] = CAPABILITIES_SHAPE
        exc.details["hint"] = " ".join(filter(None, (exc.details.get("hint"), CAPABILITIES_HINT)))
        raise


def read_capabilities(value):
    routes, disabled, listed = [], set(), set()
    for index, provider in enumerate(items(obj(value, "capabilities").get("providers"), "capabilities.providers")):
        at = f"capabilities.providers[{index}]"
        obj(provider, at)
        instance = string(provider.get("providerInstanceId"), f"{at}.providerInstanceId", single_line=True)
        if type(provider.get("canRunChildTask")) is not bool:
            kind_error(provider.get("canRunChildTask"), f"{at}.canRunChildTask", ["boolean"])
        if not provider["canRunChildTask"]:
            disabled.add(instance)
            continue
        for position, model in enumerate(items(provider.get("models", []), f"{at}.models")):
            where = f"{at}.models[{position}]"
            obj(model, where)
            model_id = string(model.get("id"), f"{where}.id", single_line=True)
            listed.add((instance, model_id))
            options = {}
            for number, option in enumerate(items(model.get("options", []), f"{where}.options")):
                obj(option, f"{where}.options[{number}]")
                options[string(option.get("id"), f"{where}.options[{number}].id")] = (number, option)
            name = next((name for name in EFFORT_OPTIONS if name in options), None)
            if name is None:
                # A model without an effort control runs at its own level, so any requested effort fits.
                routes.append({"provider": instance, "model": model_id, "efforts": list(EFFORTS)})
                continue
            number, option = options[name]
            at = f"{where}.options[{number}].values"
            values = [string(value, f"{at}[{index}]") for index, value in enumerate(items(option.get("values"), at))]
            if efforts := [effort for effort in EFFORTS if effort in values]:
                routes.append({"provider": instance, "model": model_id, "efforts": efforts, "option": name})
    return routes, disabled, listed


def undeferred(catalog, store):
    """Drop the routes a recent launch failure deferred, so only launchable routes remain."""
    for deferred in store.deferred_models():
        catalog.pop(deferred, None)
    return catalog


def runtime_catalog(data):
    """Merge available with T3 capabilities. T3 decides for every route it lists and every provider it disables."""
    routes, disabled, listed = capability_routes(data["capabilities"]) if "capabilities" in data else ([], set(), set())
    catalog, native = {}, {}
    for source, entries in (("available", items(data.get("available", []), "available")), ("capabilities", routes)):
        for item in entries:
            entry = obj(item, "available model", {"provider", "model", "efforts", "option"})
            key = (string(entry.get("provider"), "provider"), string(entry.get("model"), "model"))
            efforts = {choice(effort, EFFORTS, "effort") for effort in items(entry.get("efforts", []), "efforts")}
            option = string(entry["option"], "option", single_line=True) if "option" in entry else None
            # A supplement adds only routes T3 omits; it never revives a disabled provider or an unusable model.
            if source == "available" and (key[0] in disabled or key in listed):
                continue
            catalog[key] = efforts
            native.pop(key, None)
            if option:
                native[key] = option
    return catalog, native


def role_plan(plan, data, task, role=None):
    """The delegation mode and the roles to resolve. next, delegate and launch-failed all route through it."""
    mode, roles = roles_for(plan, data, task)
    if role is None:
        return mode, roles
    if task and role == "implement" and role not in roles:
        # Delegating an implementer is the coordinator's call; the thresholds only recommend it.
        mode, roles = ("single" if mode == "inline" else mode), {**roles, "implement": False}
    require(role in roles, "Delegation threshold is not met for this role.", "not_eligible")
    return mode, {role: roles[role]}


def roles_for(plan, data, task):
    if task is None:
        scope = choice(data.get("scope"), {"orchestrate", "final-validation"}, "scope")
        if scope == "orchestrate":
            parallel = parallel_tasks(plan, data)
            return ("parallel" if len(parallel) >= 2 else "single"), {"orchestrate": len(parallel) >= 3}
        require(plan["strategy"] == "SDD" and plan["signals"]["hard"] and plan["phase"] == "validation",
                "Final SDD validation is available after all tasks finish.", "wrong_phase")
        return "single", {"validate": True}
    policy = task["delegation"]
    parallel = parallel_tasks(plan, data, include=task)
    context_inline = len(task["files"]) <= 3 and policy["context_bound"]
    roles = {}
    mode = "inline"
    if not context_inline:
        if len(parallel) >= 2:
            mode = "parallel"
            roles["implement"] = False
        elif policy["context_percent"] > 40:
            mode = "single"
            roles["implement"] = False
    intense = len(policy["hard"]) >= 2 or policy["modules"] >= 3
    if intense and not context_inline:
        roles.update(microplan=True, implement=True)
    if task["discipline"] == "EDD" or policy["hard"]:
        roles["validate"] = False
    if len(task["checklist"]) > 8 or policy["unknown_steps"]:
        roles.setdefault("microplan", False)
    if task["discipline"] == "EDD" and policy["new_agentic_edd"] and not intense:
        roles["microplan"] = True
    if mode == "inline" and roles:
        mode = "single"
    return mode, roles


def parallel_tasks(plan, data, include=None):
    if plan["phase"] != "ready":
        return []
    pending = [task for task in plan["tasks"].values() if task["status"] == "pending" and not unmet(plan, task)]
    active = [task for task in plan["tasks"].values() if task["status"] == "in_progress" and task is not include]
    if "parallel_candidates" in data:
        ids = items(data["parallel_candidates"], "parallel_candidates")
        for index, tid in enumerate(ids):
            string(tid, f"parallel_candidates[{index}]")
        pending = [task for task in pending if task["id"] in ids]
    selected = [include] if include else []
    for task in pending:
        policy = task["delegation"]
        if task is not include and task["files"] and not (len(task["files"]) <= 3 and policy["context_bound"]) and all(
            disjoint(task, existing) for existing in [*selected, *active]
        ):
            selected.append(task)
    return selected


def implementer_models(plan, scope):
    """The models that implement a scope: a task's explicit record from its current attempt plus its launched routes.

    Both count, so a record naming another route cannot free the launched one for the validator. final-validation
    covers every task, so its validator stays independent of every implementer.
    """
    tasks = list(plan["tasks"].values()) if scope == "final-validation" else [
        plan["tasks"][scope]] if scope in plan["tasks"] else []
    models = set()
    for task in tasks:
        record = plan["delegation_records"].get(f"{task['id']}/implement")
        if record and explicit_record(record, task) and (actual := record.get("actual")):
            models.add((actual["provider"], actual["model"]))
        models |= launches.launched_routes(task)
    return models


def validator_models(plan, scope):
    actual = plan["delegation_records"].get(f"{scope}/validate", {}).get("actual")
    return {(actual["provider"], actual["model"])} if actual else set()


def resolve_roles(plan, data, task, scope, roles, role, store):
    """Resolve each role against the runtime catalog. Return (resolved, None) or (None, {"reason", ...}).

    Tiers models.json names come from it; every other tier comes from default_tiers, and each role says which.
    """
    records, slots = plan["delegation_records"], plan["ultra_slots"]
    implemented = implementer_models(plan, scope)
    if "implementer" in data:
        model = obj(data["implementer"], "implementer", {"provider", "model"})
        implemented.add((string(model.get("provider"), "provider"), string(model.get("model"), "model")))
    validated = validator_models(plan, scope)
    catalog, native = runtime_catalog(data)
    if not flag(data, "supported", bool(catalog)) or not catalog:
        return None, {"reason": "runtime unavailable"}
    try:
        undeferred(catalog, store)
    except PlanError as exc:
        return None, {"reason": str(exc)}
    try:
        configured = model_config()
    except PlanError as exc:
        return None, {"reason": str(exc), **exc.details, "models_path": str(models_path()),
                      "template": models_template(catalog)}

    def routed(tier, level, exclude):
        pools = configured[tier] if tier in configured else default_pools(catalog, level, exclude)
        return candidates(catalog, {tier: pools}, tier, level, exclude, native)

    resolved = {}
    for name, use_ultra in roles.items():
        tier, effort = ROLE_DEFAULTS[name]
        if name == "implement" and task and task["discipline"] == "verify-only" and task["delegation"]["context_percent"] <= 40:
            tier, effort = "fast", "low"
        if task and (preference := task["delegation"].get("roles", {}).get(name)):
            tier, effort = preference["tier"], preference["effort"]
        fallback = None
        role_key = f"{scope}/{name}"
        # A validator never runs on an implementer's model, and an implementer never on the validator's.
        exclude = implemented if name == "validate" else validated if name == "implement" else ()
        eligible = False
        if use_ultra:
            ultra = routed("ultra", "xhigh", exclude)
            eligible = bool(ultra and (role_key in slots or len(slots) < plan.get("ultra_limit", 2)))
            deep = routed("deep", "high", exclude)
            if eligible and role == name:
                slots[role_key] = {field: ultra[0][field] for field in ("provider", "model", "effort", "pool")}
                # The deep pool backs ultra the way it does when ultra is ineligible, so a failed launch still routes.
                tier, effort = "ultra", "xhigh"
                taken = {(model["provider"], model["model"]) for model in ultra}
                models = [*ultra, *(model for model in deep if (model["provider"], model["model"]) not in taken)]
            else:
                tier, effort = "deep", "high"
                fallback = "deep" if not eligible else None
                models = deep
        else:
            models = routed(tier, effort, exclude)
        resolved[name] = {"tier": tier, "effort": effort, "candidates": models, "ultra_eligible": eligible,
                          "delegation_fallback": ("inline" if not models and not (eligible and not role) else fallback),
                          "policy": "models.json" if tier in configured else "defaults"}
        if role == name:
            records[f"{role_key}/resolved"] = resolved[name]
        if fallback or not models and not eligible:
            records[f"{role_key}/routing"] = {
                "delegation_fallback": resolved[name]["delegation_fallback"],
                "tier": tier,
            }
    return resolved, None


def unusable_routes(pool, data):
    """The pool routes the request's catalog rules out now, as [provider, model] pairs.

    A provider it disables, a model it lists without a launchable effort, and a model it lists without the
    candidate's effort are out. A model it omits stays usable: T3 lists a short set of models, so absence is no refusal.
    """
    catalog, _ = runtime_catalog(data)
    _, disabled, listed = capability_routes(data["capabilities"]) if "capabilities" in data else ([], set(), set())
    out = []
    for candidate in pool:
        key = launches.route_key(candidate)
        if key[0] in disabled or key in catalog and candidate["effort"] not in catalog[key] or key in listed - catalog.keys():
            out.append(list(key))
    return out


def blocked_now(plan, task, store):
    return launches.blocked_routes(task, store.deferred_models(), validator_models(plan, task["id"]))


def claim_dispatch(plan, task, store):
    """The claim's dispatch view; a launch to start now comes with the brief issued for it."""
    view = launches.dispatch_view(task, blocked_now(plan, task, store) if task["execution"].get("candidates") else set())
    if view["dispatch"]:
        view.update(worker=task["worker"], brief=task_brief(plan, task, commands=True))
        if policy := task["execution"].get("model_policy"):
            view["model_policy"] = policy
        if policy == "defaults":
            view["model_policy_note"] = ("models.json sets no policy for this tier, so the route uses defaults derived "
                                         "from capabilities: the best effort-compatible model first, then a fallback "
                                         "on another provider when one exists. Save a tier in models.json only to "
                                         "override them.")
    return view


def route_claim(plan, data, task, result, store):
    """Resolve a new delegated claim's candidate pool, or raise no_route so the claim rolls back."""
    _, roles = role_plan(plan, data, task, "implement")
    resolved, failure = resolve_roles(plan, data, task, task["id"], roles, "implement", store)
    entry = (resolved or {}).get("implement", {})
    if entry.get("candidates"):
        return entry["candidates"], entry["policy"]
    inline = {"key": plan["key"], "task_id": task["id"], "worker": result["worker"],
              "coordinator": data["coordinator"], "parallel": True}
    details = dict(failure or unrouted(entry, data, store))
    cause = details.pop("hint", None)
    hint = (f"{cause} " if cause else "") + "Send next with request to claim the task inline, then follow its brief."
    if "template" in details:
        hint += " To delegate later, save template at models_path."
    raise PlanError("no_route", "No configured model can run this task now. Run it inline instead.",
                    task_id=task["id"], **details, request=inline, next_request={"command": "next", "request": inline},
                    hint=hint)


def claim_and_route(plan, data, *, store):
    """Claim like next; a delegated claim also issues or replays its launch and says whether to launch it now.

    The first delegated response resolves the attempt's candidate pool and issues its first launch, so a repeated
    next returns that launch. A replay records the catalog it carries as the attempt's explicit availability and
    moves an unlaunched route off anything that now blocks it. A new claim that cannot be routed raises no_route,
    so the transaction rolls back.
    """
    sent = "capabilities" in data or "available" in data
    require(not sent or flag(data, "delegated"), "A runtime catalog routes only delegated claims.",
            hint="Add delegated: true with task_id and coordinator, or drop capabilities and available.")
    result, changed = next_task(plan, data)
    if not flag(data, "delegated") or "worker" not in result:
        return result, changed
    task = plan["tasks"][result["task"]["id"]]
    execution = task.get("execution", {})
    # next reports a change only when it made a new claim; a replay returns the held claim unchanged.
    if execution.get("mode") == "delegated" and changed:
        if sent:
            pool, policy = route_claim(plan, data, task, result, store)
            execution.update(candidates=pool, unusable=[], model_policy=policy)
            launches.mint(plan, task, store.key, pool[0])
        else:
            # A launch without a route names no model to start, so a new delegated claim needs the runtime catalog.
            # Raising rolls the claim back.
            request = {field: value for field, value in data.items() if field != "storage"}
            raise PlanError("invalid_request", "A delegated claim needs capabilities, the runtime catalog it routes on.",
                            field="capabilities", expected=["object"], found="missing",
                            expected_shape=CAPABILITIES_SHAPE,
                            next_request={"command": "next", "request": {**request, "capabilities": None}},
                            hint=CAPABILITIES_HINT + " To run the task inline instead, drop delegated and send worker.")
    elif execution.get("candidates") is not None:
        if sent and (verdict := unusable_routes(execution["candidates"], data)) != execution.get("unusable"):
            execution["unusable"] = verdict
            changed = True
        changed = launches.reroute(plan, task, store.key, blocked_now(plan, task, store)) or changed
    if execution.get("mode") != "delegated":
        return {**result, **launches.dispatch_view(task, set())}, changed
    return {**result, "brief": task_brief(plan, task, commands=True), **claim_dispatch(plan, task, store)}, changed


def unrouted(resolved, data, store):
    """Say why the effective policy yields no candidate, with a template unless models.json already lists the tier."""
    path = models_path()
    tier = resolved["tier"]
    template = models_template(undeferred(runtime_catalog(data)[0], store), tier, resolved["effort"])
    configured = model_config()
    if tier not in configured:
        return {"reason": f"No undeferred model in the runtime catalog runs the {tier} tier at {resolved['effort']} "
                          "effort.", "models_path": str(path), "template": template}
    if not any(configured[tier].get(pool) for pool in ("primary", "fallback")):
        return {"reason": f"{path} has no models in the {tier} tier.", "models_path": str(path), "template": template}
    return {"reason": f"No {tier} model in {path} is in the runtime catalog at a supported effort and undeferred.",
            "models_path": str(path)}


def tracked_recovery(plan, task, launch, failure, seconds):
    """The requests that recover a tracked run that failed: defer its model on quota or rate_limit, then requeue.

    judge compared the report's candidate with the launch first, so the model deferred is the one the run used.
    """
    owner = plan.get("orchestration") or {}
    commands = {"orchestrate": {"key": plan["key"], "action": "requeue", "coordinator": owner.get("id"),
                                "task_id": task["id"], "worker": task["worker"], "run_id": launches.run_of(task),
                                "stopped": None, "reason": None}}
    hint = "Once the run stopped, send commands.orchestrate with stopped: true and the observed reason."
    if failure in {"quota", "rate_limit"} and (route := launch["candidate"]):
        commands["delegate"] = {"key": plan["key"], "action": "defer", "task_id": task["id"], "role": "implement",
                                "candidate": {"provider": route["provider"], "model": route["model"]},
                                "failure": failure, "retry_after_seconds": seconds}
        hint = "Send commands.delegate to defer the run's model, then commands.orchestrate with stopped: true " \
               "and the observed reason once the run stopped."
    return {"commands": commands, "hint": hint}


def replay(plan, task):
    """The next request that moves a held delegated claim off a route blocked since its launch was issued."""
    owner = plan.get("orchestration") or {}
    return {"command": "next", "request": {"key": plan["key"], "task_id": task["id"], "delegated": True,
                                           "coordinator": owner.get("id"), "parallel": True}}


def launch_failed(plan, task, data, reported, failure, seconds, store):
    """Report a claim's failed launch. The ledger judges it before the deferral or any other write."""
    try:
        launch, target = launches.named(plan, task, ("delegate", "launch-failed"), data, candidate=reported,
                                        failure=failure)
    except PlanError as exc:
        if exc.code == "launch_tracked":
            exc.details.update(tracked_recovery(plan, task, launches.find(task, data["launch_id"]), failure, seconds))
        raise
    result = {"candidate": reported, "failure": failure}
    if target is None:
        # A resent report changes nothing: the deferral it caused and the claim's current launch stand. A deferral
        # since then may block that launch's route, so it is offered only if still usable; otherwise replay next.
        result.update(deferred_until_unix=launches.deferral(launch), **claim_dispatch(plan, task, store))
        if launches.stranded(task, blocked_now(plan, task, store)):
            result.update(next_action="reconcile_launch", next_request=replay(plan, task))
        return result, False
    execution = task["execution"]
    # The deferral store is written outside the plan and never rolled back, so the sent catalog is parsed first:
    # a malformed one rejects the report with nothing written.
    sent = "capabilities" in data or "available" in data
    unusable = unusable_routes(execution.get("candidates", []), data) if sent else None
    until = store.defer_model(launches.route_key(reported), seconds)
    launches.record_failure(launch, target, kind=failure, candidate=reported, retry_after_seconds=seconds,
                            deferred_until_unix=until)
    if unusable is not None:
        execution["unusable"] = unusable
    if execution.get("candidates") is not None:
        launches.advance(plan, task, store.key, blocked_now(plan, task, store))
    return {**result, "deferred_until_unix": until, **claim_dispatch(plan, task, store)}, True


def delegate(plan, data, *, store):
    action = choice(data.get("action", "resolve"), ACTIONS, "action")
    if "coordinator" in data:
        # Optional here: a coordinator that sends its ID anyway must be the registered one.
        require_coordinator(plan, data["coordinator"])
    if action == "launch-failed":
        data = {"role": "implement", **data}
    return ACTIONS[action](plan, data, store)


def authorize_ultra(plan, data, store):
    count = data.get("slots")
    require(type(count) is int and count > 2, "Provide the user-authorized total number of ultra roles.")
    require(count >= len(plan["ultra_slots"]), "The limit cannot drop below roles already assigned.")
    plan["ultra_limit"] = count
    return {"ultra_limit": count}, True


def subject(plan, data):
    """The task or scope a request is about, its role, and the candidate pool of the task's current delegated claim."""
    task = get_task(plan, data) if "task_id" in data else None
    scope = task["id"] if task else choice(data.get("scope"), {"orchestrate", "final-validation"}, "scope")
    role = choice(data.get("role"), ROLE_DEFAULTS, "role") if "role" in data else None
    pool = task.get("execution", {}).get("candidates", []) if task and role == "implement" and task["status"] == "in_progress" else []
    return task, scope, role, pool


def failure_report(data, role, failures):
    """The candidate, failure kind and retry delay of a defer or launch-failed request."""
    require(role is not None, "Defer a candidate for a specific role.")
    # Accept a whole route or candidate entry so callers can pass back what they received.
    candidate = obj(data.get("candidate"), "candidate")
    reported = {"provider": string(candidate.get("provider"), "provider"),
                "model": string(candidate.get("model"), "model")}
    failure = choice(data.get("failure"), failures, "failure")
    seconds = data.get("retry_after_seconds", RETRY_SECONDS[failure])
    require(type(seconds) is int and 0 < seconds <= 31 * 24 * 3600,
            "Provide retry_after_seconds between 1 second and 31 days.")
    return reported, failure, seconds


def resolved_candidate(plan, scope, role, pool, reported):
    """The role's candidates last resolved for scope, after checking that the reported one is among them."""
    resolved = plan["delegation_records"].get(f"{scope}/{role}/resolved", {}).get("candidates", [])
    require(any(launches.route_key(item) == launches.route_key(reported) for item in [*pool, *resolved]),
            "Defer only a candidate returned for this role.", "not_resolved")
    return resolved


def defer(plan, data, store):
    _, scope, role, pool = subject(plan, data)
    reported, failure, seconds = failure_report(data, role, {"quota", "rate_limit"})
    resolved_candidate(plan, scope, role, pool, reported)
    until = store.defer_model(launches.route_key(reported), seconds)
    return {"candidate": reported, "failure": failure, "deferred_until_unix": until}, False


def report_failed_launch(plan, data, store):
    task, scope, role, pool = subject(plan, data)
    reported, failure, seconds = failure_report(data, role, RETRY_SECONDS)
    if task and role == "implement":
        return launch_failed(plan, task, data, reported, failure, seconds, store)
    resolved = resolved_candidate(plan, scope, role, pool, reported)
    until = store.defer_model(launches.route_key(reported), seconds)
    deferred = store.deferred_models()
    return {"candidate": reported, "failure": failure, "deferred_until_unix": until,
            "route": launches.route_view([item for item in resolved if launches.route_key(item) not in deferred])}, False


def record(plan, data, store):
    task, scope, role, pool = subject(plan, data)
    require(role is not None, "Record the result for a specific role.")
    records, slots = plan["delegation_records"], plan["ultra_slots"]
    launch = None
    if task and (role == "implement" or "launch_id" in data):
        # A record names the launch that ran, so one from a replaced or requeued launch is refused like any report.
        launch, _ = launches.named(plan, task, ("delegate", "record"), data)
    actual = obj(data.get("actual", {}), "actual", {"provider", "model", "effort"})
    reason = data.get("reason")
    if actual:
        string(actual.get("provider"), "provider")
        string(actual.get("model"), "model")
        choice(actual.get("effort"), EFFORTS, "effort")
        resolved = records.get(f"{scope}/{role}/resolved", {})
        require(any(all(model.get(field) == actual[field] for field in ("provider", "model", "effort"))
                    for model in [*resolved.get("candidates", []), *pool]),
                "Resolve this role with the actual runtime catalog before recording a candidate.", "not_resolved")
        if resolved.get("tier") == "ultra":
            require(f"{scope}/{role}" in slots, "This role has no ultra reservation.", "not_resolved")
        actual_model = actual["provider"], actual["model"]
        # Independence holds on the effective routes: a record, or else the route the claim launched.
        if role == "validate":
            require(actual_model not in implementer_models(plan, scope),
                    "The validator must use a different model from the implementer.")
        elif role == "implement":
            require(actual_model not in validator_models(plan, scope),
                    "The validator must use a different model from the implementer.")
    else:
        string(reason, "inline fallback reason")
    event = {"actual": actual, "delegation_fallback": None if actual else "inline", "reason": reason}
    if task:
        # A record speaks for the attempt that made it, or the next one while none runs; completion of a later
        # attempt, or of another launch of this one, replaces it.
        event["attempt"] = launches.attempt_number(task)
    if launch:
        event["launch_id"] = launch["id"]
    records[f"{scope}/{role}"] = event
    return event, True


def resolve(plan, data, store):
    task, scope, role, _ = subject(plan, data)
    records, slots = plan["delegation_records"], plan["ultra_slots"]
    mode, roles = role_plan(plan, data, task, role)
    resolved, failure = resolve_roles(plan, data, task, scope, roles, role, store)
    if failure:
        records[f"{scope}/routing"] = {"delegation_fallback": "inline", "reason": failure["reason"]}
        return {"mode": "inline", **failure, **records[f"{scope}/routing"]}, True
    inline = not any(entry["candidates"] or entry["ultra_eligible"] for entry in resolved.values())
    return {"mode": "inline" if inline else mode, "roles": resolved,
            "ultra_remaining": max(0, plan.get("ultra_limit", 2) - len(slots))}, bool(resolved)


# Every delegate action and its handler; plan.HANDLERS lists them for the launch-scope tests.
ACTIONS = {"resolve": resolve, "record": record, "defer": defer, "launch-failed": report_failed_launch,
           "authorize_ultra": authorize_ultra}
