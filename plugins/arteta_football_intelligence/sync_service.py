import asyncio
import copy
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass
from functools import partial
from itertools import islice
from typing import Optional

from .ingestion import FootballIngestionService
from .config import DEFAULT_DISCOVERY_TIMEOUT_SECONDS, FOOTBALL_NEWS_RETENTION_DAYS, load_settings
from .models import FootballSyncRun
from .run_lease import SyncRunLease
from .sources.base import FootballSourceRequest
from .vector_index import (
    DIGEST_BATCH_SIZE,
    DIGEST_CLEANUP_PAGE_SIZE,
    rebuild_index_from_sqlite,
    repair_pending_indexes,
    write_pending_digests,
)


class _PartialSourceDiscoveryError(Exception):
    def __init__(self, cause):
        self.cause_type = type(cause).__name__


def _collect_lazy_source_items(iterator, limit):
    collected = []
    try:
        collected.extend(islice(iterator, limit))
    except Exception as exc:
        return collected, exc
    return collected, None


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


class _LazyDiscoveryTimeout(Exception):
    pass


class _DeferredLeaseRelease(object):
    def __init__(self, lease):
        self.lease = lease
        self.worker_finished = False
        self.audit_finished = False
        self.released = False

    def worker_done(self, done):
        if not done.cancelled():
            done.exception()
        self.worker_finished = True
        self._release_if_complete()

    def mark_audit_finished(self):
        self.audit_finished = True
        self._release_if_complete()

    def _release_if_complete(self):
        if self.worker_finished and self.audit_finished and not self.released:
            self.released = True
            self.lease.release()


