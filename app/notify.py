"""飞书自定义机器人通知。

签名算法：以 ``timestamp\\nsecret`` 为 key，对空串做 HMAC-SHA256，结果
base64；秒级时间戳需与服务器偏差不超过 1 小时。

限流：每分钟 100 条、每秒 5 条，本模块以令牌桶做客户端侧限速；
单条消息超 20KB 截断。发送失败只记日志，绝不阻塞流水线。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .config import ProjectConfig
from .models import Job, JobStatus

logger = logging.getLogger("notify")

#: 飞书单条消息体积上限（字节）。
MAX_MESSAGE_BYTES = 20 * 1024
#: 卡片带的日志末尾行数上限。
MAX_TAIL_LINES = 50
#: 每秒最多发送条数（飞书限制 5 条/秒）。
RATE_PER_SECOND = 5.0
#: 每分钟最多发送条数（飞书限制 100 条/分）。
RATE_PER_MINUTE = 100.0
#: HTTP 请求超时秒数。
HTTP_TIMEOUT = 5.0

#: 状态对应的卡片主题色模板名。
_TEMPLATE = {
    True: "green",
    False: "red",
}


def feishu_sign(secret: str, timestamp: int) -> str:
    """飞书自定义机器人签名。

    Args:
        secret: 机器人签名密钥。
        timestamp: 秒级时间戳，与服务器偏差需在 1 小时内。

    Returns:
        base64 编码的签名字符串。
    """
    key = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(key, b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _clip(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节截断文本，避免超出飞书 20KB 限制。

    Args:
        text: 原始文本。
        max_bytes: 允许的最大字节数。

    Returns:
        截断后的文本；发生截断时在末尾追加省略标记。
    """
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    clipped = data[: max_bytes - 3].decode("utf-8", errors="ignore")
    return clipped + "…"


def build_card(
    job: Job,
    stage_name: str,
    *,
    ok: bool,
    tail: list[str],
    log_path: str,
    total_elapsed: float = 0.0,
    owner_id: str = "",
) -> dict[str, Any]:
    """构造一张阶段结果卡片。

    Args:
        job: 当前任务。
        stage_name: 阶段名。
        ok: 阶段是否成功。
        tail: 日志末尾行（已按 ``log_tail_lines`` 截取）。
        log_path: 完整日志路径，展示在卡片里。
        total_elapsed: 整体耗时秒数，deploy 阶段填写。
        owner_id: 失败时 @ 的飞书 open_id。

    Returns:
        飞书 interactive 卡片消息体。
    """
    status_text = "✅ 成功" if ok else "❌ 失败"
    stage_line = f"{stage_name} · {status_text} · 耗时 {_fmt_secs(stage_elapsed(job, stage_name))}"
    lines = [stage_line]
    if job.release_id:
        lines.append(f"版本: {job.release_id}")
    if total_elapsed:
        lines.append(f"整体耗时: {_fmt_secs(total_elapsed)}")
    if log_path:
        lines.append(f"日志: {log_path}")

    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
    ]
    if tail:
        log_text = "\n".join(tail[-MAX_TAIL_LINES:])
        elements.append(
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": _clip(f"```\n{log_text}\n```", MAX_MESSAGE_BYTES - 4096)},
            }
        )
    if not ok and owner_id:
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": f"<at id=\"{owner_id}\"></at> 请检查失败阶段"}}
        )

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": _TEMPLATE.get(ok, "blue"),
                "title": {"tag": "plain_text", "content": f"[{job.project}] {stage_name} {status_text}"},
            },
            "elements": elements,
        },
    }


def stage_elapsed(job: Job, stage_name: str) -> float:
    """取指定阶段的耗时秒数，找不到返回 0。

    Args:
        job: 当前任务。
        stage_name: 阶段名。

    Returns:
        耗时秒数。
    """
    for stage in job.stages:
        if stage.name == stage_name:
            return stage.duration
    return 0.0


def _fmt_secs(secs: float) -> str:
    """秒数格式化为人类可读字符串。"""
    if secs < 1:
        return f"{secs * 1000:.0f}ms"
    if secs < 60:
        return f"{secs:.1f}s"
    minutes, seconds = divmod(int(secs), 60)
    return f"{minutes}m{seconds:02d}s"


