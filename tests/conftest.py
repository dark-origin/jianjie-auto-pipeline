"""公共测试夹具：构造临时项目配置与示例 payload。"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path

import pytest

from app.config import ProjectConfig
from app.verify import _hmac_b64_empty  # noqa: PLC2701 - 测试需要复用签名算法


def make_project(tmp_path: Path, **overrides) -> ProjectConfig:
    """构造一个可直接用于测试的项目配置。"""
    plan = tmp_path / "plans" / "demo"
    (plan / "commands").mkdir(parents=True, exist_ok=True)
    project = ProjectConfig(
        name="demo",
        platform="github",
        repo="org/demo",
        branch="main",
        token="url-token-1",
        hook_token="hook-token-2",
        secret="webhook-secret",
        plan_dir=plan,
    )
    for key, value in overrides.items():
        setattr(project, key, value)
    return project


def github_payload(repo: str = "org/demo", branch: str = "main", sha: str = "ab" * 20) -> bytes:
    """构造典型 GitHub push payload。"""
    body = {
        "ref": f"refs/heads/{branch}",
        "before": "0" * 40,
        "after": sha,
        "checkout_sha": sha,
        "repository": {"full_name": repo, "name": repo.split("/")[-1]},
        "pusher": {"name": "tester"},
    }
    return json.dumps(body).encode("utf-8")


def sign_github(secret: str, body: bytes) -> str:
    """GitHub 验签头值。"""
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def gitee_headers(secret: str, body: bytes, *, now: float | None = None) -> dict[str, str]:
    """Gitee 请求头（签名只覆盖时间戳）。"""
    stamp = str(int((now or time.time()) * 1000))
    token = _hmac_b64_empty(f"{stamp}\n{secret}")
    return {
        "X-Gitee-Event": "Push Hook",
        "X-Gitee-Token": token,
        "X-Gitee-Timestamp": stamp,
    }


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    """默认 GitHub 项目配置。"""
    return make_project(tmp_path)
