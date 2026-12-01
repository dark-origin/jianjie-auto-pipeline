"""任务队列与阶段执行编排。

按项目分队列：项目内串行（同一仓库任务必须有序），项目间并行。
每个阶段启动一个 ``bash -e`` 进程执行清单文件，stdout/stderr 追加到
``logs/<job_id>/<stage>.log``；任一阶段失败即中止，后续阶段不执行。
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from .config import ProjectConfig, Settings
from .models import Job, JobStatus, StageOutcome, StageResult, new_job_id
from .notify import FeishuNotifier, clip_tail

logger = logging.getLogger("pipeline")

#: 注入阶段进程的环境变量白名单模式：值只来自配置或已校验字段。
_SHA_SAFE_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
#: bash 可执行文件查找顺序。
_BASH_CANDIDATES = ("bash",)


class PipelineError(RuntimeError):
    """流水线内部错误（非阶段命令失败）。"""


@dataclass
class QueueStats:
    """队列运行统计，供 ``/status`` 展示。

    Attributes:
        projects: 项目名到「排队数 + 运行中任务」的映射。
        total_queued: 全部排队任务总数。
        total_running: 运行中任务总数。
    """

    projects: dict[str, dict[str, Any]] = field(default_factory=dict)
    total_queued: int = 0
    total_running: int = 0


class ProjectQueue:
    """单个项目的串行任务队列与 worker。

    Attributes:
        project: 项目配置。
        jobs: 已入队任务（含终态），用于 ``/status``。
    """

    def __init__(
        self,
        project: ProjectConfig,
        notifier: FeishuNotifier,
        history_size: int = 100,
    ) -> None:
        """初始化。

        Args:
            project: 项目配置。
            notifier: 飞书通知客户端。
            history_size: 内存中保留的终态任务数量上限。
        """
        self.project = project
        self.jobs: dict[str, Job] = {}
        self._history_size = max(1, history_size)
        self._queue: asyncio.Queue[Job] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._notifier = notifier
        self._current: Job | None = None

    # ---- 状态查询 ----

    def get_job(self, job_id: str) -> Job | None:
        """按 ID 查任务。"""
        return self.jobs.get(job_id)

    def active_jobs(self) -> list[Job]:
        """返回排队与运行中的任务，按入队时间排序。"""
        pending = [j for j in self.jobs.values() if j.status == JobStatus.QUEUED]
        running = [j for j in self.jobs.values() if j.status == JobStatus.RUNNING]
        return sorted(pending, key=lambda j: j.created_at) + running

    def history(self, limit: int = 20) -> list[Job]:
        """返回最近的终态任务，新的在前。"""
        done = [j for j in self.jobs.values() if j.status.is_terminal]
        done.sort(key=lambda j: j.finished_at or j.created_at, reverse=True)
        return done[:limit]

    def has_inflight(self, sha: str) -> bool:
        """同 commit 是否已在排队或运行。

        Args:
            sha: commit sha。

        Returns:
            存在进行中的同 sha 任务返回 True。
        """
        return any(
            j.sha == sha and j.status in (JobStatus.QUEUED, JobStatus.RUNNING) for j in self.jobs.values()
        )

    # ---- 入队 ----

    def enqueue(self, job: Job) -> None:
        """入队并确保 worker 存活。

        Args:
            job: 已通过校验的任务。
        """
        self.jobs[job.job_id] = job
        self._trim_history()
        self._queue.put_nowait(job)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run_worker(), name=f"worker-{self.project.name}")

    def _trim_history(self) -> None:
        """终态任务超上限时淘汰最旧记录。"""
        done = [j for j in self.jobs.values() if j.status.is_terminal]
        if len(done) <= self._history_size:
            return
        done.sort(key=lambda j: j.finished_at or j.created_at)
        for job in done[: len(done) - self._history_size]:
            self.jobs.pop(job.job_id, None)

    # ---- worker 主循环 ----

    async def _run_worker(self) -> None:
        """串行消费队列，单任务异常不拖垮 worker。"""
        while True:
            job = await self._queue.get()
            self._current = job
            try:
                await self._execute(job)
            except asyncio.CancelledError:
                job.status = JobStatus.CANCELLED
                job.finished_at = time.time()
                raise
            except Exception as exc:  # noqa: BLE001 - worker 必须存活
                logger.exception("job %s crashed: %s", job.job_id, exc)
                job.status = JobStatus.FAILED
                job.error = str(exc)
                job.finished_at = time.time()
            finally:
                self._current = None
                self._queue.task_done()

    async def _execute(self, job: Job) -> None:
        """执行完整发布流程：逐阶段跑清单 + 每阶段发卡片。

        Args:
            job: 待执行任务。
        """
        project = self.project
        job.status = JobStatus.RUNNING
        job.started_at = time.time()
        release_dir = project.releases_dir / job.release_id
        logger.info("job %s start: %s@%s (%s)", job.job_id, project.name, job.branch, job.sha)

        for stage_name in project.stages:
            result = await self._run_stage(job, stage_name, release_dir)
            job.stages.append(result)
            await self._notify_stage(job, result, release_dir)
            if not result.ok:
                job.status = JobStatus.FAILED
                job.error = f"stage {stage_name} failed: {result.error}"
                job.finished_at = time.time()
                await self._notify_summary(job)
                logger.warning("job %s failed at stage %s", job.job_id, stage_name)
                return

        self._cleanup_releases(release_dir)
        job.status = JobStatus.SUCCESS
        job.finished_at = time.time()
        await self._notify_summary(job)
        logger.info("job %s success in %.1fs -> %s", job.job_id, job.duration, release_dir)

    # ---- 阶段执行 ----

    async def _run_stage(self, job: Job, stage_name: str, release_dir: Path) -> StageResult:
        """执行单个阶段清单。

        清单文件不存在视为跳过。进程以 ``bash -e`` 运行清单，工作目录为
        ``plan_dir``；阶段内共享 cd 与变量，阶段间通过新进程隔离。

        Args:
            job: 当前任务。
            stage_name: 阶段名。
            release_dir: 本版本产物目录。

        Returns:
            阶段结果，日志已落盘。
        """
        project = self.project
        stage_file = project.stage_file(stage_name)
        result = StageResult(name=stage_name, started_at=time.time())
        log_dir = project.logs_dir / job.job_id
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{stage_name}.log"
        result.log_path = str(log_path)

        if not stage_file.is_file():
            result.outcome = StageOutcome.SKIPPED
            result.finished_at = time.time()
            logger.info("job %s stage %s skipped (no %s)", job.job_id, stage_name, stage_file)
            return result

        log_path.parent.mkdir(parents=True, exist_ok=True)
        release_dir.mkdir(parents=True, exist_ok=True)
        env = self._stage_env(job, stage_name, release_dir)

        with log_path.open("a", encoding="utf-8", errors="replace") as log_fp:
            header = f"===== {stage_name} start {time.strftime('%Y-%m-%d %H:%M:%S')} job={job.job_id} =====\n"
            log_fp.write(header)
            log_fp.flush()
            try:
                proc = await asyncio.create_subprocess_exec(
                    *_bash_command(stage_file),
                    stdout=log_fp,
                    stderr=asyncio.subprocess.STDOUT,
                    cwd=str(project.plan_dir),
                    env=env,
                )
            except (OSError, ValueError) as exc:
                result.outcome = StageOutcome.FAILED
                result.error = f"cannot spawn bash: {exc}"
                result.finished_at = time.time()
                log_fp.write(f"[pipeline] spawn failed: {exc}\n")
                return result

            try:
                exit_code = await asyncio.wait_for(proc.wait(), timeout=self._stage_timeout())
            except asyncio.TimeoutError:
                _kill_tree(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=10)
                except asyncio.TimeoutError:
                    logger.error("stage %s: bash did not exit after SIGKILL", stage_name)
                result.outcome = StageOutcome.TIMEOUT
                result.exit_code = proc.returncode if proc.returncode is not None else -9
                result.error = f"stage timeout after {self._stage_timeout():.0f}s"
                result.finished_at = time.time()
                log_fp.write(f"[pipeline] TIMEOUT after {self._stage_timeout():.0f}s\n")
                return result

            result.exit_code = exit_code
            result.finished_at = time.time()
            if exit_code == 0:
                result.outcome = StageOutcome.SUCCESS
            else:
                result.outcome = StageOutcome.FAILED
                result.error = f"exit code {exit_code}"
            log_fp.write(f"===== {stage_name} {result.outcome.value} exit={exit_code} =====\n")

        result.tail = await self._read_tail(log_path)
        return result

    def _stage_timeout(self) -> float:
        """单阶段超时秒数：任务整体超时平均分给各阶段，下限 1 秒。"""
        per = self.project.timeout_secs / max(1, len(self.project.stages))
        return max(1.0, per)

    def _stage_env(self, job: Job, stage_name: str, release_dir: Path) -> dict[str, str]:
        """构造阶段进程环境变量。

        只注入配置或已格式校验的值，防止 payload 字段注入 shell。

        Args:
            job: 当前任务。
            stage_name: 阶段名。
            release_dir: 本版本产物目录。

        Returns:
            环境变量字典（继承当前进程的基础变量）。

        Raises:
            PipelineError: sha 未通过格式校验。
        """
        project = self.project
        if not _SHA_SAFE_RE.match(job.sha):
            raise PipelineError(f"unsafe sha rejected: {job.sha!r}")
        env = dict(_base_env())
        env.update(
            REPO=job.repo,
            BRANCH=job.branch,
            RELEASE_ID=job.release_id,
            SHA=job.sha,
            STAGE=stage_name,
            JOB_ID=job.job_id,
            SRC_DIR=str(project.src_dir),
            RELEASES_DIR=str(project.releases_dir),
            RELEASE_DIR=str(release_dir),
            CURRENT_LINK=str(project.current_link),
            PLAN_DIR=str(project.plan_dir),
            FILES_DIR=str(project.files_dir),
            LOGS_DIR=str(project.logs_dir),
            GIT_URL=project.git_url,
        )
        if project.deploy_key:
            env["DEPLOY_KEY"] = project.deploy_key
            env.setdefault("GIT_SSH_COMMAND", f"ssh -i {project.deploy_key} -o StrictHostKeyChecking=accept-new")
        return env

    async def _read_tail(self, log_path: Path) -> list[str]:
        """读取日志末尾若干行供卡片展示。

        Args:
            log_path: 日志文件路径。

        Returns:
            日志末尾行列表；读失败返回空列表。
        """
        try:
            def _read() -> list[str]:
                with log_path.open("r", encoding="utf-8", errors="replace") as fp:
                    lines = fp.readlines()
                return [line.rstrip("\n") for line in lines]

            lines = await asyncio.to_thread(_read)
            return clip_tail(lines, self.project.log_tail_lines)
        except OSError as exc:
            logger.warning("cannot read tail of %s: %s", log_path, exc)
            return []

    # ---- 通知 ----

    async def _notify_stage(self, job: Job, result: StageResult, release_dir: Path) -> None:
        """发送阶段卡片，失败不影响流水线。"""
        elapsed_total = time.time() - job.started_at if job.started_at else 0.0
        await self._notifier.send_stage(
            self.project,
            job,
            result.name,
            ok=result.ok,
            tail=result.tail,
            log_path=result.log_path,
            total_elapsed=elapsed_total if result.name == "deploy" else 0.0,
        )

    async def _notify_summary(self, job: Job) -> None:
        """失败或无 deploy 卡片时发送任务终态摘要。"""
        if job.failed_stage:
            return  # 失败阶段已发过红卡
        await self._notifier.send_job_summary(self.project, job)

    # ---- 版本清理 ----

    def _cleanup_releases(self, current_release: Path) -> None:
        """发布成功后清理旧版本目录。

        保留最近 ``keep_releases`` 个（按目录修改时间），并跳过
        ``current_link`` 正指向的版本与本次刚发布的版本。

        Args:
            current_release: 刚发布的版本目录。
        """
        project = self.project
        releases_root = project.releases_dir
        if not releases_root.is_dir():
            return
        current_target = _link_target(project.current_link)
        dirs = [d for d in releases_root.iterdir() if d.is_dir()]
        dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        keep = set(dirs[: project.keep_releases])
        keep.add(current_release)
        if current_target is not None:
            keep.add(current_target)
        removed: list[str] = []
        for d in dirs:
            if d in keep:
                continue
            try:
                shutil.rmtree(d)
                removed.append(d.name)
            except OSError as exc:
                logger.warning("cannot remove old release %s: %s", d, exc)
        if removed:
            logger.info("cleaned old releases: %s", ", ".join(removed))


def _bash_command(stage_file: Path) -> list[str]:
    """构造 ``bash -e <清单>`` 命令行。

    Args:
        stage_file: 阶段清单文件。

    Returns:
        exec 参数列表。
    """
    return [*_BASH_CANDIDATES[:1], "-e", str(stage_file)]


def _base_env() -> dict[str, str]:
    """当前进程环境的基础拷贝，剔除可能导致子进程行为异常的 Python 变量。"""
    import os

    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "PIP_"))}
    env.setdefault("LANG", "C.UTF-8")
    return env


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """终止阶段进程及其子进程（构建工具常驻子进程）。"""
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _link_target(link: Path) -> Path | None:
    """解析软链接指向的版本目录，失效或不存在返回 None。"""
    try:
        if not link.is_symlink() and not link.exists():
            return None
        target = Path(link.resolve())
        return target if target.is_dir() else None
    except OSError:
        return None


class Pipeline:
    """多项目流水线管理器。

    Attributes:
        settings: 全局配置。
        notifier: 飞书通知客户端。
        queues: 项目名到项目队列的映射。
    """

    def __init__(self, settings: Settings, notifier: FeishuNotifier | None = None) -> None:
        """初始化。

        Args:
            settings: 全局配置。
            notifier: 通知客户端，默认按 ``notify_enabled`` 创建。
        """
        self.settings = settings
        self.notifier = notifier or FeishuNotifier(enabled=settings.notify_enabled)
        self.queues: dict[str, ProjectQueue] = {
            name: ProjectQueue(project, self.notifier, history_size=settings.history_size)
            for name, project in settings.projects.items()
        }

    def submit(
        self,
        *,
        project: ProjectConfig,
        repo: str,
        branch: str,
        sha: str,
        delivery_id: str = "",
        client_ip: str = "",
        platform: str = "",
    ) -> tuple[Job, bool]:
        """提交发布任务。

        同项目同 commit 已在排队或运行时丢弃新任务，防止重复发布。

        Args:
            project: 项目配置。
            repo: 已比对的仓库标识。
            branch: 已去前缀的分支名。
            sha: 已格式校验的 commit sha。
            delivery_id: 平台事件 ID。
            client_ip: 来源 IP。
            platform: 识别出的平台。

        Returns:
            ``(job, accepted)``；``accepted`` 为 False 表示重复丢弃。

        Raises:
            PipelineError: sha 未通过格式校验。
        """
        if not _SHA_SAFE_RE.match(sha):
            raise PipelineError(f"unsafe sha rejected: {sha!r}")
        queue = self.queues.get(project.name)
        if queue is None:
            raise PipelineError(f"unknown project {project.name}")
        if queue.has_inflight(sha):
            existing = next(
                j for j in queue.jobs.values() if j.sha == sha and j.status in (JobStatus.QUEUED, JobStatus.RUNNING)
            )
            return existing, False
        job = Job(
            job_id=new_job_id(),
            project=project.name,
            repo=repo,
            branch=branch,
            sha=sha.lower(),
            delivery_id=delivery_id,
            client_ip=client_ip,
            platform=platform,
        )
        queue.enqueue(job)
        logger.info("job %s queued for %s (%s@%s)", job.job_id, project.name, branch, job.short_sha)
        return job, True

    def get_job(self, project_name: str, job_id: str) -> Job | None:
        """按项目名与任务 ID 查任务。"""
        queue = self.queues.get(project_name)
        return queue.get_job(job_id) if queue else None

    def stats(self) -> QueueStats:
        """汇总各项目队列状态。"""
        stats = QueueStats()
        for name, queue in self.queues.items():
            active = queue.active_jobs()
            stats.projects[name] = {
                "queued": sum(1 for j in active if j.status == JobStatus.QUEUED),
                "running": next((j.job_id for j in active if j.status == JobStatus.RUNNING), ""),
            }
            stats.total_queued += stats.projects[name]["queued"]
            stats.total_running += 1 if stats.projects[name]["running"] else 0
        return stats

    def history(self, project_name: str, limit: int = 20) -> list[Job]:
        """返回项目最近终态任务。"""
        queue = self.queues.get(project_name)
        return queue.history(limit) if queue else []

    async def shutdown(self) -> None:
        """停止全部 worker 并释放通知客户端。"""
        for queue in self.queues.values():
            if queue._worker is not None and not queue._worker.done():
                queue._worker.cancel()
        tasks = [q._worker for q in self.queues.values() if q._worker is not None and not q._worker.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.notifier.aclose()

    async def wait_idle(self) -> None:
        """等待全部队列排空，仅测试使用。"""
        for queue in self.queues.values():
            await queue._queue.join()
