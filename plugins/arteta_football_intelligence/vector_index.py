import hashlib
import re
import logging
from datetime import datetime
from typing import List, Optional

from .config import FOOTBALL_NEWS_RETENTION_DAYS, load_settings
from .sqlite_compat import ensure_sqlite_compat
from .evidence import wrap_evidence
from .normalize import category_search_keys, normalize_category

COLLECTION_NAME = "football_news"
SEARCH_DEFAULT_DAYS = 14
SEARCH_MAX_DAYS = FOOTBALL_NEWS_RETENTION_DAYS
SEARCH_COMPATIBILITY_CANDIDATES = 100
DIGEST_BATCH_SIZE = 32
DIGEST_MAX_PAGES = 8
DIGEST_MAX_WORK_ROWS = DIGEST_BATCH_SIZE * DIGEST_MAX_PAGES
DIGEST_CLEANUP_PAGE_SIZE = 100
MAX_DIGEST_DOCUMENT_CHARS = 24000
MAX_FAILURE_SUMMARIES = 5
LOGGER = logging.getLogger(__name__)


def _failure_summary(stage, row, error):
    identity = hashlib.sha256(str(row.get("chroma_id") or "").encode("utf-8")).hexdigest()[:12]
    cause = re.sub(r"[^A-Za-z0-9_]", "", type(error).__name__)[:64]
    return "%s row=%s vector=%s cause=%s" % (stage, int(row.get("id") or 0), identity, cause)


def _report_failures(errors, failed):
    if errors:
        LOGGER.warning("football_index_failures count=%s summaries=%s", failed, "; ".join(errors))


def _retained(row, cutoffs):
    return cutoffs is None or int(row.get("fetched_at") or 0) >= cutoffs[0 if row.get("source_type") == "legacy_portal" else 1]


class StoredFootballNewsItem(object):
    def __init__(self, row: dict):
        self.title = str(row.get("title") or "")
        self.url = str(row.get("url") or "")
        self.source = str(row.get("source") or "")
        self.category = str(row.get("category") or "")
        self.competition = str(row.get("competition") or "")
        self.summary = str(row.get("summary") or "")
        self.published_at = int(row.get("published_at") or 0)
        self.fetched_at = int(row.get("fetched_at") or 0)
        self.content_hash = str(row.get("content_hash") or "")
        self.stored_chroma_id = str(row.get("chroma_id") or "")
        self.stored_row_id = int(row.get("id") or 0)
        self.source_type = str(row.get("source_type") or "media")

    def with_hash(self):
        return self


def build_item_chroma_id(item) -> str:
    if getattr(item, "stored_chroma_id", ""):
        return str(item.stored_chroma_id)
    hashed = item.with_hash() if hasattr(item, "with_hash") else item
    content_hash = str(getattr(hashed, "content_hash", "") or "")
    fetched_at = int(getattr(hashed, "fetched_at", 0) or 0)
    return "football_news_item_%s_%s" % (fetched_at, content_hash[:12])


def _league_category(item):
    value = str(getattr(item, "competition", "") or getattr(item, "category", "") or "")
    return normalize_category(value)


def _matches_category(metadata, category_key):
    if not category_key:
        return True
    metadata = metadata or {}
    return any(
        normalize_category(metadata.get(key)) in category_key
        for key in ("category", "league_category")
    )


def _category_metadata_values(category):
    values = {str(category or "").strip()}
    for key in category_search_keys(category):
        display = key.replace("_", " ")
        values.update((key, display, display.title(), key.replace("_", "-")))
    variants = set()
    for value in values:
        if value:
            variants.update((value, value.lower(), value.upper(), value.title()))
    return sorted(variants)


def build_item_document(item) -> str:
    summary = str(getattr(item, "summary", "") or "")
    published = datetime.fromtimestamp(int(getattr(item, "published_at", 0) or 0)).isoformat()
    fetched = datetime.fromtimestamp(int(getattr(item, "fetched_at", 0) or 0)).isoformat()
    return "\n".join([
        "Football News Item",
        "Category: %s" % (getattr(item, "category", "") or getattr(item, "event_type", "")),
        "Source: %s" % (getattr(item, "source", "") or getattr(item, "source_name", "")),
        "Title: %s" % getattr(item, "title", ""),
        "Summary: %s" % summary,
        "URL: %s" % (getattr(item, "url", "") or getattr(item, "canonical_url", "")),
        "Published At: %s" % published,
        "Fetched At: %s" % fetched,
    ])


