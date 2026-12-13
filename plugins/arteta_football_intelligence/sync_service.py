import asyncio
import copy
import logging
import time
import uuid
from dataclasses import dataclass
from functools import partial
from typing import Optional

from .ingestion import FootballIngestionService
from .models import FootballSyncRun
from .run_lease import SyncRunLease
from .vector_index import rebuild_index_from_sqlite, repair_pending_indexes, write_pending_digests


logger = logging.getLogger(__name__)


async def _run_sync_storage(callback, *args, **kwargs):
    worker = asyncio.get_running_loop().run_in_executor(None, partial(callback, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if not worker.cancelled():
            worker.exception()
        raise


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
        select_items=None, retention_days=None, write_digest=False, max_candidates=1000,
    ):
        self.sqlite_store = sqlite_store
        self.chroma_store = chroma_store
        self.sources = list(sources or [])
        self.discover = discover
        self.select_items = select_items
        self.retention_days = retention_days
        if retention_days is not None:
            self.sqlite_store.retention_days = int(retention_days)
            self.chroma_store.retention_days = int(retention_days)
        self.write_digest = write_digest
        self.max_candidates = max(0, int(max_candidates))
        self._lock = asyncio.Lock()

    async def maintain_index(self, action):
        if action not in ("retry", "rebuild"):
            raise ValueError("unknown index maintenance action")
        if self._lock.locked():
            return None
        async with self._lock:
            worker = asyncio.get_running_loop().run_in_executor(None, self._maintain_index, action)
            worker.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            return await asyncio.shield(worker)

    def _maintain_index(self, action):
        lease = SyncRunLease(self.sqlite_store.db_path)
        if not lease.acquire():
            return None
        try:
            self.sqlite_store.recover_interrupted_sync_runs()
            if self.sqlite_store.has_unknown_running_sync_runs():
                return None
            self._initialize_index()
            self.sqlite_store.ensure_repair_identities()
            if self.retention_days is not None:
                self._cleanup_expired(int(time.time()))
            if action == "retry":
                result = repair_pending_indexes(self.sqlite_store, self.chroma_store)
                cutoff = int(time.time()) - int(self.retention_days) * 86400 if self.retention_days is not None else None
                digests = write_pending_digests(self.sqlite_store, self.chroma_store, min_fetched_at=cutoff)
                result["failed"] += digests["failed"]
                return result
            return rebuild_index_from_sqlite(
                self.sqlite_store, self.chroma_store,
                days=self.retention_days if self.retention_days is not None else 3650,
            )
        finally:
            lease.release()

    async def run_sync(self, job_type="manual", requests=None, now=None) -> SyncResult:
        started_at = int(time.time() if now is None else now)
        if self._lock.locked():
            return SyncResult(run=FootballSyncRun(
                run_id="", job_type=job_type, started_at=started_at,
                finished_at=started_at, status="skipped",
                error_summary="sync already running",
            ))
        async with self._lock:
            lease = SyncRunLease(self.sqlite_store.db_path)
            if not lease.acquire():
                return SyncResult(run=FootballSyncRun(
                    run_id="", job_type=job_type, started_at=started_at,
                    finished_at=started_at, status="skipped", error_summary="sync already running",
                ))
            result = SyncResult()
            try:
                await _run_sync_storage(self._begin_sync, result, job_type, started_at)
                if result.run is None:
                    return SyncResult(run=FootballSyncRun(
                        run_id="", job_type=job_type, started_at=started_at, finished_at=started_at,
                        status="skipped", error_summary="legacy sync running: drain old workers and reconcile legacy audit before cutover",
                    ))
                run = result.run
                source_requests = list(requests) if requests is not None else [None]
                source_requests = [request for request in source_requests
                                   if request is None or int(getattr(request, "max_candidates", self.max_candidates)) > 0]
                if not source_requests or self.max_candidates == 0:
                    run.status = "success"
                    return result
                await _run_sync_storage(self._prepare_sync, result, started_at)
                items = []
                for request in source_requests:
                    if len(items) >= self.max_candidates:
                        break
                    run.query_count += 1
                    for source in self.sources:
                        remaining = self.max_candidates - len(items)
                        if remaining <= 0:
                            break
                        result.sources_attempted += 1
                        try:
                            bounded_request = request
                            if request is not None and hasattr(request, "max_candidates"):
                                bounded_request = copy.copy(request)
                                bounded_request.max_candidates = min(
                                    int(request.max_candidates), remaining,
                                )
                            discovered = await self.discover(source, bounded_request, started_at)
                            request_limit = int(getattr(bounded_request, "max_candidates", remaining))
                            items.extend(list(discovered or [])[:min(remaining, request_limit)])
                            result.sources_succeeded += 1
                        except Exception as exc:
                            run.failed_source_count += 1
                            self._record_error(run, "source", exc)
                run.fetched_count = len(items)
                selected = await _run_sync_storage(self.select_items, items) if self.select_items else items
                result.fetched_items = len(selected)
                await _run_sync_storage(self._ingest_sync_items, selected, result)
                if self.write_digest:
                    try:
                        await _run_sync_storage(self._write_pending_digests, result, started_at)
                    except Exception as exc:
                        result.digest_warning = "%s: %s" % (type(exc).__name__, exc)
                        self._record_error(run, "digest", exc)
                run.status = "success" if result.sources_succeeded else "failed"
                if run.failed_source_count or result.failed_index_items or result.digest_warning or result.cleanup_warning:
                    run.status = "partial" if result.sources_succeeded else "failed"
            except asyncio.CancelledError:
                if result.run is not None:
                    result.run.status = "failed"
                    self._record_error(result.run, "sync", "cancelled")
                raise
            except Exception as exc:
                if result.run is None:
                    raise
                result.run.status = "failed"
                self._record_error(result.run, "sync", exc)
            finally:
                try:
                    if result.run is not None:
                        result.run.inserted_count = result.inserted_items
                        result.run.duplicate_count = result.duplicate_items
                        try:
                            await _run_sync_storage(self.sqlite_store.finish_sync_run, result.run, now=now)
                        except Exception:
                            logger.exception("[FootballSync] could not persist final sync audit")
                            result.run.status = "failed"
                            self._record_error(result.run, "audit", "final run status could not be persisted")
                finally:
                    lease.release()
            return result

    def _begin_sync(self, result, job_type, started_at):
        self.sqlite_store.recover_interrupted_sync_runs()
        if self.sqlite_store.has_unknown_running_sync_runs():
            return
        result.run = self.sqlite_store.start_sync_run(
            job_type, "%s_%s" % (job_type, uuid.uuid4().hex), now=started_at, lease_owned=True,
        )

    def _prepare_sync(self, result, started_at):
        self._initialize_index()
        self.sqlite_store.ensure_repair_identities()
        if self.retention_days is not None:
            try:
                result.cleanup_deleted = self._cleanup_expired(started_at)
            except Exception as exc:
                result.cleanup_warning = "%s: %s" % (type(exc).__name__, exc)
                self._record_error(result.run, "cleanup", exc)

    def _ingest_sync_items(self, selected, result):
        ingestion = FootballIngestionService(self.sqlite_store, self.chroma_store)
        for item in selected:
            ingested = ingestion.ingest_item(item)
            if ingested.duplicate:
                result.duplicate_items += 1
                if ingested.index_status != "ready":
                    result.failed_index_items += 1
                    self._record_error(result.run, "index", ingested.error_summary or "duplicate item remains %s" % ingested.index_status)
            elif ingested.inserted:
                result.inserted_items += 1
                if ingested.index_status != "ready":
                    result.failed_index_items += 1
                    self._record_error(result.run, "index", ingested.error_summary)

    def _cleanup_expired(self, started_at):
        expired_ids = self.sqlite_store.list_expired_chroma_ids(self.retention_days, now=started_at)
        if expired_ids:
            self.sqlite_store.mark_indexes_for_cleanup(expired_ids)
        list_digests = getattr(self.chroma_store, "list_expired_digest_ids", None)
        digest_ids = list_digests(started_at - int(self.retention_days) * 86400) if callable(list_digests) else []
        if expired_ids or digest_ids:
            self.chroma_store.delete_ids(expired_ids + digest_ids)
        if not expired_ids:
            return 0
        return len(self.sqlite_store.delete_older_than(
            self.retention_days, now=started_at, chroma_ids=expired_ids,
        ))

    def _write_pending_digests(self, result, started_at):
        cutoff = started_at - int(self.retention_days) * 86400 if self.retention_days is not None else None
        digests = write_pending_digests(self.sqlite_store, self.chroma_store, min_fetched_at=cutoff)
        result.digest_written = bool(digests["written"])
        if digests["errors"]:
            raise RuntimeError("; ".join(digests["errors"])[:300])

    def _initialize_index(self):
        initialize = getattr(self.chroma_store, "initialize", None)
        if callable(initialize):
            initialize()

    def _record_error(self, run, stage, error):
        message = "%s: %s" % (stage, error)
        logger.warning("[FootballSync] %s", message)
        run.error_summary = "; ".join(filter(None, [run.error_summary, message]))[:300]
