import asyncio
import json
import re
import unicodedata
from datetime import datetime, timezone
from html import unescape

import httpx

from ..context import ToolContext
from ..providers.http_client import get_shared_async_client
from ..registry import ToolSpec, ensure_tool
from ..result import ToolResult


SITE_API = "https://site.api.espn.com/apis/site/v2/sports/soccer"
WEB_API = "https://site.web.api.espn.com/apis/common/v3"


def normalized_name(value):
    translated = str(value).translate(str.maketrans({"Ø": "O", "ø": "o", "Ł": "L", "ł": "l"}))
    return "".join(character for character in unicodedata.normalize("NFKD", translated).lower() if character.isalnum())


async def _get_json(url, params=None):
    for attempt in range(2):
        try:
            response = await get_shared_async_client().get(url, params=params, timeout=10, follow_redirects=False)
            response.raise_for_status()
            return response.json()
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            if attempt or (status and status not in {429, 500, 502, 503, 504}):
                raise
            await asyncio.sleep(0.3)


def _story_text(value):
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", str(value or "")))).strip()[:8000]


async def _resolve_player(canonical):
    for query in dict.fromkeys([canonical, canonical.split()[-1]]):
        try:
            search = await _get_json(WEB_API + "/search", {"query": query, "mode": "prefix", "type": "player", "limit": 10})
        except (httpx.TransportError, httpx.HTTPStatusError):
            continue
        candidates = [item for item in search.get("items", []) if item.get("sport") == "soccer"]
        athlete = next((item for item in candidates if normalized_name(item.get("displayName")) == normalized_name(canonical)), None)
        if athlete and str(athlete.get("id", "")).isdigit():
            return athlete
    return None


def _completed_events(data):
    now = datetime.now(timezone.utc)
    result = []
    for event in data.get("events", []):
        competition = (event.get("competitions") or [{}])[0]
        if not competition.get("status", {}).get("type", {}).get("completed"):
            continue
        try:
            occurred = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
        except (ValueError, KeyError):
            continue
        if occurred <= now:
            result.append(event)
    return result


async def get_player_recent_match(ctx: ToolContext, player: str) -> ToolResult:
    from ..routing.freshness import PLAYER_ALIASES

    canonical = PLAYER_ALIASES.get(player.lower(), player)
    athlete = await _resolve_player(canonical)
    if athlete is None:
        return _result({"status": "miss", "player": canonical})
    athlete_id = str(athlete["id"])
    if not athlete_id.isdigit():
        return _result({"status": "miss", "player": canonical})
    overview = await _get_json(WEB_API + "/sports/soccer/all/athletes/{0}/overview".format(athlete_id))
    filters = overview.get("statistics", {}).get("filters", [])
    teams = [option for item in filters if item.get("name") == "team" for option in item.get("options", [])]
    team_ids = [str(item["value"]) for item in teams if str(item.get("value", "")).isdigit()]
    for relation in athlete.get("teamRelationships", []):
        team_id = str(relation.get("core", {}).get("id", ""))
        if team_id.isdigit() and team_id not in team_ids:
            team_ids.append(team_id)
    schedules = await asyncio.gather(*[_get_json(SITE_API + "/all/teams/{0}/schedule".format(team_id)) for team_id in team_ids[:4]], return_exceptions=True)
    events = [event for schedule in schedules if isinstance(schedule, dict) for event in _completed_events(schedule)]
    if not events:
        return _result({"status": "miss", "player": canonical})
    event = max(events, key=lambda item: item["date"])
    summary_url = SITE_API + "/all/summary"
    summary = await _get_json(summary_url, {"event": event["id"]})
    roster_entry = next((entry for roster in summary.get("rosters", []) for entry in roster.get("roster", []) if str(entry.get("athlete", {}).get("id")) == athlete_id), None)
    stats = {item["name"]: item.get("displayValue", item.get("value")) for item in (roster_entry or {}).get("stats", [])}
    appeared = bool(roster_entry and (roster_entry.get("starter") or roster_entry.get("subbedIn") or float(stats.get("appearances", 0) or 0) > 0)) if summary.get("rosters") else None
    articles = [{"headline": item.get("headline"), "story": _story_text(item.get("story"))} for item in summary.get("news", {}).get("articles", []) if item.get("story")] if isinstance(summary.get("news"), dict) else []
    article = summary.get("article") or {}
    if article.get("story"):
        articles.append({"headline": article.get("headline"), "story": _story_text(article["story"])})
    return _result({
        "status": "fresh" if appeared is not None and all(isinstance(schedule, dict) for schedule in schedules) else "partial", "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "player": athlete.get("displayName"), "match_date": event["date"], "match": event["name"],
        "appeared": appeared, "starter": (roster_entry or {}).get("starter", False), "subbed_out": (roster_entry or {}).get("subbedOut"), "stats": stats,
        "score": [{"team": item.get("team", {}).get("displayName"), "score": item.get("score", {}).get("displayValue") if isinstance(item.get("score"), dict) else item.get("score")} for item in event.get("competitions", [{}])[0].get("competitors", [])],
        "report": articles, "source": "ESPN", "source_url": summary_url + "?event=" + event["id"],
        "news": [{"headline": item.get("headline"), "date": item.get("lastModified"), "description": item.get("description"), "url": item.get("links", {}).get("web", {}).get("href")} for item in overview.get("news", [])[:4]],
        "coverage": "latest completed match among current club and national team schedules; if absent, report did not play, do not invent a rating",
    })


