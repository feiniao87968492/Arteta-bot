import json
import re
from datetime import datetime


async def generate_profile(snapshot, prompt_reader, default_prompt, identity, now, client_factory, url, key, model):
    rows = list(reversed(snapshot["rows"]))
    nickname, level, favorability = identity
    prompt = prompt_reader(
        "profile.analysis", default_prompt,
        variables={
            "current_profile": snapshot["prompt_profile"], "count": len(rows),
            "recent_messages": "\n".join(
                "[%s] %s" % (datetime.fromtimestamp(row[1]).strftime("%m-%d %H:%M"), row[0]) for row in rows
            ),
            "nickname": nickname, "level": level, "favorability": favorability,
            "now": now, "total_count": snapshot["message_count"],
        },
    )
    async with client_factory(timeout=30.0) as client:
        response = await client.post(
            url, headers={"Authorization": "Bearer %s" % key},
            json={"model": model, "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0.3, "max_tokens": 600, "response_format": {"type": "json_object"}},
        )
    if response.status_code != 200:
        raise RuntimeError("profile provider returned HTTP %s" % response.status_code)
    raw = response.json()["choices"][0]["message"]["content"].strip()
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        raise ValueError("profile provider returned no JSON object")
    value = json.loads(match.group(0))
    if not isinstance(value, dict):
        raise ValueError("profile provider returned invalid JSON object")
    return value
