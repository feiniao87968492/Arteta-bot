import asyncio
import socket
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import pytest

from plugins.arteta_agent.tools import document


@pytest.mark.parametrize("locations,expected,error", [
    (["/second.pdf", "https://cdn.example/final.pdf"], ["files.example", "files.example", "cdn.example"], False),
    (["http://127.0.0.1/private.pdf"], ["files.example"], True),
    (["https://private.example/private.pdf"], ["files.example"], True),
    (["/loop.pdf"] * 12, ["files.example"] * (document.web_access.MAX_FETCH_REDIRECTS + 1), True),
])
def test_document_validates_each_redirect_before_request(monkeypatch, locations, expected, error):
    requested = []
    resolved = []

    def dns(host, *args, **kwargs):
        resolved.append(host)
        address = "10.1.2.3" if host == "private.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

    class Response:
        def __init__(self, location=None):
            self.status_code = 302 if location else 200
            self.headers = {"location": location} if location else {"content-type": "application/pdf"}

        def raise_for_status(self):
            pass

        async def aiter_bytes(self):
            yield b"%PDF-safe"

    class Client:
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            host = kwargs["headers"]["Host"]
            assert host in resolved
            assert host != "private.example"
            assert urlparse(url).hostname == "93.184.216.34"
            assert kwargs["extensions"]["sni_hostname"] == host
            assert kwargs["follow_redirects"] is False
            index = len(requested)
            requested.append(host)
            yield Response(locations[index] if index < len(locations) else None)

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(document, "_http_client", Client)
    if error:
        with pytest.raises(ValueError):
            asyncio.run(document._fetch_binary("https://files.example/start.pdf"))
    else:
        result = asyncio.run(document._fetch_binary("https://files.example/start.pdf"))
        assert result["content"] == b"%PDF-safe"
        assert result["final_url"] == "https://cdn.example/final.pdf"
    assert requested == expected