def _result(data):
    return ToolResult(name="get_player_recent_match", permission="safe_read", status="ok", content=json.dumps(data, ensure_ascii=False), metadata={"current_match": data})


def register_tools():
    ensure_tool(ToolSpec(
        name="get_player_recent_match", description="实时查询球员当前俱乐部及国家队最新已完成比赛、日期、对手、出场和技术统计；评价发挥前优先使用。",
        parameters={"type": "object", "additionalProperties": False, "properties": {"player": {"type": "string", "minLength": 1, "maxLength": 100}}, "required": ["player"]},
        handler=get_player_recent_match, category="football", timeout_seconds=45,
        parallel_safe=True, concurrency_group="football_http", idempotent=True,
    ))


async def current_source_leads(query):
    from ..routing.freshness import PLAYER_ALIASES

    lowered = query.lower()
    if "python" in lowered and any(marker in lowered for marker in ("最新", "version", "版本")):
        import re

        url = "https://www.python.org/downloads/"
        response = await get_shared_async_client().get(url, timeout=12)
        response.raise_for_status()
        versions = re.findall(r"Download Python (\d+\.\d+\.\d+)", response.text)
        return [{"title": "Python official downloads", "href": url, "body": "Current stable download: Python " + versions[0]}] if versions else []
    if any(marker in lowered for marker in ("积分榜", "standings", "排名")) and any(marker in lowered for marker in ("英超", "premier", "arsenal", "阿森纳")):
        url = "https://site.api.espn.com/apis/v2/sports/soccer/eng.1/standings"
        data = await _get_json(url)
        entries = [entry for child in data.get("children", []) for entry in child.get("standings", {}).get("entries", [])]
        rows = [{"team": entry.get("team", {}).get("displayName"), "stats": {item["name"]: item.get("displayValue") for item in entry.get("stats", [])}} for entry in entries]
        return [{"title": "ESPN Premier League current standings", "href": url, "body": json.dumps(rows, ensure_ascii=False), "date": datetime.now(timezone.utc).isoformat()}] if rows else []
    if any(marker in lowered for marker in ("阿森纳", "arsenal")) and any(marker in lowered for marker in ("下一场", "下场", "fixture", "打谁")):
        url = SITE_API + "/all/teams/359/schedule?fixture=true"
        data = await _get_json(url)
        now = datetime.now(timezone.utc)
        events = [event for event in data.get("events", []) if event.get("date") and datetime.fromisoformat(event["date"].replace("Z", "+00:00")) >= now]
        events.sort(key=lambda event: event["date"])
        return [{"title": "ESPN Arsenal next fixtures", "href": url, "body": json.dumps([{"date": event["date"], "match": event["name"], "venue": event.get("competitions", [{}])[0].get("venue", {}).get("fullName")} for event in events[:3]]), "date": datetime.now(timezone.utc).isoformat()}] if events else []
    if any(marker in lowered for marker in ("伤", "injury", "injuries", "复出", "缺席", "transfer", "转会", "续约", "新闻", "news")):
        canonical = next((canonical for alias, canonical in PLAYER_ALIASES.items() if alias.lower() in lowered or canonical.lower() in lowered), "")
        if canonical:
            athlete = await _resolve_player(canonical)
            if athlete:
                overview = await _get_json(WEB_API + "/sports/soccer/all/athletes/{0}/overview".format(athlete["id"]))
                return [{"title": item.get("headline"), "href": item.get("links", {}).get("web", {}).get("href"), "body": item.get("description", ""), "date": item.get("lastModified", "")} for item in overview.get("news", [])[:5] if item.get("links", {}).get("web", {}).get("href")]
    return []
