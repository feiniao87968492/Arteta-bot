from typing import List, Optional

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
    ):
        self.sqlite_store = sqlite_store
        self.chroma_store = chroma_store
        self.sources = list(sources or [])
        self.source_config = source_config
        self.entity_catalog = entity_catalog
        self.service = FootballSyncService(
            sqlite_store, chroma_store, self.sources, self._discover_items,
        )

    async def _discover_items(self, source, request, fetched_at):
        candidates = await source.discover(request)
        return [
            candidate_to_item(candidate, self.source_config, self.entity_catalog, fetched_at)
            for candidate in candidates
        ]

    async def run_sync(
        self,
        job_type: str,
        requests: Optional[List[object]] = None,
        now: Optional[int] = None,
    ) -> FootballSyncRun:
        if requests is None:
            requests = [
                FootballSourceRequest(query=query, event_types=list(pack.event_types))
                for pack in self.source_config.topic_packs
                for query in pack.queries
            ]
        result = await self.service.run_sync(job_type, requests=requests, now=now)
        return result.run
