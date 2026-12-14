import hashlib
import html
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from typing import Dict, Iterator, List, Optional, Tuple

from .models import FootballSyncRun
from .schema import INDEX_STATUSES, ensure_football_intelligence_schema
from .run_lease import SyncRunLease
from .config import load_settings
from .normalize import category_search_keys, normalize_category


PENDING_DIGEST_SQL = (
    "SELECT * FROM football_news_items WHERE digest_status = 'pending' AND index_status = 'ready' "
    "AND fetched_at >= ? ORDER BY fetched_at, id LIMIT ?"
)
DIGEST_RETRY_RANGE_SQL = (
    "SELECT * FROM football_news_items WHERE digest_status = 'pending' "
    "AND index_status = 'ready' AND fetched_at >= ? AND digest_attempted_at <= ? "
    "AND id > ? AND id <= ? ORDER BY id LIMIT ?"
)


class DuplicateIdentityConflict(ValueError):
    pass


def normalize_title(title: str) -> str:
    text = html.unescape(title or "")
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("　", " ")
    text = re.sub(r"[！!。；;，,：:]+", "", text)
    text = re.sub(r"[—–−]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def build_content_hash(title: str, source: str) -> str:
    normalized = "%s|%s" % (normalize_title(title), str(source or "").strip())
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


def _with_hash(item):
    if hasattr(item, "with_hash"):
        return item.with_hash()
    if getattr(item, "content_hash", ""):
        return item
    item.content_hash = build_content_hash(
        str(getattr(item, "title", "") or ""),
        str(getattr(item, "source", "") or getattr(item, "source_name", "") or ""),
    )
    return item


class FootballNewsSQLiteStore(object):
    def __init__(self, db_path: str, retention_days: Optional[int] = None):
        self.db_path = db_path
        self.retention_days = int(retention_days if retention_days is not None else load_settings().retention_days)
        self.structured_retention_days = self.retention_days

    def initialize(self) -> None:
        parent = os.path.dirname(self.db_path)
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            ensure_football_intelligence_schema(conn)
        finally:
            conn.close()

    def insert_item(self, item, chroma_id: str) -> bool:
        return self._insert_item_with_status(item, chroma_id, "ready")

    def insert_pending_item(self, item, chroma_id: str) -> bool:
        return self._insert_item_with_status(item, chroma_id, "pending")

    def replace_expired_pending_item(self, item, chroma_id: str, existing: Dict[str, object]) -> bool:
        return self._insert_item_with_status(item, chroma_id, "pending", replacing=existing)

    def _insert_item_with_status(self, item, chroma_id: str, index_status: str, replacing=None) -> bool:
        hashed = _with_hash(item)
        conn = sqlite3.connect(self.db_path)
        try:
            try:
                if replacing is not None:
                    conn.execute("BEGIN IMMEDIATE")
                    occupied_id = conn.execute(
                        "SELECT 1 FROM football_news_items WHERE chroma_id = ? AND id != ? LIMIT 1",
                        (str(chroma_id), int(replacing["id"])),
                    ).fetchone()
                    if occupied_id is not None:
                        conn.rollback()
                        return False
                    updated = conn.execute(
                        "UPDATE football_news_items SET chroma_id = ?, url = ?, title = ?, source = ?, category = ?, "
                        "summary = ?, published_at = ?, fetched_at = ?, content_hash = ?, canonical_url = ?, "
                        "source_domain = ?, source_type = ?, source_level = ?, event_type = ?, competition = ?, "
                        "teams_json = ?, players_json = ?, coaches_json = ?, status = ?, confidence = ?, "
                        "story_cluster_id = ?, last_verified_at = ?, expires_at = ?, evidence_urls_json = ?, "
                        "index_status = 'pending', digest_status = 'pending', digest_attempted_at = 0, updated_at = ? "
                        "WHERE id = ? AND chroma_id = ? AND fetched_at = ? AND index_status = 'cleanup_pending'",
                        (
                            chroma_id,
                            str(getattr(hashed, "url", "") or getattr(hashed, "canonical_url", "") or ""),
                            str(getattr(hashed, "title", "") or ""),
                            str(getattr(hashed, "source", "") or getattr(hashed, "source_name", "") or ""),
                            str(getattr(hashed, "category", "") or getattr(hashed, "competition", "") or ""),
                            str(getattr(hashed, "summary", "") or ""),
                            int(getattr(hashed, "published_at", 0) or 0),
                            int(getattr(hashed, "fetched_at", 0) or 0),
                            str(getattr(hashed, "content_hash", "") or ""),
                            str(getattr(hashed, "canonical_url", "") or getattr(hashed, "url", "") or ""),
                            str(getattr(hashed, "source_domain", "") or ""),
                            str(getattr(hashed, "source_type", "") or "legacy_portal"),
                            str(getattr(hashed, "source_level", "") or "unknown"),
                            str(getattr(hashed, "event_type", "") or "other"),
                            str(getattr(hashed, "competition", "") or ""),
                            json.dumps(list(getattr(hashed, "teams", []) or []), ensure_ascii=False),
                            json.dumps(list(getattr(hashed, "players", []) or []), ensure_ascii=False),
                            json.dumps(list(getattr(hashed, "coaches", []) or []), ensure_ascii=False),
                            str(getattr(hashed, "status", "") or "reported"),
                            float(getattr(hashed, "confidence", 0.0) or 0.0),
                            str(getattr(hashed, "story_cluster_id", "") or ""),
                            int(getattr(hashed, "last_verified_at", 0) or 0),
                            int(getattr(hashed, "expires_at", 0) or 0),
                            json.dumps(list(getattr(hashed, "evidence_urls", []) or []), ensure_ascii=False),
                            int(time.time()),
                            replacing["id"], replacing["chroma_id"], replacing["fetched_at"],
                        ),
                    )
                    if updated.rowcount != 1:
                        conn.rollback()
                        return False
                    conn.execute(
                        "INSERT OR IGNORE INTO football_chroma_cleanup(chroma_id, created_at) VALUES (?, ?)",
                        (str(replacing["chroma_id"]), int(time.time())),
                    )
                    conn.commit()
                    return True
                conn.execute("BEGIN IMMEDIATE")
                occupied_id = conn.execute(
                    "SELECT 1 FROM football_news_items WHERE chroma_id = ? LIMIT 1",
                    (str(chroma_id),),
                ).fetchone()
                if occupied_id is not None:
                    conn.rollback()
                    return False
                conn.execute(
                    """
                    INSERT INTO football_news_items
                    (chroma_id, url, title, source, category, summary, published_at, fetched_at, content_hash,
                     canonical_url, source_domain, source_type, source_level, event_type, competition,
                     teams_json, players_json, coaches_json, status, confidence, story_cluster_id,
                     last_verified_at, expires_at, evidence_urls_json, index_status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chroma_id,
                        str(getattr(hashed, "url", "") or getattr(hashed, "canonical_url", "") or ""),
                        str(getattr(hashed, "title", "") or ""),
                        str(getattr(hashed, "source", "") or getattr(hashed, "source_name", "") or ""),
                        str(getattr(hashed, "category", "") or getattr(hashed, "competition", "") or ""),
                        str(getattr(hashed, "summary", "") or ""),
                        int(getattr(hashed, "published_at", 0) or 0),
                        int(getattr(hashed, "fetched_at", 0) or 0),
                        str(getattr(hashed, "content_hash", "") or ""),
                        str(getattr(hashed, "canonical_url", "") or getattr(hashed, "url", "") or ""),
                        str(getattr(hashed, "source_domain", "") or ""),
                        str(getattr(hashed, "source_type", "") or "legacy_portal"),
                        str(getattr(hashed, "source_level", "") or "unknown"),
                        str(getattr(hashed, "event_type", "") or "other"),
                        str(getattr(hashed, "competition", "") or ""),
                        json.dumps(list(getattr(hashed, "teams", []) or []), ensure_ascii=False),
                        json.dumps(list(getattr(hashed, "players", []) or []), ensure_ascii=False),
                        json.dumps(list(getattr(hashed, "coaches", []) or []), ensure_ascii=False),
                        str(getattr(hashed, "status", "") or "reported"),
                        float(getattr(hashed, "confidence", 0.0) or 0.0),
                        str(getattr(hashed, "story_cluster_id", "") or ""),
                        int(getattr(hashed, "last_verified_at", 0) or 0),
                        int(getattr(hashed, "expires_at", 0) or 0),
                        json.dumps(list(getattr(hashed, "evidence_urls", []) or []), ensure_ascii=False),
                        str(index_status or "pending"),
                        int(time.time()),
                    ),
                )
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                conn.rollback()
                return False
        finally:
            conn.close()

    def mark_index_status(self, chroma_id: str, status: str, retry_attempt: bool = False) -> None:
        if status not in INDEX_STATUSES:
            raise ValueError("invalid football index status")
        conn = sqlite3.connect(self.db_path)
        try:
            if retry_attempt:
                conn.execute(
                    "UPDATE football_news_items SET index_status = ?, updated_at = MAX(?, "
                    "COALESCE((SELECT MAX(updated_at) + 1 FROM football_news_items), 0)) WHERE chroma_id = ?",
                    (status, int(time.time()), chroma_id),
                )
            else:
                conn.execute(
                    "UPDATE football_news_items SET index_status = ?, updated_at = ? WHERE chroma_id = ?",
                    (status, int(time.time()), chroma_id),
                )
            conn.commit()
        finally:
            conn.close()

    def find_existing_item(self, item) -> Optional[Dict[str, object]]:
        hashed = _with_hash(item)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM football_news_items WHERE url = ? OR content_hash = ? ORDER BY id",
                (
                    str(getattr(hashed, "url", "") or getattr(hashed, "canonical_url", "") or ""),
                    str(getattr(hashed, "content_hash", "") or ""),
                ),
            ).fetchall()
            if len(rows) > 1:
                raise DuplicateIdentityConflict("URL/content hash match distinct stored rows: %s" % ", ".join(
                    str(row["chroma_id"]) for row in rows
                ))
            return dict(rows[0]) if rows else None
        finally:
            conn.close()

    def chroma_id_exists(self, chroma_id: str) -> bool:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT 1 FROM football_news_items WHERE chroma_id = ? LIMIT 1",
                (str(chroma_id),),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def mark_indexes_for_cleanup(self, chroma_ids: List[str]) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "UPDATE football_news_items SET index_status = 'cleanup_pending', updated_at = ? WHERE chroma_id = ?",
                [(int(time.time()), str(chroma_id)) for chroma_id in chroma_ids],
            )
            conn.commit()
        finally:
            conn.close()

    def list_pending_chroma_cleanup(self, limit: int = 100) -> List[str]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return [row[0] for row in conn.execute(
                "SELECT chroma_id FROM football_chroma_cleanup ORDER BY created_at, chroma_id LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()]

    def clear_pending_chroma_cleanup(self, chroma_ids: List[str]) -> None:
        identities = list(dict.fromkeys(str(value) for value in chroma_ids if value))
        if not identities:
            return
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executemany(
                "DELETE FROM football_chroma_cleanup WHERE chroma_id = ?",
                [(identity,) for identity in identities],
            )

    def list_pending_digest_items(
        self, limit: Optional[int] = 100, min_fetched_at: Optional[int] = None,
        max_attempted_at: Optional[int] = None, after_id: Optional[int] = None,
        at_or_before_id: Optional[int] = None,
    ) -> List[Dict[str, object]]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            cutoff = int(min_fetched_at) if min_fetched_at is not None else -9223372036854775808
            if at_or_before_id is not None:
                row_limit = max(1, min(int(limit or 32), 100))
                rows = conn.execute(
                    DIGEST_RETRY_RANGE_SQL,
                    (cutoff, int(max_attempted_at), int(after_id or 0), int(at_or_before_id), row_limit),
                ).fetchall()
            elif max_attempted_at is None:
                rows = conn.execute(PENDING_DIGEST_SQL, (cutoff, max(1, int(limit)) if limit is not None else -1)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM football_news_items WHERE digest_status = 'pending' AND index_status = 'ready' "
                    "AND fetched_at >= ? AND digest_attempted_at <= ? ORDER BY digest_attempted_at, fetched_at, id LIMIT ?",
                    (cutoff, int(max_attempted_at), max(1, min(int(limit or 32), 100))),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def digest_retry_watermark(self) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            return int(conn.execute("SELECT COALESCE(MAX(digest_attempted_at), 0) FROM football_news_items").fetchone()[0])

    def digest_retry_position(self) -> Tuple[int, int]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT continuation_token FROM football_sync_cursors WHERE source_key = 'digest_retry_rows'",
            ).fetchone()
        try:
            cursor, upper_id = str(row[0]).split(":", 1) if row else ("0", "0")
            return int(cursor), int(upper_id)
        except (TypeError, ValueError):
            return 0, 0

    def start_digest_retry_round(self, min_fetched_at: Optional[int], max_attempted_at: int) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            cutoff = int(min_fetched_at) if min_fetched_at is not None else -9223372036854775808
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM football_news_items WHERE digest_status = 'pending' "
                "AND index_status = 'ready' AND fetched_at >= ? AND digest_attempted_at <= ?",
                (cutoff, int(max_attempted_at)),
            ).fetchone()
            upper_id = int(row[0] or 0)
            return upper_id

    def complete_digest_retry_round(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "DELETE FROM football_sync_cursors WHERE source_key = 'digest_retry_rows'",
            )

    def list_digest_batch(self, row_id: int, fetched_at: int, batch_size: int) -> List[Dict[str, object]]:
        first = ((int(row_id) - 1) // batch_size) * batch_size + 1
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                "SELECT * FROM football_news_items WHERE id >= ? AND id < ? AND fetched_at = ? "
                "AND index_status = 'ready' ORDER BY id LIMIT ?",
                (first, first + batch_size, int(fetched_at), batch_size),
            ).fetchall()]

    def mark_digest_attempted(self, row_ids: List[int], cursor_id: int, round_upper_id: int) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = int(conn.execute("SELECT COALESCE(MAX(digest_attempted_at), 0) + 1 FROM football_news_items").fetchone()[0])
            conn.executemany("UPDATE football_news_items SET digest_attempted_at = ? WHERE id = ?", [(attempt, int(row_id)) for row_id in row_ids])
            if row_ids:
                conn.execute(
                    "INSERT OR REPLACE INTO football_sync_cursors "
                    "(source_key, last_success_at, continuation_token, updated_at) "
                    "VALUES ('digest_retry_rows', 0, ?, ?)",
                    ("%d:%d" % (cursor_id, round_upper_id), int(time.time())),
                )

    def ensure_repair_identities(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id, chroma_id, url, content_hash, fetched_at FROM football_news_items AS item "
                "WHERE trim(chroma_id) = '' OR id != (SELECT MIN(id) FROM football_news_items WHERE chroma_id = item.chroma_id) ORDER BY id"
            ).fetchall()
            for row_id, old_id, url, content_hash, fetched_at in rows:
                if str(old_id or "").strip():
                    conn.execute(
                        "UPDATE football_news_items SET digest_status = 'pending', "
                        "index_status = CASE WHEN index_status = 'cleanup_pending' THEN index_status ELSE 'pending' END "
                        "WHERE id = (SELECT MIN(id) FROM football_news_items WHERE chroma_id = ?)",
                        (old_id,),
                    )
                identity = hashlib.sha1(("%s|%s|%s|%s" % (row_id, url, content_hash, fetched_at)).encode("utf-8")).hexdigest()[:16]
                base = "football_news_repair_%s_%s" % (row_id, identity)
                candidate = base
                suffix = 0
                while conn.execute("SELECT 1 FROM football_news_items WHERE chroma_id = ? AND id != ?", (candidate, row_id)).fetchone():
                    suffix += 1
                    candidate = "%s_%s" % (base, suffix)
                conn.execute(
                    "UPDATE football_news_items SET chroma_id = ?, digest_status = 'pending', "
                    "index_status = CASE WHEN index_status = 'cleanup_pending' THEN index_status ELSE 'pending' END WHERE id = ?",
                    (candidate, row_id),
                )

    def mark_digest_written(self, chroma_ids: List[str]) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "UPDATE football_news_items SET digest_status = 'written' WHERE chroma_id = ?",
                [(str(chroma_id),) for chroma_id in chroma_ids],
            )
            conn.commit()
        finally:
            conn.close()

    def mark_digest_pending(self, chroma_ids: List[str]) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "UPDATE football_news_items SET digest_status = 'pending' WHERE chroma_id = ?",
                [(str(chroma_id),) for chroma_id in chroma_ids],
            )
            conn.commit()
        finally:
            conn.close()

    def mark_digest_bucket_pending(
        self, fetched_at: int, bucket: Optional[int], now: int, portal_days: int,
        structured_days: int, batch_size: int,
    ) -> int:
        first_id = int(bucket or 0) * int(batch_size) + 1
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.execute(
                "UPDATE football_news_items SET digest_status = 'pending' "
                "WHERE fetched_at = ? AND (? IS NULL OR (id >= ? AND id < ?)) AND index_status = 'ready' "
                "AND digest_status = 'written' AND fetched_at >= "
                "CASE WHEN source_type = 'legacy_portal' THEN ? ELSE ? END",
                (
                    int(fetched_at), bucket, first_id, first_id + int(batch_size),
                    int(now) - int(portal_days) * 86400,
                    int(now) - int(structured_days) * 86400,
                ),
            )
            conn.commit()
            return int(cursor.rowcount)
        finally:
            conn.close()

    def mark_indexes_for_rebuild(self, chroma_ids: List[str]) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executemany(
                "UPDATE football_news_items SET index_status = 'pending', digest_status = 'pending' "
                "WHERE chroma_id = ? AND index_status != 'cleanup_pending'",
                [(str(chroma_id),) for chroma_id in chroma_ids],
            )

    def list_index_repair_items(self, limit: int = 100) -> List[Dict[str, object]]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM football_news_items WHERE index_status IN ('pending', 'failed') "
                "ORDER BY updated_at, fetched_at, id LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def list_items_by_index_status(self, status: str, limit: int = 100) -> List[Dict[str, object]]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT *
                FROM football_news_items
                WHERE index_status = ?
                ORDER BY fetched_at DESC, id DESC
                LIMIT ?
                """,
                (str(status or ""), int(limit)),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def list_recent_items(
        self,
        days: int,
        now: Optional[int] = None,
        category: Optional[str] = None,
    ) -> List[Dict[str, object]]:
        return list(self.iter_recent_items(days, now, category))

    def iter_recent_items(
        self,
        days: int,
        now: Optional[int] = None,
        category: Optional[str] = None,
        event_types: Optional[List[str]] = None,
        verified_since: Optional[int] = None,
    ) -> Iterator[Dict[str, object]]:
        current = int(now or time.time())
        cutoff = current - int(days) * 86400
        sql = """
            SELECT *
            FROM football_news_items
            WHERE fetched_at >= ?
        """
        params = [cutoff]
        if category:
            category_keys = category_search_keys(category)
            placeholders = ",".join("?" for unused in category_keys)
            sql += " AND (category = ? OR lower(replace(replace(trim(category), ' ', '_'), '-', '_')) IN ("
            sql += placeholders + ") OR lower(replace(replace(trim(competition), ' ', '_'), '-', '_')) IN ("
            sql += placeholders + "))"
            params.extend([str(category)] + list(category_keys) + list(category_keys))
        if event_types:
            placeholders = ",".join("?" for event_type in event_types)
            sql += " AND COALESCE(NULLIF(event_type, ''), 'other') IN (" + placeholders + ")"
            params.extend(event_types)
        if verified_since is not None:
            sql += " AND COALESCE(NULLIF(last_verified_at, 0), NULLIF(fetched_at, 0), published_at) >= ?"
            params.append(verified_since)
        sql += " ORDER BY fetched_at DESC, id DESC"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute(sql, params):
                yield dict(row)

    def restore_retained_cleanup_items(self, days: int, now: int, structured_days: int) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            cursor = conn.execute(
                "UPDATE football_news_items SET index_status = 'pending', digest_status = 'pending', updated_at = ? "
                "WHERE index_status = 'cleanup_pending' AND fetched_at >= "
                "CASE WHEN source_type = 'legacy_portal' THEN ? ELSE ? END",
                (int(now), int(now) - int(days) * 86400, int(now) - int(structured_days) * 86400),
            )
            return int(cursor.rowcount)

    def restore_cleanup_pending_item(
        self, chroma_id: str, now: int, portal_days: int, structured_days: int,
    ) -> bool:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            cursor = conn.execute(
                "UPDATE football_news_items SET index_status = 'pending', digest_status = 'pending', updated_at = ? "
                "WHERE chroma_id = ? AND index_status = 'cleanup_pending' AND fetched_at >= "
                "CASE WHEN source_type = 'legacy_portal' THEN ? ELSE ? END",
                (
                    int(now), str(chroma_id),
                    int(now) - int(portal_days) * 86400,
                    int(now) - int(structured_days) * 86400,
                ),
            )
            return cursor.rowcount == 1

    def discovery_request_offset(self, run_id: str, request_count: int) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            cursor = conn.execute(
                "SELECT continuation_token FROM football_sync_cursors WHERE source_key = 'canonical_sync_pairs'",
            ).fetchone()
        return int(cursor[0]) % request_count if cursor and request_count else 0

    def advance_discovery_cursor(self, next_pair: int, now: int) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO football_sync_cursors "
                "(source_key, last_success_at, continuation_token, updated_at) "
                "VALUES ('canonical_sync_pairs', 0, ?, ?)",
                (str(int(next_pair)), int(now)),
            )

    def list_expired_chroma_ids(
        self, days: int, now: Optional[int] = None, structured_days=None, limit: int = 100,
    ) -> List[str]:
        current = int(now or time.time())
        portal_cutoff = current - int(days) * 86400
        structured_cutoff = current - int(structured_days if structured_days is not None else days) * 86400
        conn = sqlite3.connect(self.db_path)
        try:
            return [row[0] for row in conn.execute(
                "SELECT chroma_id FROM football_news_items WHERE "
                "(source_type = 'legacy_portal' AND fetched_at < ?) OR "
                "((source_type IS NULL OR source_type != 'legacy_portal') AND fetched_at < ?) "
                "ORDER BY fetched_at, id LIMIT ?",
                (portal_cutoff, structured_cutoff, max(1, int(limit))),
            ).fetchall()]
        finally:
            conn.close()

    def delete_older_than(self, days: int, now: Optional[int] = None, chroma_ids: Optional[List[str]] = None, structured_days=None) -> List[str]:
        current = int(now or time.time())
        portal_cutoff = current - int(days) * 86400
        structured_cutoff = current - int(structured_days if structured_days is not None else days) * 86400
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if chroma_ids is None:
                portal_rows = conn.execute(
                    "SELECT id, chroma_id, source_type, fetched_at FROM football_news_items "
                    "WHERE source_type = 'legacy_portal' AND fetched_at < ?",
                    (portal_cutoff,),
                ).fetchall()
                structured_rows = conn.execute(
                    "SELECT id, chroma_id, source_type, fetched_at FROM football_news_items "
                    "WHERE (source_type IS NULL OR source_type != 'legacy_portal') AND fetched_at < ?",
                    (structured_cutoff,),
                ).fetchall()
                candidates = portal_rows + structured_rows
            else:
                candidates = []
                identities = list(dict.fromkeys(str(value) for value in chroma_ids if value))
                for identity in identities:
                    candidates.extend(conn.execute(
                        "SELECT id, chroma_id, source_type, fetched_at FROM football_news_items WHERE chroma_id = ?",
                        (identity,),
                    ).fetchall())
            candidates.sort(key=lambda row: (row[3] or 0, row[0]))
            deleted_ids = []
            for row_id, chroma_id, source_type, fetched_at in candidates:
                portal_owned = source_type == "legacy_portal"
                cutoff = portal_cutoff if portal_owned else structured_cutoff
                if int(fetched_at or 0) < cutoff:
                    if portal_owned:
                        cursor = conn.execute(
                            "DELETE FROM football_news_items WHERE id = ? AND chroma_id = ? "
                            "AND source_type = 'legacy_portal' AND fetched_at < ?",
                            (row_id, chroma_id, cutoff),
                        )
                    elif source_type is None:
                        cursor = conn.execute(
                            "DELETE FROM football_news_items WHERE id = ? AND chroma_id = ? "
                            "AND source_type IS NULL AND fetched_at < ?",
                            (row_id, chroma_id, cutoff),
                        )
                    else:
                        cursor = conn.execute(
                            "DELETE FROM football_news_items WHERE id = ? AND chroma_id = ? "
                            "AND source_type = ? AND fetched_at < ?",
                            (row_id, chroma_id, source_type, cutoff),
                        )
                    if cursor.rowcount:
                        deleted_ids.append(chroma_id)
                else:
                    conn.execute(
                        "UPDATE football_news_items SET index_status = 'pending', digest_status = 'pending', "
                        "updated_at = ? WHERE id = ? AND chroma_id = ?",
                        (current, row_id, chroma_id),
                    )
            conn.commit()
            return deleted_ids
        finally:
            conn.close()

    def start_sync_run(self, job_type: str, run_id: str, now: Optional[int] = None, lease_owned: bool = False) -> FootballSyncRun:
        started_at = int(now or time.time())
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO football_sync_runs
                (run_id, job_type, started_at, finished_at, status, lease_owner)
                VALUES (?, ?, ?, 0, 'running', ?)
                """,
                (run_id, job_type, started_at, "football-sync-v1" if lease_owned else ""),
            )
            conn.commit()
        finally:
            conn.close()
        return FootballSyncRun(run_id=run_id, job_type=job_type, started_at=started_at)

    def finish_sync_run(self, run: FootballSyncRun, now: Optional[int] = None) -> FootballSyncRun:
        finished_at = int(now or time.time())
        run.finished_at = finished_at
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                UPDATE football_sync_runs
                SET finished_at = ?,
                    status = ?,
                    query_count = ?,
                    fetched_count = ?,
                    inserted_count = ?,
                    updated_count = ?,
                    duplicate_count = ?,
                    failed_source_count = ?,
                    error_summary = ?
                WHERE run_id = ?
                """,
                (
                    int(run.finished_at),
                    str(run.status),
                    int(run.query_count),
                    int(run.fetched_count),
                    int(run.inserted_count),
                    int(run.updated_count),
                    int(run.duplicate_count),
                    int(run.failed_source_count),
                    str(run.error_summary or ""),
                    str(run.run_id),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return run

    def latest_sync_run(self) -> Dict[str, object]:
        lease = SyncRunLease(self.db_path)
        if lease.acquire():
            try:
                self.recover_interrupted_sync_runs()
            finally:
                lease.release()
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                """
                SELECT *
                FROM football_sync_runs
                ORDER BY started_at DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row is not None else {}
        finally:
            conn.close()

    def recover_interrupted_sync_runs(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE football_sync_runs SET status = 'failed', finished_at = ?, "
                "error_summary = substr(error_summary || '; sync interrupted before audit completion', 1, 300) "
                "WHERE status = 'running' AND lease_owner = 'football-sync-v1'",
                (int(time.time()),),
            )
            conn.commit()
        finally:
            conn.close()

    def has_unknown_running_sync_runs(self) -> bool:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            return conn.execute(
                "SELECT 1 FROM football_sync_runs WHERE status = 'running' AND lease_owner != 'football-sync-v1' LIMIT 1"
            ).fetchone() is not None

    def latest_successful_sync_run(self) -> Dict[str, object]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM football_sync_runs WHERE status = 'success' ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row is not None else {}
        finally:
            conn.close()

    def count_items_by_index_status(self, status: str) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return int(conn.execute(
                "SELECT COUNT(*) FROM football_news_items WHERE index_status = ?",
                (status,),
            ).fetchone()[0])
        finally:
            conn.close()

    def count_news_items(self) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM football_news_items").fetchone()[0])
        finally:
            conn.close()
