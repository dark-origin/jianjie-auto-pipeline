"""FastAPI 路由入口。

只暴露三个接口：

* ``POST /hook?token=``：唯一 webhook 入口，校验通过立即返回 202。
* ``GET /health``：健康检查。
* ``GET /status``：任务状态查询（需 ``X-Status-Token`` 头）。

所有校验失败统一返回 404，不暴露内部细节；仅在项目配置
``debug = true`` 时附带原因。
"""

from __future__ import annotations

import asyncio
import logging
import hmac
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse

from .config import ConfigError, ProjectConfig, Settings, load_settings
from .models import Job
from .notify import FeishuNotifier
from .pipeline import Pipeline
from .verify import DuplicateError, PingEvent, VerifyError, client_ip, verify_hook

logger = logging.getLogger("main")

#: 配置文件路径，可用环境变量覆盖。
CONFIG_PATH = __import__("os").environ.get("HOOK_CONFIG", "config.toml")

_settings: Settings | None = None
_pipeline: Pipeline | None = None


def get_settings() -> Settings:
    """加载（或返回已加载的）全局配置。"""
    global _settings
    if _settings is None:
        _settings = load_settings(CONFIG_PATH)
    return _settings


def get_pipeline() -> Pipeline:
    """返回流水线实例。"""
    global _pipeline
    if _pipeline is None:
        _pipeline = Pipeline(get_settings())
    return _pipeline


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：启动时加载配置，关闭时回收资源。"""
    get_settings()
    get_pipeline()
    logger.info("webhook ci/cd started with %d project(s)", len(_settings.projects))
    yield
    if _pipeline is not None:
        await _pipeline.shutdown()


app = FastAPI(title="webhook-cicd", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    """健康检查。"""
    return {"status": "ok"}


def _reject(reason: str, *, status: int, kind: str, project: ProjectConfig | None) -> JSONResponse:
    """构造校验失败响应。

    生产环境（``debug=false``）一律返回 404 与固定文案，不暴露原因。

    Args:
        reason: 内部原因，仅日志与 debug 响应使用。
        status: 期望状态码（duplicate 为 202）。
        kind: 失败分类。
        project: 命中的项目配置，可为 None。

    Returns:
        JSONResponse。
    """
    logger.warning("hook rejected kind=%s reason=%s", kind, reason)
    debug = bool(project and project.debug)
    if debug and status == 404:
        return JSONResponse({"error": "rejected", "kind": kind, "reason": reason}, status_code=404)
    if status == 202:
        return JSONResponse({"status": "duplicate"}, status_code=202)
    return JSONResponse({"error": "not found"}, status_code=404)


@app.post("/hook")
async def hook(
    request: Request,
    token: str = Query("", description="URL token，定位唯一项目"),
    x_hook_token: str = Header("", alias="X-Hook-Token"),
) -> JSONResponse:
    """Webhook 唯一入口。

    步骤 2（token 定位项目）在此完成；随后交给 :func:`app.verify.verify_hook`
    执行剩余校验链。校验通过立即返回 202 与 job_id，后台执行。
    """
    body = await request.body()
    headers = dict(request.headers)
    peer = request.client.host if request.client else ""

    settings = get_settings()
    project = settings.by_token(token)
    if project is None:
        return _reject(f"unknown token (ip={client_ip(headers, peer=peer)})", status=404, kind="token", project=None)

    try:
        ctx = verify_hook(
            settings=settings,
            project=project,
            headers=headers,
            body=body,
            peer_ip=peer,
            dedup=get_dedup(),
        )
    except PingEvent as ping:
        logger.info("ping from %s accepted", ping.platform)
        return JSONResponse({"status": "ok"}, status_code=200)
    except DuplicateError as dup:
        return _reject(dup.reason, status=202, kind="duplicate", project=project)
    except VerifyError as exc:
        return _reject(exc.reason, status=exc.status, kind=exc.kind, project=project)

    try:
        job, accepted = get_pipeline().submit(
            project=ctx.project,
            repo=ctx.repo,
            branch=ctx.branch,
            sha=ctx.sha,
            delivery_id=ctx.delivery_id,
            client_ip=ctx.client_ip,
            platform=ctx.platform,
        )
    except Exception as exc:  # noqa: BLE001 - 入口兜底，不回传堆栈
        logger.exception("submit failed: %s", exc)
        return _reject("internal error", status=404, kind="submit", project=project)

    if not accepted:
        logger.info("duplicate commit sha=%s for %s, dropped", ctx.sha[:7], ctx.project.name)
    return JSONResponse(
        {"status": "accepted" if accepted else "duplicate", "job_id": job.job_id}, status_code=202
    )


@app.get("/status")
async def status(
    project: str = Query("", description="项目名，空则返回全部项目"),
    x_status_token: str = Header("", alias="X-Status-Token"),
) -> JSONResponse:
    """任务状态查询，需 ``X-Status-Token`` 与某个项目的 ``hook_token`` 匹配。"""
    settings = get_settings()
    if not x_status_token:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    matched = None
    for cfg in settings.projects.values():
        if hmac.compare_digest(x_status_token.encode(), cfg.hook_token.encode()):
            matched = cfg
            break
    if matched is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    pipeline = get_pipeline()
    names = [matched.name] if (not project or project == matched.name) else []
    if not names:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    payload: dict = {}
    stats = pipeline.stats()
    for name in names:
        queue = pipeline.queues.get(name)
        payload[name] = {
            "queue": stats.projects.get(name, {}),
            "active": [j.to_dict(with_stages=False) for j in queue.active_jobs()],
            "history": [j.to_dict(with_stages=True) for j in queue.history(20)],
        }
    return JSONResponse(payload)


def get_dedup():
    """返回全局去重表（惰性创建）。"""
    global _dedup
    if _dedup is None:
        from .verify import DedupStore

        settings = get_settings()
        _dedup = DedupStore(window_secs=settings.dedup_window_secs)
    return _dedup


_dedup = None


def reset_state() -> None:
    """重置模块级单例，仅测试使用。"""
    global _settings, _pipeline, _dedup
    _settings = None
    _pipeline = None
    _dedup = None
