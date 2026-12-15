import json
import os
import sqlite3
import time
from contextlib import contextmanager

from fastapi import HTTPException


class ChatTurnStore:
    def __init__(self, db_path):
        self.db_path = db_path

    @contextmanager
    def _connect(self):
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        database = sqlite3.connect(self.db_path, timeout=1)
        try:
            database.execute("""CREATE TABLE IF NOT EXISTS dashboard_chat_turns (
                actor TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                scope TEXT NOT NULL, response_json TEXT, created_at INTEGER NOT NULL,
                PRIMARY KEY(actor, request_id))""")
            database.execute("""CREATE TABLE IF NOT EXISTS dashboard_chat_active_scopes (
                scope TEXT PRIMARY KEY, actor TEXT NOT NULL, request_id TEXT NOT NULL)""")
            database.commit()
            with database:
                yield database
        finally:
            database.close()

    def claim(self, actor, request_id, fingerprint, scope):
        with self._connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                "SELECT fingerprint,response_json FROM dashboard_chat_turns WHERE actor=? AND request_id=?",
                (actor, request_id),
            ).fetchone()
            if row:
                if row[0] != fingerprint:
                    raise HTTPException(status_code=409, detail="request_id was already used for a different payload")
                if row[1] is None:
                    raise HTTPException(status_code=409, detail="Turn is in progress or its outcome is unknown; do not resubmit as a new turn")
                return json.loads(row[1])
            if database.execute("SELECT 1 FROM dashboard_chat_active_scopes WHERE scope=?", (scope,)).fetchone():
                raise HTTPException(status_code=409, detail="Simulation scope is busy; this turn was not accepted")
            database.execute(
                "INSERT INTO dashboard_chat_turns VALUES(?,?,?,?,NULL,?)",
                (actor, request_id, fingerprint, scope, int(time.time())),
            )
            database.execute("INSERT INTO dashboard_chat_active_scopes VALUES(?,?,?)", (scope, actor, request_id))
            return None

    def complete(self, actor, request_id, result):
        serialized = json.dumps(result, ensure_ascii=False, allow_nan=False)
        with self._connect() as database:
            database.execute("BEGIN IMMEDIATE")
            changed = database.execute(
                "UPDATE dashboard_chat_turns SET response_json=? WHERE actor=? AND request_id=? AND response_json IS NULL",
                (serialized, actor, request_id),
            ).rowcount
            if changed != 1:
                raise sqlite3.OperationalError("chat turn completion claim missing")
            database.execute("DELETE FROM dashboard_chat_active_scopes WHERE actor=? AND request_id=?", (actor, request_id))

    def release_unstarted(self, actor, request_id):
        with self._connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                "SELECT response_json FROM dashboard_chat_turns WHERE actor=? AND request_id=?",
                (actor, request_id),
            ).fetchone()
            if row is None or row[0] is not None:
                return False
            database.execute("DELETE FROM dashboard_chat_active_scopes WHERE actor=? AND request_id=?", (actor, request_id))
            database.execute("DELETE FROM dashboard_chat_turns WHERE actor=? AND request_id=? AND response_json IS NULL", (actor, request_id))
            return True