class FeishuNotifier:
    """飞书通知客户端，带令牌桶限速与失败降级。

    所有公开方法都不抛异常：发送失败写日志并返回 ``False``，由调用方
    继续流水线，符合「通知不阻塞发布」的约定。
    """

    def __init__(self, *, enabled: bool = True) -> None:
        """初始化。

        Args:
            enabled: 总开关；关闭时 :meth:`send_stage` 直接跳过。
        """
        self._enabled = enabled
        self._client: httpx.AsyncClient | None = None
        self._sent_window: list[float] = []  # 最近 60 秒的发送时间戳
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        """释放底层 HTTP 连接。"""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _ensure_client(self) -> httpx.AsyncClient:
        """懒创建共享 AsyncClient。"""
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=HTTP_TIMEOUT)
        return self._client

    async def _throttle(self) -> None:
        """令牌桶限速，超出 5 条/秒 或 100 条/分 时等待。"""
        async with self._lock:
            now = time.monotonic()
            self._sent_window = [t for t in self._sent_window if now - t < 60.0]
            if len(self._sent_window) >= RATE_PER_MINUTE:
                wait = 60.0 - (now - self._sent_window[0])
                if wait > 0:
                    await asyncio.sleep(wait)
                    now = time.monotonic()
                    self._sent_window = [t for t in self._sent_window if now - t < 60.0]
            recent = [t for t in self._sent_window if now - t < 1.0]
            if len(recent) >= RATE_PER_SECOND:
                await asyncio.sleep(1.0 - (now - recent[0]))
            self._sent_window.append(time.monotonic())

    async def send_stage(
        self,
        project: ProjectConfig,
        job: Job,
        stage_name: str,
        *,
        ok: bool,
        tail: list[str],
        log_path: str,
        total_elapsed: float = 0.0,
    ) -> bool:
        """发送阶段结果卡片。

        Args:
            project: 项目配置，提供 webhook、secret、owner_id。
            job: 当前任务。
            stage_name: 阶段名。
            ok: 是否成功。
            tail: 日志末尾行。
            log_path: 完整日志路径。
            total_elapsed: 整体耗时，deploy 卡片填写。

        Returns:
            是否发送成功；未启用、无 webhook 或请求失败均返回 ``False``。
        """
        if not self._enabled or not project.feishu_webhook:
            return False
        payload = build_card(
            job,
            stage_name,
            ok=ok,
            tail=tail,
            log_path=log_path,
            total_elapsed=total_elapsed,
            owner_id=project.owner_id,
        )
        if project.feishu_secret:
            timestamp = int(time.time())
            payload["timestamp"] = str(timestamp)
            payload["sign"] = feishu_sign(project.feishu_secret, timestamp)
        return await self._post(project.feishu_webhook, payload)

    async def send_job_summary(self, project: ProjectConfig, job: Job) -> bool:
        """发送任务终态摘要（成功或失败）。

        deploy 成功卡片已含整体耗时，此方法用于非 deploy 收尾或取消/超时。

        Args:
            project: 项目配置。
            job: 已到终态的任务。

        Returns:
            是否发送成功。
        """
        if not self._enabled or not project.feishu_webhook:
            return False
        ok = job.status == JobStatus.SUCCESS
        title = f"任务 {job.status.value}" if ok else f"任务 {job.status.value}"
        tail = job.stages[-1].tail if job.stages else []
        log_path = job.stages[-1].log_path if job.stages else ""
        payload = build_card(
            job,
            title,
            ok=ok,
            tail=tail,
            log_path=log_path,
            total_elapsed=job.duration,
            owner_id=project.owner_id if not ok else "",
        )
        if project.feishu_secret:
            timestamp = int(time.time())
            payload["timestamp"] = str(timestamp)
            payload["sign"] = feishu_sign(project.feishu_secret, timestamp)
        return await self._post(project.feishu_webhook, payload)

    async def _post(self, webhook: str, payload: dict[str, Any]) -> bool:
        """发送卡片并检查业务码。

        Args:
            webhook: 机器人地址。
            payload: 消息体。

        Returns:
            飞书返回 ``code == 0`` 视为成功；其余情况记录日志并返回 ``False``。
        """
        try:
            await self._throttle()
            resp = await self._ensure_client().post(webhook, json=payload)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError, asyncio.CancelledError) as exc:
            # CancelledError 属于任务取消，不应由通知层吞掉后继续；重新抛出
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.warning("feishu send failed: %s", exc)
            return False
        if isinstance(data, dict) and data.get("code") != 0:
            logger.warning("feishu rejected: code=%s msg=%s", data.get("code"), data.get("msg"))
            return False
        return True


@dataclass
class NotifyMessage:
    """已裁剪待发送的消息，仅用于测试断言。

    Attributes:
        webhook: 目标机器人地址。
        payload: 消息体。
    """

    webhook: str
    payload: dict[str, Any]


def clip_tail(lines: list[str], limit: int) -> list[str]:
    """按配置行数截取日志末尾。

    Args:
        lines: 全部日志行。
        limit: 保留的末尾行数。

    Returns:
        截取后的列表，最多 ``min(limit, MAX_TAIL_LINES)`` 行。
    """
    keep = max(1, min(limit, MAX_TAIL_LINES))
    if len(lines) <= keep:
        return list(lines)
    return list(lines[-keep:])


def json_dumps(payload: dict[str, Any]) -> str:
    """调试辅助：把消息体序列化成紧凑 JSON。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
