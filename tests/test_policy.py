import pytest

from xpedtr.policy import evaluate_model, evaluate_permission


@pytest.mark.parametrize("mode", ["yolo", "guarded", "ask"])
def test_hard_restrictions_apply_in_every_mode(mode):
    policy = {"permission_mode": mode, "integration": {"allow_push": False}}
    assert evaluate_permission(policy, {"credential"}).outcome == "deny"
    assert evaluate_permission(policy, {"push"}, branch="main", allowed_branches=("main",)).outcome == "deny"
    assert evaluate_model({}, "metered", "metered").outcome == "deny"


def test_integration_requires_explicit_grant_and_configured_branch():
    policy = {"permission_mode": "guarded", "integration": {"allow_push": True, "allow_merge": True}}
    assert evaluate_permission(policy, {"push", "merge"}, branch="main", allowed_branches=("main",)).outcome == "allow"
    assert evaluate_permission(policy, {"push"}, branch="other", allowed_branches=("main",)).outcome == "deny"
    assert evaluate_permission(policy, {"push"}).outcome == "deny"


def test_modes_rules_and_combined_effects():
    policy = {"permission_mode": "guarded", "network": "allow", "device": "deny"}
    assert evaluate_permission(policy, {"ordinary", "network"}).outcome == "allow"
    assert evaluate_permission(policy, {"network", "device"}).outcome == "deny"
    assert evaluate_permission(policy, {"unknown"}).outcome == "ask"
    assert evaluate_permission(policy, {"ordinary"}, role_mode="ask").outcome == "ask"
    assert evaluate_permission(policy, {"network", "device"}, role_mode="yolo").outcome == "allow"
    assert evaluate_permission({"permission_mode": "guarded"}, {"network"}).outcome == "ask"
    assert evaluate_permission({"permission_mode": "guarded", "network": True}, {"network"}).outcome == "deny"
    assert evaluate_permission({"permission_mode": "guarded", "network": []}, {"network"}).outcome == "deny"
    assert evaluate_permission(policy, set()).outcome == "deny"


def test_model_policy_fails_closed():
    assert evaluate_model({"budget_usd": 1}, "m", "metered").outcome == "allow"
    for value in (None, 0, -1, True, float("nan"), float("inf"), "10"):
        assert evaluate_model({"budget_usd": value}, "m", "metered").outcome == "deny"
    assert evaluate_model({"model_allowlist": ["other"]}, "m", "subscription").outcome == "deny"
    assert evaluate_model({}, "local", "free-local").outcome == "allow"
    assert evaluate_model({}, "m", "unknown").outcome == "deny"
