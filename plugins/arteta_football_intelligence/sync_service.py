import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from .ingestion import FootballIngestionService
from .models import FootballSyncRun
from .vector_index import rebuild_index_from_sqlite, repair_pending_indexes


logger = logging.getLogger(__name__)


@dataclass
class SyncResult:
    sources_attempted: int = 0
    sources_succeeded: int = 0
    fetched_items: int = 0
    inserted_items: int = 0
    duplicate_items: int = 0
    digest_written: bool = False
    cleanup_deleted: int = 0
    cleanup_warning: str = ""
    failed_index_items: int = 0
    digest_warning: str = ""
    run: Optional[FootballSyncRun] = None


class FootballSyncService(object):
    def __init__(
        self, sqlite_store, chroma_store, sources, discover,
        select_items=None, retention_days=None, write_digest=False,
    ):
        self.sqlite_store = sqlite_store
        self.chroma_store = chroma_store
        self.sources = list(sources or [])
        self.discover = discover
        self.select_items = select_items
        self.retention_days = retention_days
        self.write_digest = write_digest
        self._lock = asyncio.Lock()

    async def maintain_index(self, action):
        if action not in ("retry", "rebuild"):
            raise ValueError("unknown index maintenance action")
        if self._lock.locked():
            return None
        async with self._lock:
            if action == "retry":
                return repair_pending_indexes(self.sqlite_store, self.chroma_store)
            return rebuild_index_from_sqlite(self.sqlite_store, self.chroma_store)

    async def run_sync(self, job_type="manual", requests=None, now=None) -> SyncResult:
        started_at = int(time.time() if now is None else now)
        if self._lock.locked():
            return SyncResult(run=FootballSyncRun(
                run_id="", job_type=job_type, started_at=started_at,
                finished_at=started_at, status="skipped",
                error_summary="sync already running",
            ))
        async with self._lock:
            run = self.sqlite_store.start_sync_run(
                job_type, "%s_%s" % (job_type, uuid.uuid4().hex), now=started_at,
            )
            result = SyncResult(run=run)
            try:
                items = []
                for request in list(requests) if requests is not None else [None]:
                    run.query_count += 1
                    for source in self.sources:
                        result.sources_attempted += 1
                        try:
                            discovered = await self.discover(source, request, started_at)
                            items.extend(discovered)
                            result.sources_succeeded += 1
                        except Exception as exc:
                            run.failed_source_count += 1
                            self._record_error(run, "source", exc)
                run.fetched_count = len(items)
                selected = self.select_items(items) if self.select_items else items
                result.fetched_items = len(selected)
                ingestion = FootballIngestionService(self.sqlite_store, self.chroma_store)
                indexed_items = []
                for item in selected:
                    ingested = ingestion.ingest_item(item)
                    if ingested.duplicate:
                        result.duplicate_items += 1
                    elif ingested.inserted:
                        result.inserted_items += 1
                        if ingested.index_status == "ready":
                            indexed_items.append(item)
                        else:
                            result.failed_index_items += 1
                            self._record_error(run, "index", ingested.error_summary)
                if self.write_digest and indexed_items:
                    try:
                        self.chroma_store.add_digest(indexed_items, started_at)
                        result.digest_written = True
                    except Exception as exc:
                        result.digest_warning = "%s: %s" % (type(exc).__name__, exc)
                        self._record_error(run, "digest", exc)
                if self.retention_days is not None:
                    try:
                        old_ids = self.sqlite_store.list_expired_chroma_ids(self.retention_days, now=started_at)
                        self.chroma_store.delete_ids(old_ids)
                        deleted_ids = self.sqlite_store.delete_older_than(self.retention_days, now=started_at)
                        result.cleanup_deleted = len(deleted_ids)
                    except Exception as exc:
                        result.cleanup_warning = "%s: %s" % (type(exc).__name__, exc)
                        self._record_error(run, "cleanup", exc)
                run.status = "success" if result.sources_succeeded else "failed"
                if result.failed_index_items or result.digest_warning or result.cleanup_warning:
                    run.status = "partial" if result.sources_succeeded else "failed"
            except asyncio.CancelledError:
                run.status = "failed"
                self._record_error(run, "sync", "cancelled")
                raise
            except Exception as exc:
                run.status = "failed"
                self._record_error(run, "sync", exc)
                raise
            finally:
                run.inserted_count = result.inserted_items
                run.duplicate_count = result.duplicate_items
                self.sqlite_store.finish_sync_run(run, now=now)
            return result

    def _record_error(self, run, stage, error):
        message = "%s: %s" % (stage, error)
        logger.warning("[FootballSync] %s", message)
        run.error_summary = "; ".join(filter(None, [run.error_summary, message]))[:300]