def _release_lease_after_worker(worker, lease):
    deferred = _DeferredLeaseRelease(lease)
    worker.add_done_callback(deferred.worker_done)
    return deferred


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
        discovery_timeout_seconds=DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
        structured_retention_days=None,
    ):
        self.sqlite_store = sqlite_store
        self.chroma_store = chroma_store
        self.sources = list(sources or [])
        self.discover = discover
        self.select_items = select_items
        self.retention_days = retention_days
        self.structured_retention_days = int(structured_retention_days if structured_retention_days is not None else load_settings().retention_days)
        self.sqlite_store.structured_retention_days = self.structured_retention_days
        self.chroma_store.structured_retention_days = self.structured_retention_days
        if retention_days is not None:
            self.sqlite_store.retention_days = int(retention_days)
            self.chroma_store.retention_days = int(retention_days)
        self.write_digest = write_digest
        self.max_candidates = max(0, int(max_candidates))
        self.discovery_timeout_seconds = float(discovery_timeout_seconds)
        if not math.isfinite(self.discovery_timeout_seconds) or self.discovery_timeout_seconds <= 0:
            raise ValueError("source discovery deadline must be positive and finite")
        self._lock = None

    def _initialize_async_lock(self):
        if self._lock is None:
            self._lock = asyncio.Lock()

    def _request_candidate_limit(self, request):
        requested = getattr(request, "max_candidates", None)
        return int(self.max_candidates if requested is None else requested)

    async def maintain_index(self, action):
        if action not in ("retry", "rebuild"):
            raise ValueError("unknown index maintenance action")
        self._initialize_async_lock()
        if self._lock.locked():
            return None
        async with self._lock:
            worker = asyncio.get_running_loop().run_in_executor(None, self._maintain_index, action)
            def report_completion(done):
                if not done.cancelled():
                    error = done.exception()
                    if error is not None:
                        cause = re.sub(r"[^A-Za-z0-9_]", "", type(error).__name__)[:64]
                        logger.warning("[FootballSync] maintenance failed action=%s cause=%s", action, cause)

            worker.add_done_callback(report_completion)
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
                digests = self._pending_digests(int(time.time()))
                result["failed"] += digests["failed"]
                if digests["errors"]:
                    result["digest_errors"] = digests["errors"]
                return result
            return rebuild_index_from_sqlite(
                self.sqlite_store, self.chroma_store,
                days=max(FOOTBALL_NEWS_RETENTION_DAYS, self.structured_retention_days) if self.retention_days is not None else 3650,
                retention_cutoffs=self._retention_cutoffs(int(time.time())) if self.retention_days is not None else None,
            )
        finally:
            lease.release()

    async def run_sync(self, job_type="manual", requests=None, now=None) -> SyncResult:
        started_at = int(time.time() if now is None else now)
        self._initialize_async_lock()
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
            deferred_lease_release = None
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
                                   if self._request_candidate_limit(request) > 0]
                if not source_requests or not self.sources or self.max_candidates == 0:
                    run.status = "success"
                    return result
                pair_count = len(source_requests) * len(self.sources)
                pair_offset = await _run_sync_storage(self.sqlite_store.discovery_request_offset, run.run_id, pair_count)
                await _run_sync_storage(self._prepare_sync, result, started_at)
                items = []
                next_pair = pair_offset
                queried = set()
                for step in range(len(source_requests) * len(self.sources)):
                    remaining = self.max_candidates - len(items)
                    if remaining <= 0:
                        break
                    pair_index = (pair_offset + step) % pair_count
                    request_index, source_index = divmod(pair_index, len(self.sources))
                    source, request = self.sources[source_index], source_requests[request_index]
                    if request_index not in queried:
                        run.query_count += 1
                        queried.add(request_index)
                    result.sources_attempted += 1
                    try:
                        limit = min(self._request_candidate_limit(request), remaining)
                        if request is not None and hasattr(request, "max_candidates"):
                            bounded_request = copy.copy(request)
                            bounded_request.max_candidates = limit
                        else:
                            bounded_request = FootballSourceRequest(
                                query=getattr(request, "query", ""),
                                event_types=list(getattr(request, "event_types", []) or []),
                                window_start=getattr(request, "window_start", 0),
                                window_end=getattr(request, "window_end", 0),
                                max_candidates=limit,
                            )
                        timeout = source.get("timeout_seconds", self.discovery_timeout_seconds) if isinstance(source, dict) else getattr(source, "timeout_seconds", self.discovery_timeout_seconds)
                        timeout = float(timeout)
                        if not math.isfinite(timeout) or timeout <= 0:
                            raise ValueError("source discovery deadline must be positive and finite")
                        deadline = asyncio.get_running_loop().time() + timeout
                        discovered = await asyncio.wait_for(self.discover(source, bounded_request, started_at), timeout=timeout)
                        request_limit = self._request_candidate_limit(bounded_request)
                        if discovered is not None and not isinstance(discovered, (list, tuple)):
                            worker = asyncio.get_running_loop().run_in_executor(
                                None, _collect_lazy_source_items, discovered,
                                min(remaining, request_limit),
                            )
                            try:
                                discovered, discovery_error = await asyncio.wait_for(
                                    asyncio.shield(worker), timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
                                )
                            except asyncio.TimeoutError as exc:
                                deferred_lease_release = _release_lease_after_worker(worker, lease)
                                raise _LazyDiscoveryTimeout("lazy source discovery timed out") from exc
                            except asyncio.CancelledError:
                                deferred_lease_release = _release_lease_after_worker(worker, lease)
                                raise
                            items.extend(discovered)
                            if discovery_error is not None:
                                raise _PartialSourceDiscoveryError(discovery_error)
                        else:
                            items.extend(islice(discovered if discovered is not None else (), min(remaining, request_limit)))
                        result.sources_succeeded += 1
                    except _LazyDiscoveryTimeout as exc:
                        run.failed_source_count += 1
                        source_id = _safe_source_identity(source, source_index + 1)
                        self._record_error(run, "source[%s]" % source_id, type(exc).__name__)
                        run.status = "partial" if result.sources_succeeded else "failed"
                        next_pair = (pair_index + 1) % pair_count
                        break
                    except Exception as exc:
                        run.failed_source_count += 1
                        source_id = _safe_source_identity(source, source_index + 1)
                        error_type = exc.cause_type if isinstance(exc, _PartialSourceDiscoveryError) else type(exc).__name__
                        self._record_error(run, "source[%s]" % source_id, error_type)
                    next_pair = (pair_index + 1) % pair_count
                run.fetched_count = len(items)
                selected = await _run_sync_storage(self.select_items, items) if self.select_items else items
                result.fetched_items = len(selected)
                await _run_sync_storage(self._ingest_sync_items, selected, result)
                if result.sources_attempted:
                    await _run_sync_storage(self.sqlite_store.advance_discovery_cursor, next_pair, started_at)
                if self.write_digest:
                    try:
                        await _run_sync_storage(self._write_pending_digests, result, started_at)
                    except Exception as exc:
                        result.digest_warning = _safe_error_category(exc)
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
                        except Exception as exc:
                            logger.warning("[FootballSync] final audit failed cause=%s", type(exc).__name__)
                            result.run.status = "failed"
                            self._record_error(result.run, "audit", "final run status could not be persisted")
                finally:
                    if deferred_lease_release is None:
                        lease.release()
                    else:
                        deferred_lease_release.mark_audit_finished()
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
                result.cleanup_warning = _safe_error_category(exc)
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
        self.sqlite_store.restore_retained_cleanup_items(
            FOOTBALL_NEWS_RETENTION_DAYS, started_at, self.structured_retention_days,
        )
        deleted = 0
        digests_checked = False
        while True:
            orphaned_ids = self.sqlite_store.list_pending_chroma_cleanup(DIGEST_CLEANUP_PAGE_SIZE)
            if orphaned_ids:
                self.chroma_store.delete_ids(orphaned_ids)
                self.sqlite_store.clear_pending_chroma_cleanup(orphaned_ids)
            expired_ids = self.sqlite_store.list_expired_chroma_ids(
                FOOTBALL_NEWS_RETENTION_DAYS, now=started_at,
                structured_days=self.structured_retention_days,
                limit=DIGEST_CLEANUP_PAGE_SIZE,
            )
            if expired_ids:
                self.sqlite_store.mark_indexes_for_cleanup(expired_ids)
            if not digests_checked:
                self._cleanup_expired_digests(started_at)
                digests_checked = True
            if not expired_ids:
                return deleted
            self.chroma_store.delete_ids(expired_ids)
            deleted += len(self.sqlite_store.delete_older_than(
                FOOTBALL_NEWS_RETENTION_DAYS, now=started_at,
                chroma_ids=expired_ids,
                structured_days=self.structured_retention_days,
            ))

    def _cleanup_expired_digests(self, now):
        get_page = getattr(self.chroma_store, "get_digest_page", None)
        expired_check = getattr(self.chroma_store, "digest_is_expired", None)
        if not callable(get_page) or not callable(expired_check):
            return
        cutoff, structured_cutoff = self._retention_cutoffs(now)
        offset = 0
        while True:
            page = get_page(offset, DIGEST_CLEANUP_PAGE_SIZE)
            if not page:
                break
            delete_ids = []
            for record in page:
                metadata = record.get("metadata") or {}
                if not expired_check(metadata, cutoff, structured_cutoff):
                    continue
                digest_id = str(record.get("id") or "")
                fetched_at = int(metadata.get("fetched_at") or 0)
                raw_bucket = metadata.get("digest_bucket")
                invalid_bucket = False
                try:
                    bucket = int(raw_bucket) if raw_bucket is not None else None
                    if bucket is not None and bucket < 0:
                        bucket = None
                        invalid_bucket = True
                except (TypeError, ValueError, OverflowError):
                    bucket = None
                    invalid_bucket = raw_bucket is not None
                if bucket is None and not invalid_bucket:
                    match = re.fullmatch(r"football_news_digest_\d+_bucket_(\d+)", digest_id)
                    bucket = int(match.group(1)) if match else None
                if bucket is None:
                    self.sqlite_store.mark_digest_bucket_pending(
                        fetched_at, None, now, FOOTBALL_NEWS_RETENTION_DAYS,
                        self.structured_retention_days, DIGEST_BATCH_SIZE,
                    )
                    delete_ids.append(digest_id)
                    continue
                self.sqlite_store.mark_digest_bucket_pending(
                    fetched_at, int(bucket), now, FOOTBALL_NEWS_RETENTION_DAYS,
                    self.structured_retention_days, DIGEST_BATCH_SIZE,
                )
                delete_ids.append(digest_id)
            if delete_ids:
                self.chroma_store.delete_ids(delete_ids)
            offset += len(page) - len(delete_ids)
            if len(page) < DIGEST_CLEANUP_PAGE_SIZE:
                break

    def _write_pending_digests(self, result, started_at):
        digests = self._pending_digests(started_at)
        result.digest_written = bool(digests["written"])
        if digests["errors"]:
            raise RuntimeError("; ".join(digests["errors"])[:300])

    def _retention_cutoffs(self, now):
        return (now - FOOTBALL_NEWS_RETENTION_DAYS * 86400, now - self.structured_retention_days * 86400)

    def _pending_digests(self, now):
        cutoffs = self._retention_cutoffs(now) if self.retention_days is not None else None
        return write_pending_digests(self.sqlite_store, self.chroma_store,
                                    min_fetched_at=min(cutoffs) if cutoffs else None, retention_cutoffs=cutoffs)

    def _initialize_index(self):
        initialize = getattr(self.chroma_store, "initialize", None)
        if callable(initialize):
            initialize()

    def _record_error(self, run, stage, error):
        message = "%s: %s" % (stage, _safe_error_category(error))
        logger.warning("[FootballSync] %s", message)
        run.error_summary = "; ".join(filter(None, [run.error_summary, message]))[:300]


def _safe_source_identity(source, ordinal):
    if isinstance(source, dict):
        raw = source.get("source_id") or source.get("id")
    else:
        raw = getattr(source, "source_id", None) or getattr(source, "id", None)
    if raw:
        import re

        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(raw))[:48].strip("_.-")
        if safe:
            return safe
    return "configured-%d" % max(1, int(ordinal))


def _safe_error_category(error):
    if isinstance(error, BaseException):
        return type(error).__name__
    value = str(error or "")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", value):
        return value
    return "operation_failed"
