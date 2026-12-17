"""Pure policy decisions for classified harness operations.

The caller must classify every effect of an operation and enforce decisions at
the actual execution boundary. An ACP tool description is not a sandbox.
"""

from dataclasses import dataclass
from math import isfinite
from typing import Any, Literal, Mapping


Outcome = Literal["allow", "deny", "ask"]


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    reason: str


def evaluate_model(policy: Mapping[str, Any], model_id: str, cost_class: str) -> Decision:
    allowlist = policy.get("model_allowlist", [])
    if not isinstance(allowlist, list) or not all(isinstance(item, str) for item in allowlist):
        return Decision("deny", "invalid model allowlist")
    if allowlist and model_id not in allowlist:
        return Decision("deny", "model is not on the allowlist")
    if cost_class not in {"metered", "subscription", "free-local"}:
        return Decision("deny", "unknown model cost class")
    if cost_class == "metered":
        budget = policy.get("budget_usd")
        if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not isfinite(budget) or budget <= 0:
            return Decision("deny", "metered model requires a positive budget")
    return Decision("allow", "model permitted")


def evaluate_permission(
    policy: Mapping[str, Any],
    effects: set[str],
    *,
    branch: str | None = None,
    allowed_branches: tuple[str, ...] = (),
    role_mode: str | None = None,
) -> Decision:
    """Evaluate classified effects; never infer safety from a tool's title.

    Effects are ``push``, ``merge``, ``credential``, ``network``, ``device``,
    ``ordinary``, or ``unknown``. Multiple effects are evaluated together.
    A credential effect requires an explicit ``allow_credentials`` grant.
    """
    mode = role_mode if role_mode is not None else policy.get("permission_mode", "yolo")
    if not isinstance(mode, str) or mode not in {"yolo", "guarded", "ask"}:
        return Decision("deny", "invalid permission mode")
    if not effects or not effects <= {"push", "merge", "credential", "network", "device", "ordinary", "unknown"}:
        return Decision("deny", "invalid operation effects")
    if "credential" in effects and policy.get("allow_credentials") is not True:
        return Decision("deny", "credential access is not granted")
    if effects & {"push", "merge"}:
        integration = policy.get("integration", {})
        if not isinstance(integration, Mapping):
            return Decision("deny", "invalid integration policy")
        for action in ("push", "merge"):
            if action in effects and integration.get(f"allow_{action}") is not True:
                return Decision("deny", f"{action} is not granted")
        if not isinstance(branch, str) or not branch or branch not in allowed_branches:
            return Decision("deny", "integration target branch is not configured")
    if mode == "ask":
        return Decision("ask", "permission mode requires approval")
    if mode == "yolo":
        return Decision("allow", "permission mode auto-allows")
    pending = False
    for effect in ("network", "device"):
        if effect in effects:
            rule = policy.get(effect, "ask")
            if not isinstance(rule, str) or rule not in {"allow", "deny", "ask"}:
                return Decision("deny", f"invalid {effect} rule")
            if rule == "deny":
                return Decision("deny", f"{effect} is denied")
            pending |= rule == "ask"
    if pending or "unknown" in effects:
        return Decision("ask", "operation requires approval")
    return Decision("allow", "operation permitted")
