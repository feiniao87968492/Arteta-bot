import re


def is_x_domain(domain: str) -> bool:
    host = str(domain or "").strip().lower().rstrip(".")
    return any(host == root or host.endswith("." + root) for root in ("x.com", "twitter.com"))


def requests_x_source(text: str, domain: str = "") -> bool:
    if is_x_domain(domain):
        return True
    return bool(re.search(
        r"(?<![\w.-])(?:[a-z0-9-]+\.)*(?:x|twitter)\.com(?![\w.-])"
        r"|\btwitter\b|推特|推文|官推|X上"
        r"|\b(?:search|searching|searched)\s+(?:on\s+)?x\b"
        r"|\bx\s+(?:search|posts?|tweets?)\b|\bon\s+x\b"
        r"|搜(?:索)?\s*X\b",
        str(text or ""), re.I,
    ))
