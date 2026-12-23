import base64
import time
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

import httpx

from dashboard.api.services.env_service import EnvService
from plugins.arteta_model_gateway import MAGPIE_MODEL, get_model_gateway, gateway_setting
from plugins.arteta_vision import _build_vision_api_request, _extract_vision_api_response


PROBES = (
    ("magpie", "Magpie · ArtetaBot", "对话、Agent、算法解题、日报、周报、搜索摘要"),
    ("vision", "图片识别", "使用同一 artetabot 路由组测试图片输入能力"),
    ("image_generation", "图片生成", "保留独立生图服务；仅查询模型，不生成图片"),
    ("football_data", "足球数据", "football-data.org 数据接口"),
    ("grok_search", "搜索桥接", "搜索服务接口"),
    ("x_fetch", "X 抓取", "X 内容抓取接口"),
)
_ONE_PIXEL_PNG = "data:image/png;base64," + base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDAT\x08\xd7c\xf8\xcf\xc0\xf0\x1f\x00\x05"
    b"\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")
_ENV_READ_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="arteta-env-read")
_ENV_READ_SLOTS = threading.BoundedSemaphore(2)


class ConnectivityError(Exception):
    pass


def _join(base: str, path: str) -> str:
    base = base.rstrip("/")
    if base.endswith("/v1") and path.startswith("/v1/"):
        path = path[3:]
    return base + path


class ConnectivityService:
    def __init__(self, env_service: EnvService):
        self.env_service = env_service

    def list_providers(self) -> List[Dict[str, str]]:
        return [
            {"id": identifier, "label": label, "description": description,
             "model": MAGPIE_MODEL if identifier in ("magpie", "vision") else ""}
            for identifier, label, description in PROBES
        ]

    async def test(self, provider_id: str) -> Dict[str, object]:
        if provider_id not in {item[0] for item in PROBES}:
            raise ConnectivityError("未知连通性测试")
        started = time.monotonic()
        try:
            loop = asyncio.get_running_loop()
            if not _ENV_READ_SLOTS.acquire(blocking=False):
                raise ConnectivityError("配置读取繁忙，请稍后重试")

            reservation = {"started": False, "released": False}
            reservation_lock = threading.Lock()

            def release_slot():
                if not reservation["released"]:
                    reservation["released"] = True
                    _ENV_READ_SLOTS.release()

            def parse_environment():
                with reservation_lock:
                    reservation["started"] = True
                try:
                    return self.env_service._parse()
                finally:
                    with reservation_lock:
                        release_slot()

            submitted = False
            try:
                worker_future = _ENV_READ_EXECUTOR.submit(parse_environment)
                submitted = True
                def release_if_cancelled_before_start(completed):
                    if completed.cancelled():
                        with reservation_lock:
                            if not reservation["started"]:
                                release_slot()

                worker_future.add_done_callback(release_if_cancelled_before_start)
                future = asyncio.wrap_future(worker_future, loop=loop)
                values = await future
            except BaseException:
                if not submitted:
                    with reservation_lock:
                        release_slot()
                raise
            await self._probe(provider_id, values)
        except ConnectivityError:
            raise
        except httpx.TimeoutException:
            raise ConnectivityError("请求超时，请检查网关、路由组及上游服务")
        except httpx.HTTPStatusError as exc:
            raise ConnectivityError("服务返回 HTTP {0}".format(exc.response.status_code))
        except (httpx.HTTPError, OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise ConnectivityError("连接失败或响应格式无效，请检查服务后台配置")
        return {
            "provider": provider_id, "ok": True,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    async def _probe(self, provider_id: str, values: Dict[str, str]) -> None:
        def setting(name, default=""):
            return gateway_setting(name, values, default)

        async with httpx.AsyncClient(timeout=60.0) as client:
            if provider_id in ("magpie", "vision"):
                gateway = get_model_gateway(values)
                headers = {"Authorization": "Bearer " + gateway.api_key}
                catalog = await client.get(gateway.base_url + "/models", headers=headers)
                catalog.raise_for_status()
                if not any(item.get("id") == gateway.model for item in catalog.json()["data"]):
                    raise ConnectivityError("Magpie 未提供 group/artetabot 路由组，或当前网关凭据无权访问")
                if provider_id == "vision":
                    url, headers, payload = _build_vision_api_request(
                        gateway.base_url, gateway.api_key, gateway.model, _ONE_PIXEL_PNG,
                    )
                else:
                    url = gateway.chat_url
                    payload = {
                        "model": gateway.model,
                        "messages": [{"role": "user", "content": "Reply OK."}],
                        "max_tokens": 64,
                    }
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                if not _extract_vision_api_response(gateway.base_url, response.json()):
                    raise ConnectivityError("路由组返回空内容；请检查所选模型的文字或图片输入能力")
                return
            if provider_id == "image_generation":
                url = setting("IMAGE_API_URL", "https://www.boxying.com")
                key = setting("IMAGE_API_KEY")
                if not key:
                    raise ConnectivityError("生图服务未配置")
                response = await client.get(
                    _join(url, "/v1/models"), headers={"Authorization": "Bearer " + key},
                )
                response.raise_for_status()
                models = response.json()["data"]
                if not isinstance(models, list) or not any(
                    item.get("id") == setting("IMAGE_MODEL", "gpt-image-2") for item in models
                ):
                    raise ConnectivityError("生图服务未列出当前配置的模型")
                return
            if provider_id == "football_data":
                key = setting("FOOTBALL_API_TOKEN")
                if not key:
                    raise ConnectivityError("足球数据服务未配置")
                response = await client.get(
                    "https://api.football-data.org/v4/competitions/PL/standings",
                    headers={"X-Auth-Token": key},
                )
                response.raise_for_status()
                if not isinstance(response.json().get("standings"), list):
                    raise ConnectivityError("足球数据服务响应格式无效")
                return
            prefix = "ARTETA_GROKSEARCH" if provider_id == "grok_search" else "ARTETA_X_FETCH"
            url, key = setting(prefix + "_API_URL"), setting(prefix + "_API_KEY")
            if not url or not key:
                raise ConnectivityError("桥接服务未配置")
            if provider_id == "x_fetch":
                response = await client.get(
                    _join(url, "/probe"), headers={"Authorization": "Bearer " + key},
                )
                response.raise_for_status()
                if response.json().get("status") != "healthy":
                    raise ConnectivityError("X bridge 响应格式无效")
                return
            response = await client.post(
                _join(url, "/web_search"),
                headers={"Authorization": "Bearer " + key},
                json={"query": "Arsenal", "max_results": 1, "freshness": "recent"},
            )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or body.get("error") or not (
                body.get("results") or body.get("content") or body.get("sources_count")
            ):
                raise ConnectivityError("桥接服务返回失败或无效结果")
