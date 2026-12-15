import asyncio
import logging

from .policy import store
from .policy.io import read_policy
from .participation_lock import participation_write_lock


LOGGER = logging.getLogger(__name__)
AUTONOMOUS_KEY = "reply.autonomous_activation.enabled"


def autonomous_policy_token(group_id):
    from .behavior_policy import _with_sqlite, _policy_item_from_sqlite_row

    conn = _with_sqlite()
    try:
        row = conn.execute("""SELECT policy_key, value_json, mode, reason, source,
            remaining_turns, revision FROM behavior_policies
            WHERE group_id=? AND policy_key=?""", (str(group_id), AUTONOMOUS_KEY)).fetchone()
        item = _policy_item_from_sqlite_row(row[:6]) if row else {}
        return row[6] if item.get("value") is True and row[6] else None
    finally:
        conn.close()


class ParticipationGate:
    def __init__(self, entry_allowed, token_reader=None, timeout=1.0):
        self.entry_allowed = entry_allowed
        self.token_reader = token_reader
        self.timeout = timeout
        self.token = None
        self.closed = False

    def sync_allowed(self):
        if self.closed:
            return False
        try:
            if not self.entry_allowed():
                self.closed = True
            elif self.token_reader is not None:
                token = self.token_reader()
                if token is None or self.token is not None and token != self.token:
                    self.closed = True
                elif self.token is None:
                    self.token = token
        except Exception as error:
            LOGGER.warning("Participation state unavailable (%s)", type(error).__name__)
            self.closed = True
        return not self.closed

    async def __call__(self):
        try:
            if self.token_reader is None:
                return self.sync_allowed()
            return await asyncio.wait_for(read_policy(self.sync_allowed), timeout=self.timeout)
        except (asyncio.TimeoutError, OSError, store.sqlite3.Error, ValueError) as error:
            LOGGER.warning("Participation read unavailable (%s)", type(error).__name__)
            self.closed = True
            return False


async def context_participation_allowed(ctx):
    gate = getattr(ctx, "tool_effects_allowed", None)
    if gate is None:
        return True
    try:
        return bool(await gate())
    except Exception as error:
        LOGGER.warning("Participation predicate unavailable (%s)", type(error).__name__)
        return False


async def commit_participating(db, gate):
    if gate is not None and not await gate():
        await db.rollback()
        return False
    if gate is None:
        await db.commit()
        return True
    if not isinstance(gate, ParticipationGate):
        await db.rollback()
        return False

    def commit():
        with participation_write_lock():
            if not gate.sync_allowed():
                db._conn.rollback()
                return False
            db._conn.commit()
            return True

    try:
        return await db._execute(commit)
    except BaseException:
        gate.closed = True
        await db.rollback()
        raise
