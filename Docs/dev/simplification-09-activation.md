# Task 09 — Group-scoped autonomous activation opt-in

## Behavior

Autonomous participation defaults off. A group can enable it through the
persisted behavior policy `reply.autonomous_activation.enabled`; the policy is
strictly boolean and stored in the existing central behavior-policy store.
Only a configured bot superuser, the existing bot administrator, or that group's
administrator/owner can change this policy from a verified current-group event.
Policy read errors fail closed.
Reader exceptions emit only the exception class, without exception messages or
credentials. Ordinary noncandidate chatter never reads the policy store; the
activation gate runs necessary synchronous store reads in an executor and stops
waiting after one second. A timed-out synchronous read may finish afterward.

Commands, bot mentions/naming, pending-action confirmations, and explicit image
questions remain direct request paths and do not require autonomous opt-in.
Ordinary chatter reaches the activation judge only when that group's policy is
enabled and the bot runs with `ARTETA_USE_AGENT_REGISTRY=true`. The legacy
tool loop serves explicit chat and rechecks power and mute between model and
tool calls. The previous process-wide `ARTETA_AGENT_AUTONOMOUS_ACTIVATION`
setting is no longer used.

The bot power switch and group mute are checked before trigger detection and
again at chat processing and deferred response boundaries. This suppresses
activation calls, initial processing, explicit no-reply retries, error
fallbacks, and response side effects when the entry is no longer allowed.
Autonomous provenance follows the request through `allow_no_reply`, so opt-out
during the activation judge, model processing, or rendering suppresses the
pending autonomous reply. Explicit requests keep their no-reply retry behavior.

The answer helper accepts an async `send_allowed` predicate and evaluates it
after primary rendering or the Cream fallback, immediately before the QQ send.
The same predicate guards each artifact and queued emoji. Transport/policy
helpers stay independent of NoneBot authorization; the chat caller supplies the
current event gate. The tool executor checks it before running write tools and
before creating or consuming a pending action. Explicit confirmations still
work with autonomous participation off. A confirmed QQ like operation also
checks the gate before each additional call. Favorability and profile
transactions check the predicate before commit and roll back if blocked during
database awaits.
Memory writes and profile scheduling recheck after their preceding awaits.
Preparation rechecks the gate after incoming-message logging, quoted-message
retrieval, image analysis, player data reads, and external context lookups.
Relationship-count writes roll back when the gate closes before commit. A
blocked relationship or favorability transaction aborts the current turn even
if the gate reopens before its caller checks again. Favorability rollbacks
return no result, so the caller cannot format or persist a response from a
discarded transaction.

`塔闭嘴` and `塔说话` require the configured bot superuser, the existing bot
administrator, or an admin/owner from the current group. Event user identity
must match the sender before mutation. They retain their names and in-memory
state; authorized unmute remains available with global power off. `/算法` and
all its aliases check mute/power before vision, solving, and final sends. Group
poke and pat responses check power and mute before both the reply and the
return poke.

## Scope and risks

The opt-in is a persisted group preference, separate from global power and the
existing in-memory mute mechanism. Existing data are untouched. Muting remains
process-local as before. A mute/power change cannot cancel a model call or QQ
request already in flight. Each later side effect is checked afresh; state
already committed while allowed is not retroactively undone. Incoming-message
logging remains intact.

Task06 owns the authoritative SQLite migration and JSON concurrency finding
`PRRT_kwDOSXiLvM7DaHA2`, along with the bounded policy worker pool. Keep these
dependencies open until the consolidation and its concurrent-write tests land.
PR #8 has pushed that implementation at `1adc51a`; this branch still requires
its integration and does not create a second policy store or worker pool.
The live gate reads the current value. An off/on transition entirely between
checks can let an earlier turn continue. Permanently invalidating those turns
requires a durable opt-out revision shared across policy writers.
The per-turn mood-emoji queue remains request-scoped. Items are discarded when
that turn closes before delivery.
The review on `5388385` also identifies later model rounds and safe-read tools
in the Agent runtime, including the legacy current-information delegation, as
remaining participation boundaries. These need runtime integration; the
preparation and transaction fixes here do not claim to stop those rounds.
Preserve Task08's keyed `parse_policy_value` integration with strict boolean
validation and verified group administration. Integrate Task11's accepted
reply memory and group history with this branch's per-send gate, including
after a primary reply was accepted and participation then closed.

## Verification

Focused tests cover default-off behavior, group isolation, invalid values,
admin/member authorization, and activation suppression when the entry gate is
closed. Executable deferred tests inject changes during the initial model,
explicit retry, primary/fallback render, aliases, favorability, profile work,
artifact delivery and emoji delivery. Temporary SQLite transaction tests verify
blocked favor/profile writes roll back. Tests also exercise the real Agent
executor with a stub model and QQ adapter, including blocked and retried
confirmations, a policy read deadline, and late mute/power changes during poke
responses.
Preparation tests revoke power, mute, or opt-in at each asynchronous stage and
assert that no later stage starts while incoming logging still completes.
SQLite tests cover reply and mention upserts, existing and new relationships,
and administrator/member favorability rollback followed by immediate unmute.
The solver passes its entry gate into quoted-message preparation, and the
confirmed profile tool passes its effect gate into the profile transaction.
Both callers are exercised through their real helpers with revocation during
the awaited work.
Python 3.8 syntax compatibility is checked with `ast.parse` using the 3.8 feature
version. The focused command is:

```text
python -m pytest tests/test_arteta_activation_boundaries.py tests/test_arteta_chat_vision.py tests/test_arteta_chat_commands.py tests/test_arteta_agent_behavior_policy_store.py tests/test_arteta_agent_registry.py -q
```
