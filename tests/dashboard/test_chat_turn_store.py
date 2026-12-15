import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from dashboard.api.services.chat_turn_store import ChatTurnStore


def test_cross_process_claim_has_one_winner_and_completed_response_replays(tmp_path):
    path = str(tmp_path / "turns.db")
    script = """
import sys
from fastapi import HTTPException
from dashboard.api.services.chat_turn_store import ChatTurnStore
try:
    print('claimed' if ChatTurnStore(sys.argv[1]).claim('admin','request-one','payload','dashboard:scope') is None else 'replayed')
except HTTPException as error:
    print(error.status_code)
"""

    def claim(_number):
        result = subprocess.run([sys.executable, "-c", script, path], capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(claim, range(2)))
    assert sorted(outcomes) == ["409", "claimed"]
    store = ChatTurnStore(path)
    store.complete("admin", "request-one", {"reply": "saved", "favor": -3})
    assert store.claim("admin", "request-one", "payload", "dashboard:scope") == {"reply": "saved", "favor": -3}
    assert claim(0) == "replayed"


def test_actor_binding_payload_conflict_and_scope_serialization(tmp_path):
    store = ChatTurnStore(str(tmp_path / "turns.db"))
    assert store.claim("alice", "request-one", "first", "scope-one") is None
    with pytest.raises(HTTPException) as conflict:
        store.claim("alice", "request-one", "second", "scope-one")
    assert conflict.value.status_code == 409
    assert store.claim("bob", "request-one", "second", "scope-two") is None
    with pytest.raises(HTTPException) as busy:
        store.claim("alice", "request-two", "second", "scope-one")
    assert busy.value.status_code == 409
    store.complete("alice", "request-one", {"reply": "private"})
    assert store.claim("alice", "request-two", "second", "scope-one") is None


def test_crashed_claim_is_not_automatically_stolen(tmp_path):
    path = str(tmp_path / "turns.db")
    script = """
import os, sys
from dashboard.api.services.chat_turn_store import ChatTurnStore
ChatTurnStore(sys.argv[1]).claim('admin','request-one','payload','scope')
os._exit(0)
"""
    result = subprocess.run([sys.executable, "-c", script, path], timeout=20)
    assert result.returncode == 0
    for request_id in ("request-one", "request-two"):
        with pytest.raises(HTTPException) as unknown:
            ChatTurnStore(path).claim("admin", request_id, "payload", "scope")
        assert unknown.value.status_code == 409
