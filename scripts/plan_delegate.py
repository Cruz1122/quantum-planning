"""Resolve optional delegation against a caller-provided runtime catalog."""
from qp.routing import (
    TIERS, ROLE_DEFAULTS, EFFORT_OPTIONS, RETRY_SECONDS, TIER_EFFORTS, candidates, models_path, default_pools,
    default_tiers, models_template, models_state, model_config, CAPABILITIES_SHAPE, CAPABILITIES_HINT, capability_routes,
    read_capabilities, undeferred, runtime_catalog,
)
from qp.roles import (
    role_plan, roles_for, parallel_tasks, implementer_models, validator_models, resolve_roles, unusable_routes,
    blocked_now, claim_dispatch, route_claim, claim_and_route, unrouted,
)
from qp.delegate_actions import (
    tracked_recovery, replay, launch_failed, delegate, authorize_ultra, subject, failure_report, resolved_candidate,
    defer, report_failed_launch, record, resolve, ACTIONS,
)
