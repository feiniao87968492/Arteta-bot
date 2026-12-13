# Task 09 — Group-scoped autonomous activation opt-in

## Behavior

Autonomous participation defaults off. A group can enable it through the
persisted behavior policy `reply.autonomous_activation.enabled`; the policy is
strictly boolean and stored in the existing central behavior-policy store.
Only the bot administrator or that group's administrator/owner can change this
permission-bearing policy. Policy read errors fail closed.

Commands, bot mentions/naming, pending-action confirmations, and explicit image
questions remain direct request paths and do not require autonomous opt-in.
Ordinary chatter reaches the activation judge only when that group's policy is
enabled. The previous process-wide `ARTETA_AGENT_AUTONOMOUS_ACTIVATION`
setting is no longer used.

The bot power switch and group mute are checked before trigger detection and
again at chat processing and deferred response boundaries. This suppresses
activation calls, initial processing, explicit no-reply retries, error
fallbacks, and response side effects when the entry is no longer allowed.

## Scope and risks

The opt-in is a persisted group preference, separate from global power and the
existing in-memory mute mechanism. Existing data are untouched. Muting remains
process-local as before. A mute/power change cannot cancel an LLM call already
in progress, but its result is discarded before response processing or send.

## Verification

Focused tests cover default-off behavior, group isolation, invalid values,
admin/member authorization, and activation suppression when the entry gate is
closed. Python 3.8 syntax compatibility is checked with `ast.parse` using the
3.8 feature version.
