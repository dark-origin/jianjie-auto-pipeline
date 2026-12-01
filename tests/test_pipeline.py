"""pipeline.py 阶段执行、队列、版本清理与回滚测试（真实 bash 进程）。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from app.models import Job, JobStatus, StageOutcome
from app.notify import FeishuNotifier
from app.pipeline import Pipeline, PipelineError, ProjectQueue


def write_stage(project_dir: Path, stage: str, content: str) -> None:
    """写入阶段清单。"""
    commands = project_dir / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    (commands / f"{stage}.txt").write_text(content, encoding="utf-8")


def make_pipeline(tmp_path: Path, *, stages=None, keep=2, notify_enabled=False) -> tuple[Pipeline, object]:
    """构造带两个项目的流水线，项目配置直接复用 app.config。"""
    from app.config import ProjectConfig, Settings

    projects = {}
    for name in ("demo", "other"):
        plan = tmp_path / "plans" / name
        plan.mkdir(parents=True, exist_ok=True)
        cfg = ProjectConfig(
            name=name,
            platform="github",
            repo=f"org/{name}",
            branch="main",
            token=f"tok-{name}",
            hook_token=f"hook-{name}",
            secret="s",
            plan_dir=plan,
            keep_releases=keep,
        )
        if stages:
            cfg.stages = list(stages)
        projects[name] = cfg
    settings = Settings(projects=projects, notify_enabled=notify_enabled)
    return Pipeline(settings), projects["demo"]


def submit_simple(pipeline: Pipeline, project, sha: str = "ab" * 20) -> tuple[Job, bool]:
    """提交一个最小任务。"""
    return pipeline.submit(project=project, repo="org/demo", branch="main", sha=sha)


async def wait_terminal(job: Job, timeout: float = 30.0) -> Job:
    """轮询任务到终态。"""
    deadline = asyncio.get_event_loop().time() + timeout
    while not job.status.is_terminal:
        assert asyncio.get_event_loop().time() < deadline, f"job stuck in {job.status}"
        await asyncio.sleep(0.05)
    return job


# ---- 基本流程 ----


async def test_full_pipeline_success(tmp_path):
    """checkout → build → deploy 三阶段成功，软链指向新版本。"""
    pipeline, project = make_pipeline(tmp_path, stages=["checkout", "build", "deploy"])
    write_stage(project.plan_dir, "checkout", 'echo "co $SRC_DIR"\n')
    write_stage(project.plan_dir, "build", 'mkdir -p "$RELEASE_DIR" && echo hi > "$RELEASE_DIR/index.html"\n')
    write_stage(project.plan_dir, "deploy", 'ln -sfn "$RELEASE_DIR" "$CURRENT_LINK"\n')

    job, accepted = submit_simple(pipeline, project)
    assert accepted
    await wait_terminal(job)
    assert job.status == JobStatus.SUCCESS, job.error
    assert [s.outcome for s in job.stages] == [StageOutcome.SUCCESS] * 3
    link = project.current_link
    assert link.is_symlink() or link.exists()
    assert (Path(os.path.realpath(link)) / "index.html").is_file()
    assert (project.logs_dir / job.job_id / "build.log").is_file()
    await pipeline.shutdown()


async def test_missing_stage_file_is_skipped(tmp_path):
    """清单文件缺失的阶段跳过，不影响后续。"""
    pipeline, project = make_pipeline(tmp_path, stages=["build", "deploy"])
    write_stage(project.plan_dir, "build", 'mkdir -p "$RELEASE_DIR" && touch "$RELEASE_DIR/x"\n')
    # 故意不写 deploy.txt

    job, _ = submit_simple(pipeline, project)
    await wait_terminal(job)
    assert job.status == JobStatus.SUCCESS
    assert [s.outcome for s in job.stages] == [StageOutcome.SUCCESS, StageOutcome.SKIPPED]
    await pipeline.shutdown()


async def test_failure_stops_pipeline(tmp_path):
    """build 失败后 deploy 不执行，current_link 不动。"""
    pipeline, project = make_pipeline(tmp_path, stages=["build", "deploy"])
    write_stage(project.plan_dir, "build", 'echo "boom" >&2\nexit 3\n')
    write_stage(project.plan_dir, "deploy", 'ln -sfn "$RELEASE_DIR" "$CURRENT_LINK"\n')

    job, _ = submit_simple(pipeline, project)
    await wait_terminal(job)
    assert job.status == JobStatus.FAILED
    assert job.failed_stage == "build"
    assert len(job.stages) == 1  # deploy 未执行
    assert not (project.current_link.exists() or project.current_link.is_symlink())
    log_text = (project.logs_dir / job.job_id / "build.log").read_text(encoding="utf-8")
    assert "boom" in log_text
    await pipeline.shutdown()


async def test_stage_timeout(tmp_path):
    """阶段超时被终止并标记 TIMEOUT。"""
    from app.config import ProjectConfig, Settings

    plan = tmp_path / "plans" / "slow"
    plan.mkdir(parents=True)
    cfg = ProjectConfig(
        name="slow", platform="github", repo="org/slow", branch="main",
        token="t", hook_token="h", secret="s", plan_dir=plan,
        stages=["build"], timeout_secs=3,
    )
    settings = Settings(projects={"slow": cfg}, notify_enabled=False)
    pipeline = Pipeline(settings)
    write_stage(plan, "build", "sleep 120\n")

    job, _ = submit_simple(pipeline, cfg)
    await wait_terminal(job, timeout=30)
    assert job.status == JobStatus.FAILED
    assert job.stages[0].outcome == StageOutcome.TIMEOUT
    await pipeline.shutdown()


async def test_same_sha_dedup_inflight(tmp_path):
    """同 commit 排队/运行中时重复提交被丢弃。"""
    pipeline, project = make_pipeline(tmp_path, stages=["build"])
    write_stage(project.plan_dir, "build", "sleep 1\n")
    job1, ok1 = submit_simple(pipeline, project, sha="cd" * 20)
    job2, ok2 = submit_simple(pipeline, project, sha="cd" * 20)
    assert ok1 and not ok2
    assert job2 is job1
    await wait_terminal(job1)
    await pipeline.shutdown()


async def test_unsafe_sha_rejected(tmp_path):
    """非法 sha 在 submit 即被拒绝。"""
    pipeline, project = make_pipeline(tmp_path)
    with pytest.raises(PipelineError):
        submit_simple(pipeline, project, sha="rm -rf /")
    with pytest.raises(PipelineError):
        submit_simple(pipeline, project, sha="z" * 40)  # 非十六进制
    await pipeline.shutdown()


async def test_release_cleanup_keeps_current(tmp_path):
    """保留最近 N 个版本且不删 current 指向目录。"""
    pipeline, project = make_pipeline(tmp_path, stages=["build", "deploy"], keep=2)
    write_stage(project.plan_dir, "build", 'mkdir -p "$RELEASE_DIR" && touch "$RELEASE_DIR/f"\n')
    write_stage(project.plan_dir, "deploy", 'ln -sfn "$RELEASE_DIR" "$CURRENT_LINK"\n')
    for i in range(4):
        job, _ = submit_simple(pipeline, project, sha=f"{i:02d}" * 20)
        await wait_terminal(job)
        assert job.status == JobStatus.SUCCESS
    releases = sorted(d.name for d in project.releases_dir.iterdir() if d.is_dir())
    assert len(releases) == 2  # keep_releases=2
    current_target = Path(os.path.realpath(project.current_link))
    assert current_target.is_dir()  # current 指向的目录未被清理
    await pipeline.shutdown()


async def test_env_injection(tmp_path):
    """阶段进程能读到全部注入变量，含 PLAN_DIR/FILES_DIR。"""
    pipeline, project = make_pipeline(tmp_path, stages=["build"])
    write_stage(
        project.plan_dir,
        "build",
        'for v in REPO BRANCH RELEASE_ID SHA STAGE JOB_ID SRC_DIR RELEASES_DIR '
        'CURRENT_LINK PLAN_DIR FILES_DIR LOGS_DIR; do [ -n "${!v}" ] || exit 9; done\n'
        '[ "$SHA" = "abababababababababababababababababababab" ] || exit 8\n',
    )
    job, _ = submit_simple(pipeline, project)
    await wait_terminal(job)
    assert job.status == JobStatus.SUCCESS, (
        job.error,
        (project.logs_dir / job.job_id / "build.log").read_text(encoding="utf-8"),
    )
    await pipeline.shutdown()


async def test_parallel_projects(tmp_path):
    """两个项目任务并行执行。"""
    pipeline, demo = make_pipeline(tmp_path, stages=["build"])
    write_stage(demo.plan_dir, "build", "sleep 0.5\n")
    other = pipeline.queues["other"].project
    write_stage(other.plan_dir, "build", "sleep 0.5\n")

    loop = asyncio.get_event_loop()
    start = loop.time()
    jobs = []
    for cfg in (demo, other):
        job, ok = pipeline.submit(project=cfg, repo=f"org/{cfg.name}", branch="main", sha="ab" * 20)
        assert ok
        jobs.append(job)
    for j in jobs:
        await wait_terminal(j)
    elapsed = loop.time() - start
    assert elapsed < 0.9, f"expected parallel, took {elapsed:.2f}s"
    await pipeline.shutdown()


async def test_status_views(tmp_path):
    """active/history/stats 视图不泄露密钥内容。"""
    pipeline, project = make_pipeline(tmp_path, stages=["build"])
    write_stage(project.plan_dir, "build", "true\n")
    job, _ = submit_simple(pipeline, project)
    await wait_terminal(job)
    stats = pipeline.stats()
    assert stats.projects["demo"]["running"] == ""
    hist = pipeline.history("demo")
    assert len(hist) == 1
    view = hist[0].to_dict()
    assert view["status"] == "success"
    assert "hook_token" not in str(view) and "secret" not in str(view)
    await pipeline.shutdown()
