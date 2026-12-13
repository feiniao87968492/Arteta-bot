from typing import List, Optional
from itertools import islice

from .config import load_settings
from .ingestion import candidate_to_item
from .models import FootballSyncRun
from .sources.base import FootballSourceRequest
from .sync_service import FootballSyncService


class FootballSyncOrchestrator(object):
    def __init__(
        self,
        sqlite_store,
        chroma_store,
        sources,
        source_config,
        entity_catalog,
        settings=None,
    ):
        self.sqlite_store = sqlite_store
        self.chroma_store = chroma_store
        self.sources = list(sources or [])
        self.source_config = source_config
        self.entity_catalog = entity_catalog
        self.settings = settings if settings is not None else load_settings()
        self.service = FootballSyncService(
            sqlite_store, chroma_store, self.sources, self._discover_items,
            max_candidates=self.settings.max_candidates,
            retention_days=self.settings.retention_days,
            structured_retention_days=self.settings.retention_days,
        )

    def _source_request(self, request):
        requested_limit = getattr(request, "max_candidates", None)
        return FootballSourceRequest(
            query=getattr(request, "query", ""),
            event_types=list(getattr(request, "event_types", []) or []),
            window_start=getattr(request, "window_start", 0),
            window_end=getattr(request, "window_end", 0),
            max_candidates=max(0, min(self.service.max_candidates, int(self.service.max_candidates if requested_limit is None else requested_limit))),
        )

    async def _discover_items(self, source, request, fetched_at):
        bounded_request = self._source_request(request)
        candidates = await source.discover(bounded_request)
        return [
            candidate_to_item(candidate, self.source_config, self.entity_catalog, fetched_at)
            for candidate in islice(candidates if candidates is not None else (), bounded_request.max_candidates)
        ]

    async def run_sync(
        self,
        job_type: str,
        requests: Optional[List[object]] = None,
        now: Optional[int] = None,
    ) -> FootballSyncRun:
        if requests is None:
            requests = [
                FootballSourceRequest(
                    query=query, event_types=list(pack.event_types),
                    max_candidates=min(20, self.settings.max_candidates),
                )
                for pack in self.source_config.topic_packs
                for query in pack.queries
            ]
        result = await self.service.run_sync(job_type, requests=[self._source_request(request) for request in requests], now=now)
        return result.run
