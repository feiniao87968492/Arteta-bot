import asyncio
import time

import httpx
import pytest

from dashboard.api.services.connectivity_service import ConnectivityService, ConnectivityError
from dashboard.api.services.env_service import EnvService


def test_oversized_configuration_returns_sanitized_connectivity_failure(tmp_path, monkeypatch):
    from dashboard.api.services import env_service

    env_file = tmp_path / ".env"
    env_file.write_text("PRIVATE=value", encoding="utf-8")
    monkeypatch.setattr(env_service, "MAX_ENV_FILE_BYTES", 4)
    with pytest.raises(ConnectivityError, match="连接失败") as error:
        asyncio.run(ConnectivityService(EnvService(str(env_file), [])).test("magpie"))
    assert "PRIVATE" not in str(error.value)


def test_configuration_io_failure_is_sanitized_connectivity_error(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    service = EnvService(str(env_file), [])

    def unavailable():
        raise PermissionError("private-config-path")

    monkeypatch.setattr(service, "_parse", unavailable)
    with pytest.raises(ConnectivityError, match="连接失败") as error:
        asyncio.run(ConnectivityService(service).test("magpie"))
    assert "private-config-path" not in str(error.value)


def test_configuration_parse_runs_off_event_loop(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    service = EnvService(str(env_file), [])
    ticks = []

    def slow_parse():
        time.sleep(0.08)
        return {}

    async def probe(_provider_id, _values):
        return None

    monkeypatch.setattr(service, "_parse", slow_parse)
    connectivity = ConnectivityService(service)
    monkeypatch.setattr(connectivity, "_probe", probe)

    async def exercise():
        task = asyncio.create_task(connectivity.test("magpie"))
        while not task.done():
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)
        await task

    asyncio.run(exercise())
    assert len(ticks) >= 3


def test_environment_reads_reject_submissions_when_bounded_workers_are_busy(tmp_path, monkeypatch):
    import threading
    from dashboard.api.services import connectivity_service

    entered = threading.Barrier(2)
    release = threading.Event()
    monkeypatch.setattr(connectivity_service, "_ENV_READ_SLOTS", threading.BoundedSemaphore(2))
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    service = EnvService(str(env_file), [])

    def blocked_parse():
        entered.wait(timeout=3)
        assert release.wait(timeout=3)
        return {}

    monkeypatch.setattr(service, "_parse", blocked_parse)
    connectivity = ConnectivityService(service)
    monkeypatch.setattr(connectivity, "_probe", lambda *_args: asyncio.sleep(0))

    async def exercise():
        first = asyncio.create_task(connectivity.test("magpie"))
        second = asyncio.create_task(connectivity.test("magpie"))
        await asyncio.sleep(0.05)
        with pytest.raises(ConnectivityError, match="繁忙"):
            await connectivity.test("magpie")
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(exercise())


def test_cancelled_configuration_waiter_keeps_slot_until_blocking_read_finishes(tmp_path, monkeypatch):
    import threading
    from dashboard.api.services import connectivity_service

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    monkeypatch.setattr(connectivity_service, "_ENV_READ_SLOTS", threading.BoundedSemaphore(1))
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    service = EnvService(str(env_file), [])
    calls = []

    def blocked_parse():
        calls.append(True)
        if len(calls) == 1:
            entered.set()
            assert release.wait(timeout=3)
        finished.set()
        return {}

    monkeypatch.setattr(service, "_parse", blocked_parse)
    connectivity = ConnectivityService(service)
    monkeypatch.setattr(connectivity, "_probe", lambda *_args: asyncio.sleep(0))

    async def exercise():
        first = asyncio.create_task(connectivity.test("magpie"))
        assert await asyncio.get_running_loop().run_in_executor(None, entered.wait, 3)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(ConnectivityError, match="繁忙"):
            await connectivity.test("magpie")
        release.set()
        for _ in range(100):
            if finished.is_set():
                break
            await asyncio.sleep(0.01)
        assert finished.is_set()
        await connectivity.test("magpie")

    asyncio.run(exercise())
    assert len(calls) == 2


def test_cancelled_queued_configuration_read_releases_its_slot(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from dashboard.api.services import connectivity_service

    entered = threading.Event()
    release = threading.Event()
    worker = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(connectivity_service, "_ENV_READ_EXECUTOR", worker)
    monkeypatch.setattr(connectivity_service, "_ENV_READ_SLOTS", threading.BoundedSemaphore(1))
    blocker = worker.submit(lambda: (entered.set(), release.wait(timeout=3)))
    assert entered.wait(timeout=3)
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    service = EnvService(str(env_file), [])
    calls = []

    def parse():
        calls.append(True)
        return {}

    monkeypatch.setattr(service, "_parse", parse)
    connectivity = ConnectivityService(service)
    monkeypatch.setattr(connectivity, "_probe", lambda *_args: asyncio.sleep(0))

    async def exercise():
        pending = asyncio.create_task(connectivity.test("magpie"))
        await asyncio.sleep(0.02)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        release.set()
        blocker.result(timeout=3)
        await connectivity.test("magpie")

    asyncio.run(exercise())
    worker.shutdown(wait=True)


@pytest.mark.parametrize("provider", [
    "magpie", "vision", "image_generation", "football_data", "grok_search", "x_fetch",
])
@pytest.mark.parametrize("linked", [False, True])
def test_probes_use_saved_service_settings_without_mutation(monkeypatch, tmp_path, provider, linked):
    env_file = tmp_path / ".env"
    original = (
        "ARTETA_MAGPIE_URL=https://magpie.example/v1\n"
        "ARTETA_MAGPIE_API_KEY=magpie-secret\n"
        "IMAGE_API_URL=https://image.example/v1\nIMAGE_API_KEY=image-secret\nIMAGE_MODEL=image-only\n"
        "FOOTBALL_API_TOKEN=football-secret\n"
        "ARTETA_GROKSEARCH_API_URL=https://search.example\nARTETA_GROKSEARCH_API_KEY=search-secret\n"
        "ARTETA_X_FETCH_API_URL=https://fetch.example\nARTETA_X_FETCH_API_KEY=fetch-secret\n"
        "DEEPSEEK_API_KEY=forbidden-old-key\nVISION_API_KEY=forbidden-vision-key\n"
    )
    env_file.write_text(original, encoding="utf-8")
    configured = env_file
    if linked:
        configured = tmp_path / "linked.env"
        try:
            configured.symlink_to(env_file)
        except OSError:
            pytest.skip("host cannot create file links")
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/v1/models":
            model = "image-only" if request.url.host == "image.example" else "group/artetabot"
            return httpx.Response(200, json={"data": [{"id": model}]})
        if request.url.host == "api.football-data.org":
            return httpx.Response(200, json={"standings": []})
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
        if request.url.path == "/probe":
            return httpx.Response(200, json={"status": "healthy"})
        return httpx.Response(200, json={"results": [{"title": "result"}], "content": "content"})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        "dashboard.api.services.connectivity_service.httpx.AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs),
    )
    result = asyncio.run(ConnectivityService(EnvService(str(configured), [])).test(provider))
    assert result["ok"] and result["duration_ms"] >= 0
    assert env_file.read_text(encoding="utf-8") == original
    assert all("forbidden" not in str(request.headers) for request in requests)
    if provider in ("magpie", "vision"):
        import json
        payload = json.loads(requests[-1].content)
        assert payload["model"] == "group/artetabot"
        assert requests[-1].headers["authorization"] == "Bearer magpie-secret"
        assert isinstance(payload["messages"][0]["content"], list) == (provider == "vision")
    if provider == "image_generation":
        assert len(requests) == 1 and requests[0].method == "GET"
        assert requests[0].headers["authorization"] == "Bearer image-secret"


@pytest.mark.parametrize("failure", ["missing_route", "http401", "empty", "bad_json", "timeout"])
def test_magpie_probe_reports_failures_without_leaking_provider_response(monkeypatch, tmp_path, failure):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    def handle(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("secret-provider-key", request=request)
        if failure == "http401":
            return httpx.Response(401, text="secret-provider-key")
        if failure == "bad_json":
            return httpx.Response(200, text="secret-provider-key")
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [] if failure == "missing_route" else [{"id": "group/artetabot"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        "dashboard.api.services.connectivity_service.httpx.AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs),
    )
    with pytest.raises(ConnectivityError) as error:
        asyncio.run(ConnectivityService(EnvService(str(env_file), [])).test("magpie"))
    assert "secret-provider-key" not in str(error.value)


def test_unknown_and_unconfigured_services_fail_before_any_network(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.delenv("IMAGE_API_KEY", raising=False)
    service = ConnectivityService(EnvService(str(env_file), []))
    with pytest.raises(ConnectivityError, match="未知"):
        asyncio.run(service.test("chat"))
    with pytest.raises(ConnectivityError, match="未配置"):
        asyncio.run(service.test("image_generation"))