def build_digest_document(items: List[object], fetched_at: int) -> str:
    date_text = datetime.fromtimestamp(int(fetched_at)).strftime("%Y-%m-%d %H:%M")
    grouped = {}
    for item in items:
        grouped.setdefault(str(getattr(item, "category", "") or "")[:128], []).append(item)
    lines = ["Daily Football News Digest", "Fetched At: %s" % date_text]
    for category in sorted(grouped.keys()):
        lines.append("")
        lines.append("## %s" % category)
        for item in grouped[category]:
            summary = str(getattr(item, "summary", "") or "") or "%s 来自 %s。" % (
                getattr(item, "title", ""),
                getattr(item, "source", ""),
            )
            lines.append("- %s｜%s｜%s" % (
                str(getattr(item, "title", ""))[:256],
                str(getattr(item, "source", ""))[:128],
                summary[:160],
            ))
    return "\n".join(lines)[:MAX_DIGEST_DOCUMENT_CHARS]


class FootballNewsChromaStore(object):
    def __init__(
        self,
        chroma_dir: str,
        collection=None,
        collection_name: str = COLLECTION_NAME,
        retention_days: Optional[int] = None,
    ):
        self.chroma_dir = chroma_dir
        self.collection_name = collection_name
        self.collection = collection
        self.client = None
        self._ready = collection is not None
        self.retention_days = int(retention_days if retention_days is not None else load_settings().retention_days)
        self.structured_retention_days = self.retention_days

    def initialize(self) -> None:
        if self.collection is not None:
            self._ready = True
            return
        ensure_sqlite_compat()
        import chromadb
        from chromadb.config import Settings

        self.client = chromadb.PersistentClient(
            path=self.chroma_dir,
            settings=Settings(anonymized_telemetry=False),
        )
        try:
            self.collection = self.client.get_collection(self.collection_name)
        except Exception:
            self.collection = self.client.create_collection(self.collection_name)
        self._ready = True

    def add_item(self, item) -> str:
        if not self._ready or self.collection is None:
            raise RuntimeError("football_news collection is not ready")
        hashed = item.with_hash() if hasattr(item, "with_hash") else item
        chroma_id = build_item_chroma_id(hashed)
        self.collection.add(
            documents=[build_item_document(hashed)],
            metadatas=[{
                "kind": "item",
                "source_type": getattr(hashed, "source_type", "legacy_portal"),
                "category": getattr(hashed, "category", "") or getattr(hashed, "event_type", ""),
                "league_category": _league_category(hashed),
                "source": getattr(hashed, "source", "") or getattr(hashed, "source_name", ""),
                "url": getattr(hashed, "url", "") or getattr(hashed, "canonical_url", ""),
                "published_at": int(getattr(hashed, "published_at", 0) or 0),
                "fetched_at": int(getattr(hashed, "fetched_at", 0) or 0),
            }],
            ids=[chroma_id],
        )
        return chroma_id

    def contains_item(self, chroma_id: str) -> bool:
        if not self._ready or self.collection is None:
            raise RuntimeError("football_news collection is not ready")
        result = self.collection.get(ids=[str(chroma_id)], include=[])
        return bool(result.get("ids"))

    def update_item(self, item) -> str:
        if not self._ready or self.collection is None:
            raise RuntimeError("football_news collection is not ready")
        hashed = item.with_hash() if hasattr(item, "with_hash") else item
        chroma_id = build_item_chroma_id(hashed)
        self.collection.update(
            ids=[chroma_id],
            documents=[build_item_document(hashed)],
            metadatas=[{
                "kind": "item",
                "source_type": getattr(hashed, "source_type", "legacy_portal"),
                "category": getattr(hashed, "category", "") or getattr(hashed, "event_type", ""),
                "league_category": _league_category(hashed),
                "source": getattr(hashed, "source", "") or getattr(hashed, "source_name", ""),
                "url": getattr(hashed, "url", "") or getattr(hashed, "canonical_url", ""),
                "published_at": int(getattr(hashed, "published_at", 0) or 0),
                "fetched_at": int(getattr(hashed, "fetched_at", 0) or 0),
            }],
        )
        return chroma_id

    def add_digest(self, items: List[object], fetched_at: int) -> str:
        if not self._ready or self.collection is None:
            raise RuntimeError("football_news collection is not ready")
        digest_hash = hashlib.sha1("|".join([
            str((item.with_hash() if hasattr(item, "with_hash") else item).content_hash)
            for item in items
        ]).encode("utf-8")).hexdigest()
        chroma_id = "football_news_digest_%s_%s" % (int(fetched_at), digest_hash[:12])
        digest_bucket = None
        if items and all(getattr(item, "stored_row_id", 0) > 0 for item in items):
            buckets = {(item.stored_row_id - 1) // DIGEST_BATCH_SIZE for item in items}
            if len(buckets) != 1:
                raise ValueError("digest must use one persisted row bucket")
            digest_bucket = next(iter(buckets))
            chroma_id = "football_news_digest_%s_bucket_%s" % (int(fetched_at), digest_bucket)
        writer = self.collection.update if self.contains_item(chroma_id) else self.collection.add
        source_types = {getattr(item, "source_type", "legacy_portal") for item in items}
        writer(
            documents=[build_digest_document(items, fetched_at)],
            metadatas=[{
                "kind": "daily_digest",
                "source_type": next(iter(source_types)) if len(source_types) == 1 else "mixed",
                "category": "all",
                "source": "football_news_sync",
                "url": "",
                "published_at": int(fetched_at),
                "fetched_at": int(fetched_at),
                "digest_bucket": digest_bucket if digest_bucket is not None else -1,
            }],
            ids=[chroma_id],
        )
        return chroma_id

    def delete_ids(self, chroma_ids: List[str]) -> None:
        if not chroma_ids:
            return
        if not self._ready or self.collection is None:
            raise RuntimeError("football_news collection is not ready")
        self.collection.delete(ids=chroma_ids)
        if self.collection.get(ids=chroma_ids, include=[]).get("ids"):
            raise RuntimeError("football_news vector deletion was incomplete")

    def get_digest_page(self, offset: int, limit: int = DIGEST_CLEANUP_PAGE_SIZE) -> List[dict]:
        if not self._ready or self.collection is None:
            raise RuntimeError("football_news collection is not ready")
        result = self.collection.get(
            where={"kind": "daily_digest"}, include=["metadatas"],
            limit=max(1, int(limit)), offset=max(0, int(offset)),
        )
        return [
            {"id": str(chroma_id), "metadata": metadata or {}}
            for chroma_id, metadata in zip(result.get("ids", []), result.get("metadatas", []))
        ]

    @staticmethod
    def digest_is_expired(metadata: dict, cutoff: int, structured_cutoff=None) -> bool:
        structured_cutoff = cutoff if structured_cutoff is None else structured_cutoff
        source_type = (metadata or {}).get("source_type")
        expiry_cutoff = (
            cutoff if source_type == "legacy_portal" else
            max(cutoff, structured_cutoff) if source_type == "mixed" else
            structured_cutoff if source_type else min(cutoff, structured_cutoff)
        )
        try:
            fetched_at = int((metadata or {}).get("fetched_at", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        return fetched_at < expiry_cutoff

    def list_expired_digest_ids(self, cutoff: int, structured_cutoff=None) -> List[str]:
        expired = []
        offset = 0
        while True:
            page = self.get_digest_page(offset, DIGEST_CLEANUP_PAGE_SIZE)
            if not page:
                break
            expired.extend(
                item["id"] for item in page
                if self.digest_is_expired(item["metadata"], cutoff, structured_cutoff)
            )
            offset += len(page)
            if len(page) < DIGEST_CLEANUP_PAGE_SIZE:
                break
        return expired

    def search(
        self,
        query: str,
        category: Optional[str] = None,
        days: int = SEARCH_DEFAULT_DAYS,
        now: Optional[int] = None,
        n_results: int = 8,
    ) -> str:
        import time

        if not self._ready or self.collection is None:
            return "足球新闻向量库尚未初始化。"
        if not query:
            return "请提供要查询的足球新闻关键词。"
        output_limit = max(0, int(n_results))
        if not output_limit:
            return "没有找到符合时间范围的足球新闻。"
        safe_days = max(
            1,
            min(
                int(SEARCH_DEFAULT_DAYS if days is None else days),
                max(FOOTBALL_NEWS_RETENTION_DAYS, self.retention_days, self.structured_retention_days),
            ),
        )
        current = int(now or time.time())
        cutoff = current - safe_days * 86400
        category_keys = set(category_search_keys(category)) if category else None
        available_count = _search_candidate_count(self.collection)
        if available_count == 0:
            return "足球新闻库暂无可用内容。"
        where = {"$and": [{"fetched_at": {"$gte": cutoff}}, {"$or": [
            {"$and": [{"source_type": "legacy_portal"}, {"fetched_at": {"$gte": current - FOOTBALL_NEWS_RETENTION_DAYS * 86400}}]},
            {"$and": [{"source_type": "mixed"}, {"fetched_at": {"$gte": current - min(FOOTBALL_NEWS_RETENTION_DAYS, self.structured_retention_days) * 86400}}]},
            {"$and": [{"source_type": {"$ne": "legacy_portal"}}, {"source_type": {"$ne": "mixed"}}, {"fetched_at": {"$gte": current - self.structured_retention_days * 86400}}]},
        ]}]}
        if category_keys:
            categories = _category_metadata_values(category)
            where["$and"].append({"$or":
                [{"category": value} for value in categories]
                + [{"league_category": value} for value in category_keys]
            })
        legacy_where = {"fetched_at": {"$gte": max(cutoff, current - max(FOOTBALL_NEWS_RETENTION_DAYS, self.structured_retention_days) * 86400)}}
        if category_keys:
            legacy_where = {"$and": [legacy_where, {"$or": [
                {"category": value} for value in _category_metadata_values(category)
            ]}]}
        candidate_limit = (
            output_limit
            if available_count is None
            else min(output_limit, available_count)
        )
        legacy_limit = (
            max(candidate_limit, SEARCH_COMPATIBILITY_CANDIDATES)
            if available_count is None
            else min(max(candidate_limit, SEARCH_COMPATIBILITY_CANDIDATES), available_count)
        )
        try:
            results = self.collection.query(
                query_texts=[query],
                n_results=candidate_limit,
                where=where,
            )
        except Exception:
            return "足球新闻检索失败。"
        try:
            legacy_results = self.collection.query(
                query_texts=[query],
                n_results=legacy_limit,
                where=legacy_where,
            )
        except Exception:
            legacy_results = {}
        candidates = []
        for query_results, legacy_only in ((results, False), (legacy_results, True)):
            distances = query_results.get("distances", [[]])[0]
            for position, (doc, meta) in enumerate(zip(
                query_results.get("documents", [[]])[0], query_results.get("metadatas", [[]])[0],
            )):
                if legacy_only and meta.get("source_type"):
                    continue
                if not _matches_category(meta, category_keys):
                    continue
                distance = distances[position] if position < len(distances) else None
                candidates.append((doc, meta, float(distance) if distance is not None else float("inf")))
        candidates.sort(key=lambda candidate: candidate[2])
        lines = []
        seen = set()
        for doc, meta, distance in candidates:
            try:
                fetched_at = int(meta.get("fetched_at", 0) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            identity = (doc, str(meta.get("url") or ""), fetched_at)
            if fetched_at < cutoff or self.digest_is_expired(meta, current - FOOTBALL_NEWS_RETENTION_DAYS * 86400,
                                                           current - self.structured_retention_days * 86400) or identity in seen:
                continue
            seen.add(identity)
            date_text = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d") if fetched_at else "未知日期"
            source = meta.get("source", "未知来源")
            url = meta.get("url", "")
            kind = meta.get("kind", "item")
            first_line = doc.split("\n")[0] if doc else ""
            title_match = re.search(r"Title: (.+)", doc)
            summary_match = re.search(r"Summary: (.+)", doc)
            title = title_match.group(1) if title_match else first_line
            summary = summary_match.group(1) if summary_match else doc[:180]
            line = "• [%s] %s｜%s｜%s" % (date_text, title, source, summary[:180])
            if url and kind == "item":
                line += "｜%s" % url
            lines.append(line)
            if len(lines) >= output_limit:
                break
        return wrap_evidence("[足球情报状态：unverified；向量检索未经 SQLite 新鲜度/冲突核验，需要联网核实。]\n" + "\n".join(lines)) if lines else "没有找到符合时间范围的足球新闻。"


def _search_candidate_count(collection) -> Optional[int]:
    try:
        return max(0, int(collection.count()))
    except Exception:
        return None


def repair_pending_indexes(sqlite_store, chroma_store, limit: int = 100) -> dict:
    attempted = 0
    repaired = 0
    failed = 0
    errors = []
    per_status_limit = max(1, int(limit))
    sqlite_store.ensure_repair_identities()
    rows = sqlite_store.list_index_repair_items(limit=per_status_limit)
    for row in rows:
        attempted += 1
        item = StoredFootballNewsItem(row)
        chroma_id = str(row.get("chroma_id") or build_item_chroma_id(item))
        try:
            sqlite_store.mark_digest_pending([chroma_id])
            contains_item = getattr(chroma_store, "contains_item", None)
            if callable(contains_item) and contains_item(chroma_id):
                chroma_store.update_item(item)
            else:
                chroma_store.add_item(item)
            sqlite_store.mark_index_status(chroma_id, "ready", retry_attempt=True)
            repaired += 1
        except Exception as exc:
            sqlite_store.mark_index_status(chroma_id, "failed", retry_attempt=True)
            failed += 1
            if len(errors) < MAX_FAILURE_SUMMARIES:
                errors.append(_failure_summary("retry", row, exc))
    _report_failures(errors, failed)
    result = {"attempted": attempted, "repaired": repaired, "failed": failed}
    if errors:
        result["errors"] = errors
    return result


def rebuild_index_from_sqlite(sqlite_store, chroma_store, days: int = 3650, now: Optional[int] = None, retention_cutoffs=None) -> dict:
    import time

    current = int(now or time.time())
    sqlite_store.ensure_repair_identities()
    rows = sqlite_store.list_recent_items(days=days, now=current)
    rows = [row for row in rows if _retained(row, retention_cutoffs)]
    sqlite_store.mark_indexes_for_rebuild([str(row["chroma_id"]) for row in rows if row.get("index_status") != "cleanup_pending"])
    attempted = 0
    rebuilt = 0
    failed = 0
    errors = []
    for row in rows:
        if row.get("index_status") == "cleanup_pending":
            continue
        attempted += 1
        item = StoredFootballNewsItem(row)
        chroma_id = str(row.get("chroma_id") or build_item_chroma_id(item))
        try:
            contains_item = getattr(chroma_store, "contains_item", None)
            if callable(contains_item) and contains_item(chroma_id):
                chroma_store.update_item(item)
            else:
                chroma_store.add_item(item)
            sqlite_store.mark_index_status(chroma_id, "ready")
            rebuilt += 1
        except Exception as exc:
            sqlite_store.mark_index_status(chroma_id, "failed")
            failed += 1
            if len(errors) < MAX_FAILURE_SUMMARIES:
                errors.append(_failure_summary("rebuild", row, exc))
    _report_failures(errors, failed)
    digests = write_pending_digests(sqlite_store, chroma_store, min_fetched_at=current - int(days) * 86400, retention_cutoffs=retention_cutoffs)
    return {
        "attempted": attempted, "rebuilt": rebuilt, "failed": failed + digests["failed"],
        "digests_written": digests["written"], "digest_errors": digests["errors"],
        "errors": errors,
    }


def write_pending_digests(sqlite_store, chroma_store, min_fetched_at=None, retention_cutoffs=None) -> dict:
    watermark = sqlite_store.digest_retry_watermark()
    cursor, upper_id = sqlite_store.digest_retry_position()
    resumed_round = bool(upper_id)
    if not upper_id:
        upper_id = sqlite_store.start_digest_retry_round(min_fetched_at, watermark)
    written = 0
    errors = []
    failed = 0
    remaining = DIGEST_MAX_WORK_ROWS
    while upper_id and remaining >= DIGEST_BATCH_SIZE + 1:
        pending = sqlite_store.list_pending_digest_items(
            limit=1, min_fetched_at=min_fetched_at,
            max_attempted_at=watermark, after_id=cursor, at_or_before_id=upper_id,
        )
        remaining -= len(pending)
        if not pending:
            sqlite_store.complete_digest_retry_round()
            if not resumed_round:
                break
            resumed_round = False
            cursor = 0
            upper_id = sqlite_store.start_digest_retry_round(min_fetched_at, watermark)
            continue
        representative = pending[0]
        fetched_at = int(representative["fetched_at"])
        rows = sqlite_store.list_digest_batch(representative["id"], fetched_at, DIGEST_BATCH_SIZE)
        remaining -= len(rows)
        if not rows:
            break
        attempt_recorded = False
        try:
            sqlite_store.mark_digest_attempted(
                [int(row["id"]) for row in rows], cursor_id=int(representative["id"]),
                round_upper_id=upper_id,
            )
            attempt_recorded = True
            retained = [row for row in rows if _retained(row, retention_cutoffs)]
            if not retained:
                continue
            chroma_store.add_digest([StoredFootballNewsItem(row) for row in retained], fetched_at)
            sqlite_store.mark_digest_written([str(row["chroma_id"]) for row in retained])
            written += 1
        except Exception as exc:
            failed += 1
            if len(errors) < MAX_FAILURE_SUMMARIES:
                errors.append(_failure_summary("digest", representative, exc))
            if not attempt_recorded:
                break
    _report_failures(errors, failed)
    return {"written": written, "failed": failed, "errors": errors}
