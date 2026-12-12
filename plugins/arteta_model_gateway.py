import os
from dataclasses import dataclass, field
from typing import Mapping, Optional
from urllib.parse import urlsplit


MAGPIE_MODEL = "group/artetabot"
DEFAULT_MAGPIE_URL = "http://127.0.0.1:3425/v1"


@dataclass(frozen=True)
class ModelGateway:
    base_url: str
    api_key: str = field(repr=False)
    model: str = MAGPIE_MODEL

    @property
    def chat_url(self) -> str:
        return self.base_url + "/chat/completions"


def gateway_setting(name: str, values: Optional[Mapping] = None, default: str = "") -> str:
    values = values or {}
    value = values.get(name, values.get(name.lower(), os.environ.get(name, default)))
    return str(value or "").strip().strip("\"'")


def get_model_gateway(values: Optional[Mapping] = None) -> ModelGateway:
    base = gateway_setting("ARTETA_MAGPIE_URL", values, DEFAULT_MAGPIE_URL).rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[:-len("/chat/completions")]
    if not base.endswith("/v1"):
        base += "/v1"
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("ARTETA_MAGPIE_URL must be an HTTP(S) gateway address without credentials or query")
    key = gateway_setting("ARTETA_MAGPIE_API_KEY", values)
    if not key and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        key = "magpie-artetabot"
    if not key:
        raise ValueError("Remote Magpie requires ARTETA_MAGPIE_API_KEY")
    return ModelGateway(base_url=base, api_key=key)
