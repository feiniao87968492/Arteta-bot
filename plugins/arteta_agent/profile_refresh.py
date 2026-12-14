import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass

import aiosqlite


logger = logging.getLogger(__name__)
POLICY_PREFIX = "reply.profile_refresh."
PROFILE_FIELDS = (
    "real_name", "nicknames", "personality", "interests", "favorite_team",
    "rival_teams", "speaking_style", "background", "relationship_with_arteta",
    "notable_events",
)
SINGLE_VALUE_PROFILE_FIELDS = ("real_name", "favorite_team")
SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_refresh_state (
    user_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    last_attempt_at INTEGER NOT NULL DEFAULT 0,
    last_explicit_attempt_at INTEGER NOT NULL DEFAULT 0,
    last_success_at INTEGER NOT NULL DEFAULT 0,
    fact_hashes_json TEXT NOT NULL DEFAULT '[]',
    lease_until INTEGER NOT NULL DEFAULT 0,
    attempt_token TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, group_id)
)
"""
_PENDING_RECHECKS = {}


@dataclass(frozen=True)
class ProfileRefreshPolicy:
    interval_seconds: int = 86400
    cooldown_seconds: int = 600
    explicit_cooldown_seconds: int = 60
    group_cooldown_seconds: int = 60
    lease_seconds: int = 120
    max_messages: int = 20
    max_message_chars: int = 1000
    max_context_chars: int = 12000
    max_detection_chars: int = 2000
    max_fact_hashes: int = 32


class ProfileRefreshError(RuntimeError):
    pass


def resolve_profile_refresh_policy(group_id, reader=None):
    if reader is None:
        from .behavior_policy import get_group_policy
        reader = get_group_policy

    def seconds(key, default, minimum, maximum):
        try:
            value = reader(group_id, POLICY_PREFIX + key).get("value", default)
        except Exception:
            value = default
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            return default
        return value

    return ProfileRefreshPolicy(
        interval_seconds=seconds("interval_seconds", 86400, 3600, 2592000),
        cooldown_seconds=seconds("cooldown_seconds", 600, 60, 86400),
        group_cooldown_seconds=seconds("group_cooldown_seconds", 60, 60, 86400),
    )


def parse_profile(raw):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    if value.get("_profile_cleared") is True:
        return {}
    if "nicknames" in value:
        value["nicknames"] = normalize_profile_nicknames(value.get("nicknames"))
    return value


def profile_was_cleared(raw):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and value.get("_profile_cleared") is True


def effective_profile(raw, historical=None):
    if profile_was_cleared(raw):
        return {}
    return parse_profile(raw) or parse_profile(historical)


def public_profile(profile):
    return {key: value for key, value in profile.items() if not key.startswith("_profile_")}


async def load_effective_profile(db, user_id, group_id, raw):
    historical = None
    if not parse_profile(raw) and not profile_was_cleared(raw):
        async with db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_updates'") as cursor:
            exists = await cursor.fetchone()
        if exists:
            async with db.execute(
                "SELECT new_profile FROM profile_updates WHERE user_id=? AND group_id=? "
                "ORDER BY timestamp DESC, rowid DESC LIMIT 1", (user_id, group_id),
            ) as cursor:
                row = await cursor.fetchone()
            historical = row[0] if row else None
    return effective_profile(raw, historical)


def bounded_display_profile(profile):
    if not isinstance(profile, dict) or profile.get("_profile_cleared") is True:
        return {}
    return json.loads(_bounded_profile_json(profile, 4000, field_limit=500))


def _normalized(value):
    return re.sub(r"[\s，,。.!！:：]+", "", str(value or "").lower())


FACT_PATTERNS = (
    ("real_name", r"^我(?:叫|的名字是|的真名是)\s*(.{2,30})$"),
    ("background", r"^我(?:今年)?\s*(\d{1,3}岁)(?:了)?$"),
    ("background", r"^我(?:现在|目前|已经|最近)?(?:住在|搬到|就读于|毕业于|入职了|从事)\s*(.{2,80})$"),
    ("background", r"^我(?:现在|目前)?是\s*(.{0,60}(?:程序员|工程师|教师|老师|医生|护士|学生|研究生|律师|设计师|会计|厨师|记者|司机|工人))$"),
    ("background", r"^我(?:现在|目前)?在\s*(.{2,60}(?:工作|上学|读书|上班))$"),
    ("favorite_team", r"^我(?:一直|现在)?(?:支持|喜欢的球队是)\s*(.{2,30})$"),
    ("interests", r"^我(?:的爱好是|平时喜欢|一直喜欢|最喜欢|喜欢)\s*(.{2,60})$"),
)


def _profile_values(value):
    if isinstance(value, list):
        candidates = value
    elif isinstance(value, str):
        candidates = re.split(r"[，,、;；|/和与及\s]+", value)
    else:
        candidates = []
    result = []
    for item in candidates:
        normalized = _normalized(item) if isinstance(item, str) else ""
        if normalized and normalized not in result:
            result.append(normalized)
    return result


def _profile_items(value):
    return set(_profile_values(value))


def _positive_interest_values(value):
    positive_prefix = re.split(r"不喜欢|不爱|讨厌|并非|不是|不再|曾经|以前", value, maxsplit=1)[0]
    return _profile_values(positive_prefix)


def normalize_profile_nicknames(value, limit=32):
    if not isinstance(value, list):
        return []
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, str):
            continue
        nickname = item.strip()[:80]
        if nickname and nickname not in seen:
            result.append(nickname)
            seen.add(nickname)
            if len(result) >= limit:
                break
    return result


def _meaningful_fact_details(messages, profile, policy):
    details = []
    for message in list(messages)[:policy.max_messages]:
        text = str(message or "")[:policy.max_detection_chars]
        if any(marker in text for marker in ("但他说", "但她说", "他说", "她说", "你说", "别人说")):
            continue
        text = re.split(r"【(?:引用|转发)|\[CQ:|```", text, maxsplit=1)[0]
        for clause in re.split(r"[\n，,。！!；;]", text):
            clause = clause.strip()
            if any(marker in clause for marker in (
                "?", "？", "如果", "假如", "比如", "开玩笑", "他说", "她说",
                "你说", "今天", "刚才", "这场", "这个球", '"', "'", "“", "”", "‘", "’", ">",
            )):
                continue
            for field, pattern in FACT_PATTERNS:
                match = re.fullmatch(pattern, clause, flags=re.I)
                if not match:
                    continue
                known_values = _confirmed_items(profile.get(field, ""), field)
                if field in SINGLE_VALUE_PROFILE_FIELDS:
                    known_values = {_normalized(profile.get(field, ""))}
                fact_values = _positive_interest_values(match.group(1)) if field == "interests" else [_normalized(match.group(1))]
                for value in fact_values:
                    if not value or value in known_values or re.search(r"不喜欢|不爱|讨厌|并非|不是|不再|曾经|以前", value):
                        continue
                    fingerprint = field + ":" + hashlib.sha256((field + ":" + value).encode("utf-8")).hexdigest()
                    if fingerprint not in [item[0] for item in details]:
                        details.append((fingerprint, field, value))
                    if len(details) >= policy.max_fact_hashes:
                        return details
                break
    return details


def meaningful_fact_hashes(messages, profile, policy):
    return [item[0] for item in _meaningful_fact_details(messages, profile, policy)]


def _timestamp(value, now):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if 0 <= value <= now else 0


def refresh_reason(snapshot, policy, now, explicit=False):
    state = snapshot["state"]
    if not snapshot["rows"] or state["lease_until"] > now:
        return ""
    cooldown = policy.explicit_cooldown_seconds if explicit else policy.cooldown_seconds
    attempt_at = state.get("last_explicit_attempt_at", 0) if explicit else state["last_attempt_at"]
    if attempt_at and now - attempt_at < cooldown:
        return ""
    if explicit:
        return "explicit"
    if snapshot.get("cleared"):
        return ""
    last_success = max(
        state["last_success_at"], _timestamp(snapshot["profile"].get("last_profile_update"), now),
        _timestamp(snapshot["profile"].get("_profile_manual_edit_at"), now),
    )
    if now - (last_success or state["observed_at"]) >= policy.interval_seconds:
        return "daily"
    if any(fingerprint not in state["fact_hashes"] for fingerprint in snapshot["facts"]):
        return "meaningful_fact"
    return ""


def _reconcile_current_age(existing, incoming):
    incoming_ages = re.findall(r"(?<!\d)(\d{1,3}岁)(?:了)?(?=$|[；;，,。\s])", incoming)
    if not incoming_ages or re.search(r"以前|曾经|不是|并非|不再|不到", incoming):
        return existing

    def strip_age(item):
        if not isinstance(item, str):
            return item
        parts = re.split(r"([；;，,。])", item)
        for index in range(0, len(parts), 2):
            clause = parts[index]
            if re.fullmatch(r"\s*(?:我)?(?:今年|现在|目前)?\s*\d{1,3}岁(?:了)?\s*", clause):
                if not any(age in clause for age in incoming_ages):
                    parts[index] = ""
        return "".join(parts).strip(" ；;，,。")

    if isinstance(existing, list):
        return [item for item in (strip_age(item) for item in existing) if item != ""]
    return strip_age(existing)


def merge_profile(current, generated, now, message_count):
    if not isinstance(generated, dict):
        raise ValueError("profile response must be an object")
    updated = dict(current)
    if "nicknames" in current:
        updated["nicknames"] = normalize_profile_nicknames(current.get("nicknames"))
    accepted = False
    for key in PROFILE_FIELDS:
        value = generated.get(key)
        if key == "nicknames":
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                continue
            existing = normalize_profile_nicknames(current.get(key))
            incoming = normalize_profile_nicknames(value)
            value = existing + [item for item in incoming if item not in existing][:max(0, 32 - len(existing))]
        elif not isinstance(value, str):
            continue
        else:
            value = value.strip()[:2000]
        if value:
            existing = updated.get(key)
            if key == "background" and isinstance(value, str):
                existing = _reconcile_current_age(existing, value)
            if key != "nicknames" and isinstance(existing, list):
                value = existing + ([] if value in existing else [value])
            if key != "nicknames" and isinstance(existing, str) and existing.strip():
                existing = existing.strip()
                if key in SINGLE_VALUE_PROFILE_FIELDS:
                    pass
                elif existing in value:
                    pass
                elif value in existing:
                    value = existing
                else:
                    separator = "；"
                    available = max(0, 4000 - len(existing) - len(separator))
                    value = existing if not available else existing + separator + value[:available]
            updated[key] = value
            accepted = True
    if not accepted:
        raise ValueError("profile response contains no usable fields")
    updated["last_profile_update"] = now
    updated["message_count_at_update"] = message_count
    return updated


def _has_generated_update(current, generated):
    if not isinstance(generated, dict):
        return False
    for key in PROFILE_FIELDS:
        value = generated.get(key)
        existing = current.get(key)
        if key == "nicknames":
            prior = normalize_profile_nicknames(existing)
            merged = normalize_profile_nicknames(prior + normalize_profile_nicknames(value))
            if merged != prior:
                return True
        elif isinstance(value, str) and value.strip():
            incoming = value.strip()
            prior = existing.strip() if isinstance(existing, str) else ""
            if _normalized(incoming) != _normalized(prior):
                return True
    return False


def _confirmed_items(value, field=""):
    if field == "interests":
        candidates = value if isinstance(value, list) else [value]
        safe_candidates = [
            item for item in candidates if isinstance(item, str)
            and not re.search(r"不喜欢|不爱|讨厌|并非|不是|不再|曾经|以前", item)
        ]
        items = set()
        for item in safe_candidates:
            items.update(_profile_items(item))
    else:
        items = _profile_items(value)
    if field == "background":
        candidates = value if isinstance(value, list) else [value]
        for item in candidates:
            if isinstance(item, str) and not re.search(r"以前|曾经|不是|并非|不再|不到", item):
                items.update(re.findall(r"(?<!\d)(\d{1,3}岁)(?:了)?(?=$|[；;，,。\s])", item))
    if field == "interests":
        items = {
            re.sub(r"^(?:喜欢|爱好是|爱好)", "", item, count=1)
            for item in items
        }
    return items


def _confirms_fact(generated_value, fact_value, field=""):
    if isinstance(generated_value, str) and _normalized(generated_value) == fact_value:
        return True
    return fact_value in _confirmed_items(generated_value, field)


def _failure_category(exc):
    if isinstance(exc, (ValueError, TypeError, KeyError, json.JSONDecodeError)):
        return "validation"
    if exc.__class__.__module__.startswith("sqlite3") or "sqlite" in exc.__class__.__module__:
        return "database"
    if "timeout" in exc.__class__.__name__.lower() or "http" in exc.__class__.__module__.lower():
        return "provider"
    return "unexpected"


def _safe_failure_detail(exc):
    detail = str(exc).replace("\r", " ").replace("\n", " ")[:240]
    detail = re.sub(r"(?i)(bearer\s+)[^\s,;]+", r"\1<redacted>", detail)
    detail = re.sub(r"(?i)(api[_-]?key|token|secret|password)(\s*[:=]\s*)[^\s,;]+", r"\1\2<redacted>", detail)
    detail = re.sub(r"(?i)\bsk-[A-Za-z0-9_-]{8,}", "<redacted>", detail)
    detail = re.sub(r"https?://[^\s]+", "<url>", detail)
    return detail


def _bounded_profile_json(profile, max_chars, field_limit=4000):
    bounded = {}
    for key in PROFILE_FIELDS:
        value = profile.get(key)
        if isinstance(value, str):
            value = value.strip()[:field_limit]
            if not value:
                continue
            candidate = dict(bounded)
            candidate[key] = value
            if len(json.dumps(candidate, ensure_ascii=False)) <= max_chars:
                bounded[key] = value
                continue
            low, high = 0, len(value)
            while low < high:
                middle = (low + high + 1) // 2
                candidate[key] = value[:middle]
                if len(json.dumps(candidate, ensure_ascii=False)) <= max_chars:
                    low = middle
                else:
                    high = middle - 1
            if low:
                bounded[key] = value[:low]
        elif isinstance(value, list):
            items = [item[:80] for item in value[:32] if isinstance(item, str) and item.strip()]
            for item in items:
                candidate = dict(bounded)
                candidate[key] = bounded.get(key, []) + [item]
                if (len(json.dumps(candidate, ensure_ascii=False)) > max_chars
                        or len(json.dumps(candidate[key], ensure_ascii=False)) > field_limit):
                    break
                bounded[key] = candidate[key]
    serialized = json.dumps(bounded, ensure_ascii=False)
    return serialized if len(serialized) <= max_chars else "{}"


def has_displayable_profile(profile):
    if not isinstance(profile, dict):
        return False
    return any(
        (key == "nicknames" and bool(normalize_profile_nicknames(profile.get(key))))
        or (key != "nicknames" and isinstance(profile.get(key), list) and any(isinstance(item, str) and item.strip() for item in profile[key]))
        or (key != "nicknames" and isinstance(profile.get(key), str) and profile[key].strip())
        for key in PROFILE_FIELDS
    )


class ProfileRefreshService(object):
    def __init__(self, db_path, policy=None, clock=None):
        self.db_path = db_path
        self.policy = policy or ProfileRefreshPolicy()
        self.clock = clock or time.time

    async def _snapshot(self, db, user_id, group_id, now, create_missing=False, nickname="", retained=None):
        async with db.execute(
            "SELECT message, timestamp, rowid FROM messages WHERE user_id = ? AND group_id = ? "
            "ORDER BY id DESC LIMIT ?", (user_id, group_id, self.policy.max_messages),
        ) as cursor:
            rows = await cursor.fetchall()
        if not rows:
            return None
        async with db.execute(
            "SELECT profile_json, nickname, level, favorability FROM players "
            "WHERE user_id = ? AND group_id = ?", (user_id, group_id),
        ) as cursor:
            player = await cursor.fetchone()
        created_player = player is None
        if player is None:
            if not create_missing:
                return None
            await db.execute(
                "INSERT OR IGNORE INTO players "
                "(user_id, group_id, nickname, favorability, level, last_seen, profile_json) "
                "VALUES (?, ?, ?, 0, '青训生', ?, '{}')",
                (user_id, group_id, nickname or user_id, now),
            )
            player = ("{}", nickname or user_id, "青训生", 0)
        await db.execute(
            "INSERT OR IGNORE INTO profile_refresh_state (user_id, group_id, observed_at) VALUES (?, ?, ?)",
            (user_id, group_id, now),
        )
        async with db.execute(
            "SELECT observed_at, last_attempt_at, last_explicit_attempt_at, last_success_at, fact_hashes_json, lease_until "
            "FROM profile_refresh_state WHERE user_id = ? AND group_id = ?", (user_id, group_id),
        ) as cursor:
            state = await cursor.fetchone()
        profile = await load_effective_profile(db, user_id, group_id, player[0])
        manual_rowid = profile.get("_profile_manual_message_rowid", 0)
        if isinstance(manual_rowid, bool) or not isinstance(manual_rowid, int):
            manual_rowid = 0
        if not create_missing:
            rows = [row for row in rows if row[2] > manual_rowid]
        if retained and retained[0] == profile.get("_profile_revision") and not profile_was_cleared(player[0]):
            retained_rows = [row for row in retained[1] if row[2] > manual_rowid]
            retained_ids = {row[2] for row in retained_rows}
            rows = (retained_rows + [row for row in rows if row[2] not in retained_ids])[:self.policy.max_messages]
        fact_rows = [
            (str(row[0] or "")[:self.policy.max_message_chars], row[1], row[2]) for row in rows
            if meaningful_fact_hashes([row[0]], profile, self.policy)
        ][:self.policy.max_fact_hashes]
        bounded_rows = []
        budget = max(0, self.policy.max_context_chars - 2)
        for message, timestamp, message_rowid in rows:
            message_budget = budget - 32
            if message_budget <= 0:
                break
            message = str(message or "")[:min(self.policy.max_message_chars, message_budget)]
            bounded_rows.append((message, timestamp))
            budget -= len(message) + 32
        try:
            stored_hashes = json.loads(state[4])
        except (TypeError, ValueError):
            stored_hashes = []
        hashes = [item for item in stored_hashes if isinstance(item, str)] if isinstance(stored_hashes, list) else []
        if profile_was_cleared(player[0]):
            hashes = []
        message_chars = sum(len(message) + 32 for message, _ in bounded_rows)
        profile_budget = min(4000, max(2, self.policy.max_context_chars - message_chars))
        return {
            "raw_profile": player[0], "profile": profile, "rows": bounded_rows,
            "created_player": created_player,
            "retained": (profile.get("_profile_revision"), fact_rows),
            "cleared": profile_was_cleared(player[0]),
            "nickname": player[1], "level": player[2], "favorability": player[3],
            "prompt_profile": _bounded_profile_json(profile, profile_budget),
            "state": dict(zip(
                ("observed_at", "last_attempt_at", "last_explicit_attempt_at", "last_success_at", "fact_hashes", "lease_until"),
                (state[0], state[1], state[2], state[3], hashes[-self.policy.max_fact_hashes:], state[5]),
            )),
            "facts": meaningful_fact_hashes([row[0] for row in bounded_rows], profile, self.policy),
            "fact_details": _meaningful_fact_details(
                [row[0] for row in bounded_rows], profile, self.policy,
            ),
        }

    async def eligible(self, user_id, group_id, explicit=False):
        try:
            async with aiosqlite.connect(self.db_path) as db:
                await self._ensure_schema(db)
                await db.execute("CREATE INDEX IF NOT EXISTS idx_messages_user_group_id ON messages(user_id, group_id, id)")
                snapshot = await self._snapshot(db, user_id, group_id, int(self.clock()))
                await db.commit()
            return bool(snapshot and refresh_reason(snapshot, self.policy, int(self.clock()), explicit))
        except Exception as exc:
            logger.warning(
                "[Profile] eligibility failed category=%s error_type=%s detail=%s",
                _failure_category(exc), type(exc).__name__, _safe_failure_detail(exc),
            )
            return False

    def _schedule_recheck(self, user_id, group_id, generate, snapshot, now, available_at):
        key = (str(self.db_path), user_id, group_id)
        if not snapshot["facts"]:
            return
        pending = _PENDING_RECHECKS.get(key)
        if pending:
            revision, rows = snapshot["retained"]
            prior_revision, prior_rows = pending["retained"]
            ids = {row[2] for row in rows}
            if revision == prior_revision:
                rows += [row for row in prior_rows if row[2] not in ids]
            pending["retained"] = (revision, rows[:self.policy.max_messages])
            return
        if len(_PENDING_RECHECKS) >= 256:
            return
        delay = max(1, available_at - now, self.policy.cooldown_seconds)
        pending = {"retained": snapshot["retained"]}

        async def recheck():
            await asyncio.sleep(delay)
            await self.refresh(user_id, group_id, generate, _allow_recheck=False, _retained=pending["retained"])

        task = asyncio.create_task(recheck())
        pending["task"] = task
        _PENDING_RECHECKS[key] = pending
        task.add_done_callback(lambda completed: _PENDING_RECHECKS.pop(key, None))

    async def refresh(self, user_id, group_id, generate, explicit=False, nickname="", _allow_recheck=True, _retained=None):
        now = int(self.clock())
        token = uuid.uuid4().hex
        group_claim_key = "private:" + str(user_id) if group_id == "private" else group_id
        lease_claimed = False
        lease_lost = asyncio.Event()
        lease_heartbeat = None
        try:
            async with aiosqlite.connect(self.db_path) as db:
                await self._ensure_schema(db)
                await db.execute("CREATE INDEX IF NOT EXISTS idx_messages_user_group_id ON messages(user_id, group_id, id)")
                await db.execute("BEGIN IMMEDIATE")
                snapshot = await self._snapshot(
                    db, user_id, group_id, now, create_missing=explicit, nickname=nickname, retained=_retained,
                )
                async with db.execute(
                    "SELECT last_attempt_at, lease_until FROM profile_refresh_group_state WHERE group_id = ?",
                    (group_claim_key,),
                ) as cursor:
                    last_group_attempt, group_lease_until = await cursor.fetchone() or (0, 0)
                group_available_at = max(
                    group_lease_until,
                    last_group_attempt + self.policy.group_cooldown_seconds if last_group_attempt else 0,
                )
                if not snapshot or not refresh_reason(snapshot, self.policy, now, explicit):
                    if snapshot and not explicit and _allow_recheck and snapshot["state"]["lease_until"] > now:
                        available_at = max(snapshot["state"]["lease_until"], group_available_at)
                        self._schedule_recheck(user_id, group_id, generate, snapshot, now, available_at)
                    if snapshot and not snapshot["created_player"]:
                        await db.commit()
                    else:
                        await db.rollback()
                    return False
                if group_available_at > now:
                    if not explicit and _allow_recheck and group_lease_until > now:
                        self._schedule_recheck(user_id, group_id, generate, snapshot, now, group_available_at)
                    if snapshot["created_player"]:
                        await db.rollback()
                    else:
                        await db.commit()
                    return False
                await db.execute(
                    "INSERT OR IGNORE INTO profile_refresh_group_state (group_id) VALUES (?)", (group_claim_key,),
                )
                await db.execute(
                    "UPDATE profile_refresh_group_state SET last_attempt_at = ?, lease_until = ?, attempt_token = ? "
                    "WHERE group_id = ?", (now, now + self.policy.lease_seconds, token, group_claim_key),
                )
                await db.execute(
                    "UPDATE profile_refresh_state SET last_attempt_at = CASE WHEN ? THEN last_attempt_at ELSE ? END, "
                    "last_explicit_attempt_at = CASE WHEN ? THEN ? ELSE last_explicit_attempt_at END, "
                    "lease_until = ?, attempt_token = ? "
                    "WHERE user_id = ? AND group_id = ?",
                    (int(bool(explicit)), now, int(bool(explicit)), now, now + self.policy.lease_seconds, token, user_id, group_id),
                )
                lease_claimed = True
                async with db.execute(
                    "SELECT COUNT(*) FROM messages WHERE user_id = ? AND group_id = ?", (user_id, group_id),
                ) as cursor:
                    snapshot["message_count"] = (await cursor.fetchone())[0]
                await db.commit()
            lease_heartbeat = asyncio.create_task(
                self._renew_refresh_lease(user_id, group_id, group_claim_key, token, lease_lost),
            )
            generated = await generate(snapshot)
            finished_at = int(self.clock())
            if not isinstance(generated, dict) or not any(generated.get(key) for key in PROFILE_FIELDS):
                raise ValueError("profile response contains no usable fields")
            if not _has_generated_update(snapshot["profile"], generated):
                return False
            updated = merge_profile(snapshot["profile"], generated, finished_at, snapshot["message_count"])
            if not any(updated.get(key) != snapshot["profile"].get(key) for key in PROFILE_FIELDS):
                return False
            serialized = json.dumps(updated, ensure_ascii=False)
            accepted_facts = []
            for fingerprint, field, fact_value in snapshot["fact_details"]:
                updated_value = updated.get(field, "")
                if _confirms_fact(generated.get(field), fact_value, field) and _confirms_fact(updated_value, fact_value, field):
                    accepted_facts.append(fingerprint)
            hashes = list(dict.fromkeys(
                snapshot["state"]["fact_hashes"] + accepted_facts
            ))[-self.policy.max_fact_hashes:]
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute("BEGIN IMMEDIATE")
                async with db.execute(
                    "SELECT attempt_token FROM profile_refresh_state WHERE user_id = ? AND group_id = ?",
                    (user_id, group_id),
                ) as cursor:
                    owner = await cursor.fetchone()
                async with db.execute(
                    "SELECT attempt_token, lease_until FROM profile_refresh_group_state WHERE group_id = ?",
                    (group_claim_key,),
                ) as cursor:
                    group_owner = await cursor.fetchone()
                if (lease_lost.is_set() or not owner or owner[0] != token or not group_owner
                        or group_owner[0] != token or group_owner[1] <= finished_at):
                    return False
                cursor = await db.execute(
                    "UPDATE players SET profile_json = ? WHERE user_id = ? AND group_id = ? AND profile_json IS ?",
                    (serialized, user_id, group_id, snapshot["raw_profile"]),
                )
                if cursor.rowcount != 1:
                    return False
                await db.execute(
                    "INSERT INTO profile_updates (user_id, group_id, old_profile, new_profile, trigger_message, timestamp) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (user_id, group_id, snapshot["raw_profile"], serialized, snapshot["rows"][0][0], finished_at),
                )
                await db.execute(
                    "UPDATE profile_refresh_state SET last_success_at = ?, fact_hashes_json = ?, "
                    "lease_until = 0, attempt_token = '' WHERE user_id = ? AND group_id = ?",
                    (finished_at, json.dumps(hashes), user_id, group_id),
                )
                await db.commit()
            return True
        except Exception as exc:
            logger.warning(
                "[Profile] refresh failed category=%s error_type=%s detail=%s",
                _failure_category(exc), type(exc).__name__, _safe_failure_detail(exc),
            )
            if explicit:
                raise ProfileRefreshError("profile refresh failed: " + _failure_category(exc)) from None
            return False
        finally:
            if lease_heartbeat:
                lease_heartbeat.cancel()
                await asyncio.gather(lease_heartbeat, return_exceptions=True)
            if lease_claimed:
                try:
                    async with aiosqlite.connect(self.db_path) as db:
                        await db.execute(
                            "UPDATE profile_refresh_state SET lease_until = 0, attempt_token = '' "
                            "WHERE user_id = ? AND group_id = ? AND attempt_token = ?",
                            (user_id, group_id, token),
                        )
                        await db.execute(
                            "UPDATE profile_refresh_group_state SET lease_until = 0, attempt_token = '' "
                            "WHERE group_id = ? AND attempt_token = ?", (group_claim_key, token),
                        )
                        await db.commit()
                except Exception as exc:
                    logger.warning(
                        "[Profile] refresh lease cleanup failed category=%s error_type=%s detail=%s",
                        _failure_category(exc), type(exc).__name__, _safe_failure_detail(exc),
                    )

    async def _renew_refresh_lease(self, user_id, group_id, group_claim_key, token, lease_lost):
        interval = max(1, self.policy.lease_seconds // 3)
        stop = asyncio.Event()
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                pass
            now = int(self.clock())
            try:
                async with aiosqlite.connect(self.db_path) as db:
                    await db.execute("BEGIN IMMEDIATE")
                    group_update = await db.execute(
                        "UPDATE profile_refresh_group_state SET lease_until = ? "
                        "WHERE group_id = ? AND attempt_token = ? AND lease_until > ?",
                        (now + self.policy.lease_seconds, group_claim_key, token, now),
                    )
                    user_update = await db.execute(
                        "UPDATE profile_refresh_state SET lease_until = ? "
                        "WHERE user_id = ? AND group_id = ? AND attempt_token = ? AND lease_until > ?",
                        (now + self.policy.lease_seconds, user_id, group_id, token, now),
                    )
                    if group_update.rowcount != 1 or user_update.rowcount != 1:
                        await db.rollback()
                        lease_lost.set()
                        return
                    await db.commit()
            except Exception as exc:
                logger.warning("[Profile] refresh lease renewal failed error_type=%s", type(exc).__name__)
                lease_lost.set()
                return

    async def _ensure_schema(self, db):
        await db.execute(SCHEMA)
        await db.execute(
            "CREATE TABLE IF NOT EXISTS profile_refresh_group_state ("
            "group_id TEXT PRIMARY KEY, last_attempt_at INTEGER NOT NULL DEFAULT 0, "
            "lease_until INTEGER NOT NULL DEFAULT 0, attempt_token TEXT NOT NULL DEFAULT '')"
        )
        async with db.execute("PRAGMA table_info(profile_refresh_state)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "last_explicit_attempt_at" not in columns:
            try:
                await db.execute(
                    "ALTER TABLE profile_refresh_state ADD COLUMN last_explicit_attempt_at INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError:
                async with db.execute("PRAGMA table_info(profile_refresh_state)") as cursor:
                    migrated = {row[1] for row in await cursor.fetchall()}
                if "last_explicit_attempt_at" not in migrated:
                    raise
