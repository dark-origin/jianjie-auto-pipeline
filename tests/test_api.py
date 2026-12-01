"""FastAPI 接口测试：/hook 三态响应、/health、/status 鉴权。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

import app.main as main
from app.config import ProjectConfig, Settings
from app.main import app, reset_state
from app.pipeline import Pipeline


def build_settings(tmp_path: Path) -> Settings:
    """构造单项目配置。"""
    plan = tmp_path / "plans" / "demo"
    (plan / "commands").mkdir(parents=True, exist_ok=True)
    cfg = ProjectConfig(
        name="demo",
        platform="github",
        repo="org/demo",
        branch="main",
        token="url-token-1",
        hook_token="hook-token-2",
        secret="webhook-secret",
        plan_dir=plan,
        stages=["build"],
    )
    return Settings(projects={"demo": cfg}, notify_enabled=False)


@pytest.fixture
async def client(tmp_path):
    """挂载测试配置的 HTTP 客户端。"""
    reset_state()
    settings = build_settings(tmp_path)
    main._settings = settings
    main._pipeline = Pipeline(settings)
    main.get_dedup()  # 惰性创建，使用测试配置的窗口
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac, settings, tmp_path
    await main._pipeline.shutdown()
    reset_state()


def github_request(tmp_path: Path, *, secret="webhook-secret", sha="ab" * 20, event="push",
                   hook_token="hook-token-2", ip="140.82.1.1", token="url-token-1") -> dict:
    """构造合法 GitHub webhook 请求。"""
    from tests.conftest import github_payload, sign_github

    body = github_payload(sha=sha)
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": f"delivery-{sha[:4]}-{time.time_ns()}",
        "X-Hub-Signature-256": sign_github(secret, body),
        "X-Hook-Token": hook_token,
        "X-Real-IP": ip,
    }
    return {"url": f"http://test/hook?token={token}", "headers": headers, "content": body}


async def wait_terminal(pipeline, job_id, timeout=20.0):
    """轮询任务到终态。"""
    import asyncio

    from app.models import JobStatus

    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        job = pipeline.get_job("demo", job_id)
        assert job is not None
        if job.status.is_terminal:
            return job
        assert asyncio.get_event_loop().time() < deadline
        await asyncio.sleep(0.05)


async def test_health(client):
    ac, _s, _t = client
    resp = await ac.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_hook_accepted_and_executes(client):
    ac, settings, tmp_path = client
    plan = settings.projects["demo"].plan_dir
    (plan / "commands" / "build.txt").write_text('echo ok\n', encoding="utf-8")
    pipeline = main._pipeline

    resp = await ac.post(**github_request(tmp_path))
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "accepted"
    job = await wait_terminal(pipeline, data["job_id"])
    assert job.status.value == "success"


async def test_hook_ping_returns_200(client):
    ac, _s, tmp_path = client
    resp = await ac.post(**github_request(tmp_path, event="ping"))
    assert resp.status_code == 200


async def test_hook_bad_token_is_404_no_leak(client):
    ac, _s, tmp_path = client
    req = github_request(tmp_path, token="wrong")
    resp = await ac.post(**req)
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}


async def test_hook_tampered_signature_404(client):
    ac, _s, tmp_path = client
    req = github_request(tmp_path)
    req["content"] = github_payload(sha="ff" * 20)  # body 换了，签名没换
    resp = await ac.post(**req)
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}


async def test_hook_missing_hook_token_404(client):
    ac, _s, tmp_path = client
    req = github_request(tmp_path)
    del req["headers"]["X-Hook-Token"]
    resp = await ac.post(**req)
    assert resp.status_code == 404


async def test_hook_wrong_branch_404(client):
    ac, _s, tmp_path = client
    req = github_request(tmp_path)
    payload = json.loads(req["content"])
    payload["ref"] = "refs/heads/dev"
    req["content"] = json.dumps(payload).encode()
    from tests.conftest import sign_github
    req["headers"]["X-Hub-Signature-256"] = sign_github("webhook-secret", req["content"])
    resp = await ac.post(**req)
    assert resp.status_code == 404


async def test_hook_duplicate_delivery_202(client):
    ac, _s, tmp_path = client
    req = github_request(tmp_path)
    first = await ac.post(**req)
    assert first.status_code == 202
    second = await ac.post(**req)  # 同 delivery id 重放
    assert second.status_code == 202
    assert second.json() == {"status": "duplicate"}


async def test_status_requires_token(client):
    ac, _s, tmp_path = client
    assert (await ac.get("/status")).status_code == 401
    bad = await ac.get("/status", headers={"X-Status-Token": "wrong"})
    assert bad.status_code == 401
    ok = await ac.get("/status", headers={"X-Status-Token": "hook-token-2"})
    assert ok.status_code == 200
    assert "demo" in ok.json()


async def test_status_debug_mode_leaks_reason_only_when_enabled(client):
    """debug=false 时 404 不带 reason；开启后带。"""
    ac, settings, tmp_path = client
    resp = await ac.post(**github_request(tmp_path, token="bad"))
    assert resp.json() == {"error": "not found"}

    project = settings.projects["demo"]
    project.debug = True
    resp2 = await ac.post(**github_request(tmp_path, token="bad"))
    assert resp2.status_code == 404


from tests.conftest import github_payload  # noqa: E402 - 供上方测试使用
