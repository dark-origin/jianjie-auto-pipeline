"""任务与阶段结果的数据模型。

本模块只描述状态，不做 IO，便于 verify/pipeline/notify 三方共享。
"""

from __future__ import annotations

import enum
import secrets
import time
from dataclasses import dataclass, field
from typing import Any


class JobStatus(str, enum.Enum):
    """发布任务状态。

    状态流转：``queued -> running -> success|failed|timeout|cancelled``。
    """

    QUEUED = "queued"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """是否为终态。终态任务不再变更。"""
        return self in (
            JobStatus.SUCCESS,
            JobStatus.FAILED,
            JobStatus.TIMEOUT,
            JobStatus.CANCELLED,
        )


class StageOutcome(str, enum.Enum):
    """单个阶段的执行结论。"""

    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"
    TIMEOUT = "timeout"
    PENDING = "pending"


def new_job_id() -> str:
    """生成可按时间排序的短任务 ID。

    Returns:
        形如 ``20240101-120001-a1b2c3`` 的字符串，仅含 ``[0-9a-z-]``。
    """
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    return f"{stamp}-{secrets.token_hex(3)}"


@dataclass
class StageResult:
    """一个阶段的执行结果。

    Attributes:
        name: 阶段名，取值来自 ``checkout|build|test|deploy`` 或项目自定义顺序。
        outcome: 阶段结论。
        exit_code: ``bash -e`` 进程退出码；跳过时为 ``None``。
        started_at: 阶段开始的 POSIX 秒。
        finished_at: 阶段结束的 POSIX 秒。
        log_path: 该阶段日志文件的绝对路径字符串。
        tail: 日志末尾若干行，用于飞书卡片展示。
        error: 失败原因摘要，成功时为 ``""``。
    """

    name: str
    outcome: StageOutcome = StageOutcome.PENDING
    exit_code: int | None = None
    started_at: float = 0.0
    finished_at: float = 0.0
    log_path: str = ""
    tail: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def duration(self) -> float:
        """阶段耗时（秒），未开始时为 0。"""
        if not self.started_at:
            return 0.0
        end = self.finished_at or time.time()
        return round(end - self.started_at, 2)

    @property
    def ok(self) -> bool:
        """阶段是否可继续（成功或跳过）。"""
        return self.outcome in (StageOutcome.SUCCESS, StageOutcome.SKIPPED)

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典。"""
        return {
            "name": self.name,
            "outcome": self.outcome.value,
            "exit_code": self.exit_code,
            "duration": self.duration,
            "log_path": self.log_path,
            "error": self.error,
        }


@dataclass
class Job:
    """一次发布任务。

    Attributes:
        job_id: 任务 ID。
        project: 项目名。
        repo: 仓库标识（``owner/name``），来自 payload 与配置比对后的值。
        branch: 分支名，已去掉 ``refs/heads/`` 前缀。
        sha: 完整或短 commit sha，仅十六进制；用作 ``RELEASE_ID``。
        status: 任务状态。
        created_at: 入队时间（POSIX 秒）。
        started_at: 开始执行时间。
        finished_at: 结束时间。
        stages: 阶段结果列表，按实际执行顺序追加。
        error: 失败原因摘要。
        delivery_id: 平台事件 ID，用于去重与排查。
        client_ip: 触发来源 IP。
        platform: 触发平台。
    """

    job_id: str
    project: str
    repo: str
    branch: str
    sha: str
    status: JobStatus = JobStatus.QUEUED
    created_at: float = field(default_factory=time.time)
    started_at: float = 0.0
    finished_at: float = 0.0
    stages: list[StageResult] = field(default_factory=list)
    error: str = ""
    delivery_id: str = ""
    client_ip: str = ""
    platform: str = ""

    @property
    def short_sha(self) -> str:
        """commit 短哈希（7 位以上原样返回）。"""
        return self.sha[:7] if len(self.sha) > 7 else self.sha

    @property
    def release_id(self) -> str:
        """发布版本号，取 commit sha。"""
        return self.short_sha

    @property
    def duration(self) -> float:
        """整体耗时（秒）。运行中的任务返回已用时间。"""
        if not self.started_at:
            return 0.0
        end = self.finished_at or time.time()
        return round(end - self.started_at, 2)

    @property
    def failed_stage(self) -> str:
        """首个失败阶段名，无失败时为 ``""``。"""
        for stage in self.stages:
            if stage.outcome in (StageOutcome.FAILED, StageOutcome.TIMEOUT):
                return stage.name
        return ""

    def to_dict(self, *, with_stages: bool = True) -> dict[str, Any]:
        """转为 ``/status`` 使用的字典。

        Args:
            with_stages: 是否包含阶段明细。

        Returns:
            不含任何密钥的公开状态视图。
        """
        data: dict[str, Any] = {
            "job_id": self.job_id,
            "project": self.project,
            "repo": self.repo,
            "branch": self.branch,
            "sha": self.sha,
            "release_id": self.release_id,
            "status": self.status.value,
            "platform": self.platform,
            "delivery_id": self.delivery_id,
            "error": self.error,
            "created_at": _iso(self.created_at),
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "duration": self.duration,
        }
        if with_stages:
            data["stages"] = [s.to_dict() for s in self.stages]
        return data


def _iso(ts: float) -> str:
    """POSIX 秒转本地时区可读字符串，0 返回空串。"""
    if not ts:
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
