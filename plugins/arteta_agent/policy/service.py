from .. import behavior_policy


def has_expiring_behavior_policies(group_id: str) -> bool:
    return behavior_policy.has_expiring_policies(group_id)


def should_consume_policy_turn(group_id: str, disabled_tools) -> bool:
    return bool(disabled_tools) or has_expiring_behavior_policies(group_id)


def consume_policy_turn_if_needed(group_id: str, should_consume: bool, snapshot=None) -> None:
    if should_consume:
        behavior_policy.consume_group_policy_turn(group_id, snapshot=snapshot)


def mood_emoji_enabled(group_id: str) -> bool:
    policy = behavior_policy.get_group_policy(group_id, "emoji.enabled")
    if not policy:
        return True
    return policy.get("value") is not False
