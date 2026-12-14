import copy
import hashlib
from dataclasses import dataclass
from typing import Optional

from .classification import classify_event
from .clustering import build_story_cluster_id
from .dedupe import canonical_content_fingerprint
from .entities import extract_entities
from .models import FootballNewsItem
from .normalize import normalize_published_time, normalize_url
from .source_ranking import confidence_for_source, source_level_for_url
from .storage import DuplicateIdentityConflict
from .vector_index import build_item_chroma_id


@dataclass
class IngestionResult:
    inserted: bool
    duplicate: bool = False
    index_status: str = ""
    chroma_id: str = ""
    error_summary: str = ""


def candidate_to_item(candidate, source_config, entity_catalog, fetched_at: int) -> FootballNewsItem:
    canonical_url = normalize_url(getattr(candidate, "url", ""))
    title = str(getattr(candidate, "title", "") or "")
    summary = str(getattr(candidate, "snippet", "") or "")
    classification = classify_event(title, summary)
    entities = extract_entities("%s %s" % (title, summary), entity_catalog)
    published_at, reason_codes = normalize_published_time(getattr(candidate, "published_time", ""), fetched_at)
    source_level = source_level_for_url(canonical_url, source_config)
    confidence = confidence_for_source(
        source_level,
        has_body=bool(summary),
        has_published_time="published_time_inferred" not in reason_codes,
    )
    content_hash = canonical_content_fingerprint(title, getattr(candidate, "source_name", ""), canonical_url)
    story_cluster_id = build_story_cluster_id(
        classification.event_type,
        entities.teams,
        entities.players,
        entities.competitions[0] if entities.competitions else "",
        published_at or fetched_at,
    )
    return FootballNewsItem(
        news_id=content_hash,
        title=title,
        summary=summary,
        canonical_url=canonical_url,
        source_name=str(getattr(candidate, "source_name", "") or ""),
        source_domain=str(getattr(candidate, "source_name", "") or ""),
        source_type="media",
        source_level=source_level,
        event_type=classification.event_type,
        competition=entities.competitions[0] if entities.competitions else "",
        teams=entities.teams,
        players=entities.players,
        coaches=[],
        published_at=published_at,
        fetched_at=int(fetched_at),
        last_verified_at=int(fetched_at),
        expires_at=0,
        status=classification.status,
        confidence=confidence,
        story_cluster_id=story_cluster_id,
        content_hash=content_hash,
        evidence_urls=[canonical_url] if canonical_url else [],
    )


class FootballIngestionService(object):
    def __init__(self, sqlite_store, chroma_store):
        self.sqlite_store = sqlite_store
        self.chroma_store = chroma_store

    def ingest_item(self, item: FootballNewsItem, replacing=None) -> IngestionResult:
        base_chroma_id = build_item_chroma_id(item)
        identity = "%s\n%s" % (
            str(getattr(item, "canonical_url", "") or getattr(item, "url", "") or ""),
            str(getattr(item, "content_hash", "") or ""),
        )
        collision_suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        chroma_id = base_chroma_id
        indexed_item = item
        inserted = False
        for attempt in range(17):
            if attempt:
                chroma_id = "%s_collision_%s_%d" % (base_chroma_id, collision_suffix, attempt)
            inserted = (self.sqlite_store.replace_expired_pending_item(item, chroma_id, replacing)
                        if replacing is not None else self.sqlite_store.insert_pending_item(item, chroma_id))
            if inserted:
                indexed_item = copy.copy(item)
                indexed_item.stored_chroma_id = chroma_id
                break
            try:
                existing = self.sqlite_store.find_existing_item(item)
            except DuplicateIdentityConflict as exc:
                return IngestionResult(
                    inserted=False, duplicate=True, index_status="conflict",
                    error_summary=type(exc).__name__,
                )
            replacing_same_row = (
                existing is not None and replacing is not None
                and int(existing.get("id") or 0) == int(replacing.get("id") or 0)
            )
            if existing and not replacing_same_row:
                index_status = str(existing.get("index_status") or "pending")
                return IngestionResult(
                    inserted=False, duplicate=True,
                    chroma_id=str(existing.get("chroma_id") or chroma_id),
                    index_status=index_status,
                    error_summary="duplicate item remains %s" % index_status if index_status != "ready" else "",
                )
            if not self.sqlite_store.chroma_id_exists(chroma_id):
                return IngestionResult(
                    inserted=False, index_status="failed", chroma_id=chroma_id,
                    error_summary="football item insert was rejected",
                )
        if not inserted:
            return IngestionResult(
                inserted=False, index_status="failed", chroma_id=chroma_id,
                error_summary="football vector identity collision limit reached",
            )
        try:
            self.chroma_store.add_item(indexed_item)
        except Exception as exc:
            self.sqlite_store.mark_index_status(chroma_id, "failed")
            return IngestionResult(
                inserted=True,
                index_status="failed",
                chroma_id=chroma_id,
                error_summary=type(exc).__name__,
            )
        self.sqlite_store.mark_index_status(chroma_id, "ready")
        return IngestionResult(inserted=True, index_status="ready", chroma_id=chroma_id)
