"""Recover legacy clear intent only from retained successful Dashboard audit records."""
import argparse
import json
import re
import secrets
import sqlite3
from datetime import datetime


def migrate_clears(db_path, audit_path, apply=False):
    latest = {}
    with open(audit_path, encoding="utf-8") as audit:
        for line in audit:
            match = re.fullmatch(
                r"([^|]+) \| actor=[^|]+ \| action=profile\.(delete|update) \| target=([^/|]+)/([^|]+) \| result=ok\s*", line,
            )
            if not match:
                continue
            try:
                timestamp = datetime.fromisoformat(match.group(1).strip()).timestamp()
            except ValueError:
                continue
            identity = (match.group(3), match.group(4).strip())
            if identity not in latest or timestamp >= latest[identity][0]:
                latest[identity] = (timestamp, match.group(2))
    candidates = []
    with sqlite3.connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for (group_id, user_id), (cleared_at, action) in latest.items():
            if action != "delete":
                continue
            row = connection.execute(
                "SELECT profile_json FROM players WHERE group_id=? AND user_id=?", (group_id, user_id),
            ).fetchone()
            if not row or row[0] not in (None, "", "{}"):
                continue
            history = connection.execute(
                "SELECT timestamp FROM profile_updates WHERE group_id=? AND user_id=? ORDER BY timestamp DESC,rowid DESC LIMIT 1",
                (group_id, user_id),
            ).fetchone()
            if history:
                try:
                    updated_at = float(history[0])
                except (ValueError, TypeError):
                    try:
                        updated_at = datetime.fromisoformat(str(history[0])).timestamp()
                    except ValueError:
                        continue
                if updated_at >= cleared_at:
                    continue
            candidates.append((group_id, user_id))
            if apply:
                connection.execute(
                    "UPDATE players SET profile_json=? WHERE group_id=? AND user_id=? AND profile_json IS ?",
                    (json.dumps({"_profile_cleared": True, "_profile_revision": secrets.token_hex(16)}), group_id, user_id, row[0]),
                )
        if apply:
            connection.commit()
        else:
            connection.rollback()
    return candidates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--audit", required=True)
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    candidates = migrate_clears(arguments.db, arguments.audit, arguments.apply)
    print(json.dumps({"applied": arguments.apply, "count": len(candidates)}))


if __name__ == "__main__":
    main()
