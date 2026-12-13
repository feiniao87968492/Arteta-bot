import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.tools import player_match


def event(event_id, days_ago, completed=True):
    occurred = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {
        "id": event_id, "date": occurred.isoformat(), "name": "Opponent at Team",
        "competitions": [{"status": {"type": {"completed": completed}}, "competitors": []}],
    }


def install_feed(monkeypatch, club_events, national_events, roster=True, starter=True):
    requested = []

    async def fake_json(url, params=None):
        requested.append((url, params))
        if url.endswith("/search"):
            return {"items": [{"id": "10", "sport": "soccer", "displayName": "Bukayo Saka", "teamRelationships": []}]}
        if url.endswith("/overview"):
            return {"statistics": {"filters": [{"name": "team", "options": [{"value": "1"}, {"value": "2"}]}]}, "news": []}
        if "/teams/1/" in url:
            return {"events": club_events}
        if "/teams/2/" in url:
            return {"events": national_events}
        if url.endswith("/summary"):
            return {"rosters": [{"roster": [{"athlete": {"id": "10"}, "starter": starter, "stats": []}]}] if roster else []}
        raise AssertionError(url)

    monkeypatch.setattr(player_match, "_get_json", fake_json)
    return requested


@pytest.mark.parametrize("club_age,national_age,expected", [(2, 5, "club"), (5, 2, "national"), (10, 1, "national")])
def test_latest_match_compares_club_and_national(monkeypatch, club_age, national_age, expected):
    calls = install_feed(monkeypatch, [event("club", club_age)], [event("national", national_age)])
    result = asyncio.run(player_match.get_player_recent_match(ToolContext(None, None, "u", "g"), "萨卡"))
    data = json.loads(result.content)
    assert data["status"] == "fresh"
    assert data["source_url"].endswith("event=" + expected)
    assert data["appeared"] is True
    assert len(calls) == 5


def test_live_and_future_events_do_not_replace_completed_match(monkeypatch):
    install_feed(monkeypatch, [event("done", 4), event("future", -1), event("live", 0, completed=False)], [])
    result = asyncio.run(player_match.get_player_recent_match(ToolContext(None, None, "u", "g"), "Saka"))
    assert json.loads(result.content)["source_url"].endswith("event=done")


@pytest.mark.parametrize("roster,starter,expected", [(True, False, False), (False, False, None), (True, True, True)])
def test_absence_and_unknown_roster_are_distinct(monkeypatch, roster, starter, expected):
    install_feed(monkeypatch, [event("done", 1)], [], roster=roster, starter=starter)
    result = asyncio.run(player_match.get_player_recent_match(ToolContext(None, None, "u", "g"), "Saka"))
    assert json.loads(result.content)["appeared"] is expected
    assert json.loads(result.content)["status"] == ("partial" if expected is None else "fresh")


def test_story_preserves_late_match_details_without_html_token_noise():
    raw = "<p>Early match.</p>" + ("<a href='https://example.com/very-long-link'>word</a> " * 50) + "<p>73 minutes: equaliser.</p>"
    text = player_match._story_text(raw)
    assert "73 minutes: equaliser." in text
    assert "<" not in text


def test_no_match_returns_miss_not_fabricated_latest(monkeypatch):
    install_feed(monkeypatch, [], [])
    result = asyncio.run(player_match.get_player_recent_match(ToolContext(None, None, "u", "g"), "Saka"))
    assert json.loads(result.content)["status"] == "miss"


@pytest.mark.parametrize("left,right", [("Martin Ødegaard", "Martin Odegaard"), ("Vinícius Júnior", "Vinicius Junior"), ("Kylian Mbappé", "Kylian Mbappe")])
def test_accented_player_names_match(left, right):
    assert player_match.normalized_name(left) == player_match.normalized_name(right)


def test_mismatched_player_is_not_silently_selected(monkeypatch):
    install_feed(monkeypatch, [], [])
    result = asyncio.run(player_match.get_player_recent_match(ToolContext(None, None, "u", "g"), "Declan Rice"))
    assert json.loads(result.content)["status"] == "miss"
