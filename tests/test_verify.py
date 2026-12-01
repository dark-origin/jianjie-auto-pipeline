"""verify.py 五步校验链与四平台验签测试。"""

from __future__ import annotations

import hashlib
import hmac
import time

import pytest

from app.verify import (
    DedupStore,
    DuplicateError,
    PingEvent,
    VerifyError,
    check_hook_token,
    check_ip,
    check_repo_branch,
    client_ip,
    dedup_key,
    detect_platform,
    extract_branch,
    extract_repo,
    extract_sha,
    parse_body,
    verify_hook,
    verify_signature,
)

from .conftest import github_payload, gitee_headers, make_project, sign_github

GOOD_HEADERS = {
    "X-GitHub-Event": "push",
    "X-GitHub-Delivery": "d-1",
    "X-Hook-Token": "hook-token-2",
    "X-Real-IP": "140.82.112.10",
}


# ---- 平台识别 ----


def test_detect_platform_by_headers():
    assert detect_platform({"X-Gitlab-Event": "Push Hook"}) == "gitlab"
    assert detect_platform({"X-Gitee-Event": "Push Hook"}) == "gitee"
    assert detect_platform({"X-Gitea-Event": "push"}) == "gitea"
    assert detect_platform({"X-GitHub-Event": "push"}) == "github"
    assert detect_platform({"User-Agent": "curl"}) == ""
    # GitLab 优先于 GitHub
    assert detect_platform({"X-Gitlab-Event": "Push", "X-GitHub-Event": "push"}) == "gitlab"


# ---- body 解析 ----


def test_parse_body_rejects_oversize_and_bad_json():
    with pytest.raises(VerifyError):
        parse_body(b"x" * 100, max_bytes=10)
    with pytest.raises(VerifyError):
        parse_body(b"not json", max_bytes=1024)
    with pytest.raises(VerifyError):
        parse_body(b"[1,2]", max_bytes=1024)


# ---- 步骤 1：IP 白名单 ----


def test_ip_allowlist(tmp_path):
    p = make_project(tmp_path, ip_allowlist=["140.82.0.0/16"])
    check_ip(p, "140.82.112.10")
    with pytest.raises(VerifyError):
        check_ip(p, "1.2.3.4")
    with pytest.raises(VerifyError):
        check_ip(p, "not-an-ip")
    # 空白名单不限制
    check_ip(make_project(tmp_path), "1.2.3.4")


def test_client_ip_ignores_xff():
    headers = {"X-Real-IP": "140.82.1.1", "X-Forwarded-For": "9.9.9.9"}
    assert client_ip(headers) == "140.82.1.1"
    assert client_ip({"X-Forwarded-For": "9.9.9.9"}, peer="10.0.0.1") == "10.0.0.1"


# ---- 步骤 3：第二凭证 ----


def test_hook_token_constant_time(tmp_path):
    p = make_project(tmp_path)
    check_hook_token(p, {"X-Hook-Token": "hook-token-2"})
    with pytest.raises(VerifyError):
        check_hook_token(p, {"X-Hook-Token": "wrong"})
    with pytest.raises(VerifyError):
        check_hook_token(p, {})


# ---- 步骤 4：payload 解析与比对 ----


def test_extract_repo_normalization():
    assert extract_repo({"repository": {"full_name": "Org/Demo"}}) == "org/demo"
    assert extract_repo({"project": {"path_with_namespace": "org/demo"}}) == "org/demo"
    url = {"repository": {"clone_url": "https://git.host/org/demo.git"}}
    assert extract_repo(url) == "org/demo"
    assert extract_repo({"repository": {"ssh_url": "git@git.host:22/org/demo.git"}}) == "org/demo"
    assert extract_repo({}) == ""


def test_extract_branch_strips_prefix_and_rejects_tag():
    assert extract_branch({"ref": "refs/heads/main"}) == ("main", "refs/heads/main")
    assert extract_branch({"ref": "main"}) == ("main", "refs/heads/main")
    with pytest.raises(VerifyError):
        extract_branch({"ref": "refs/tags/v1"})
    with pytest.raises(VerifyError):
        extract_branch({})


def test_extract_sha_rejects_zero_and_invalid():
    assert extract_sha({"after": "AB" * 20}) == "ab" * 20
    assert extract_sha({"after": "ab" * 20, "checkout_sha": ""}) == "ab" * 20
    assert extract_sha({"head_commit": {"id": "cd" * 20}}) == "cd" * 20
    assert extract_sha({"commits": [{"id": "x"}, {"id": "ef" * 20}]}) == "ef" * 20
    with pytest.raises(VerifyError):
        extract_sha({"after": "0" * 40})  # 分支删除
    with pytest.raises(VerifyError):
        extract_sha({"after": "not-hex; rm -rf /"})
    with pytest.raises(VerifyError):
        extract_sha({})


def test_check_repo_branch_mismatch(tmp_path):
    p = make_project(tmp_path)
    check_repo_branch(p, "org/demo", "main")
    with pytest.raises(VerifyError):
        check_repo_branch(p, "org/other", "main")
    with pytest.raises(VerifyError):
        check_repo_branch(p, "org/demo", "dev")


# ---- 步骤 5：四平台验签 ----


def test_github_signature(tmp_path):
    p = make_project(tmp_path)
    body = github_payload()
    verify_signature(p, body, {"X-Hub-Signature-256": sign_github(p.secret, body)})
    with pytest.raises(VerifyError):
        verify_signature(p, body, {"X-Hub-Signature-256": "sha256=" + "0" * 64})
    with pytest.raises(VerifyError):
        verify_signature(p, body, {})


def test_gitee_signature_with_timestamp_window(tmp_path):
    p = make_project(tmp_path, platform="gitee")
    body = github_payload()
    headers = gitee_headers(p.secret, body, now=time.time())
    verify_signature(p, body, headers)
    # 过期时间戳（6 分钟前）
    old = gitee_headers(p.secret, body, now=time.time() - 360)
    with pytest.raises(VerifyError):
        verify_signature(p, body, old)
    # 错误签名
    bad = gitee_headers("wrong-secret", body, now=time.time())
    with pytest.raises(VerifyError):
        verify_signature(p, body, bad)
    # 缺时间戳
    with pytest.raises(VerifyError):
        verify_signature(p, body, {"X-Gitee-Token": "x"})


def test_gitea_and_gitlab_signature(tmp_path):
    gitea = make_project(tmp_path, platform="gitea")
    body = github_payload()
    digest = hmac.new(gitea.secret.encode(), body, hashlib.sha256).hexdigest()
    verify_signature(gitea, body, {"X-Gitea-Signature": digest})
    with pytest.raises(VerifyError):
        verify_signature(gitea, body, {"X-Gitea-Signature": "0" * 64})

    gitlab = make_project(tmp_path, platform="gitlab")
    verify_signature(gitlab, body, {"X-Gitlab-Token": gitlab.secret})
    with pytest.raises(VerifyError):
        verify_signature(gitlab, body, {"X-Gitlab-Token": "nope"})


# ---- 去重 ----


def test_dedup_store_window():
    store = DedupStore(window_secs=600)
    assert store.check("k1", now=1000.0)
    assert not store.check("k1", now=1005.0)  # 窗口内重复
    assert store.check("k1", now=1700.0)  # 过期后放行
    assert store.check("", now=1000.0)  # 空键不去重


def test_dedup_key_shapes(tmp_path):
    p = make_project(tmp_path)
    k = dedup_key(p, {"X-GitHub-Delivery": "abc"}, {}, sha="ab" * 20)
    assert k == "demo:abc"
    # Gitee 无 delivery：sha + 600 秒窗口
    k2 = dedup_key(p, {}, {}, sha="ab" * 20, timestamp="1700000000000")
    assert k2.startswith("demo:ab" * 1) and "ab" * 20 in k2
    assert k2 == "demo:" + "ab" * 20 + f":{1700000000000 // 1000 // 600}"
    assert dedup_key(p, {}, {}, sha="") == ""


# ---- 总入口 verify_hook ----


def _full_headers(body: bytes, **extra) -> dict[str, str]:
    headers = dict(GOOD_HEADERS)
    headers["X-Hub-Signature-256"] = sign_github("webhook-secret", body)
    headers.update(extra)
    return headers


class _Settings:
    max_body_bytes = 5 * 1024 * 1024
    dedup_window_secs = 600


def test_verify_hook_happy_path(tmp_path):
    p = make_project(tmp_path)
    body = github_payload()
    ctx = verify_hook(settings=_Settings(), project=p, headers=_full_headers(body), body=body)
    assert ctx.repo == "org/demo"
    assert ctx.branch == "main"
    assert ctx.sha == "ab" * 20
    assert ctx.platform == "github"
    assert ctx.event == "push"


def test_verify_hook_ping(tmp_path):
    p = make_project(tmp_path)
    body = github_payload()
    headers = _full_headers(body)
    headers["X-GitHub-Event"] = "ping"
    with pytest.raises(PingEvent):
        verify_hook(settings=_Settings(), project=p, headers=headers, body=body)


def test_verify_hook_wrong_repo_same_token(tmp_path):
    """同 token 推别的仓库必须被拒（防越权）。"""
    p = make_project(tmp_path)
    body = github_payload(repo="org/other")
    with pytest.raises(VerifyError):
        verify_hook(settings=_Settings(), project=p, headers=_full_headers(body), body=body)


def test_verify_hook_tampered_body(tmp_path):
    """签名与 body 不一致必须被拒。"""
    p = make_project(tmp_path)
    body = github_payload()
    headers = _full_headers(body)
    tampered = github_payload(sha="ff" * 20)
    with pytest.raises(VerifyError):
        verify_hook(settings=_Settings(), project=p, headers=headers, body=tampered)


def test_verify_hook_ip_blocked(tmp_path):
    p = make_project(tmp_path, ip_allowlist=["10.0.0.0/8"])
    body = github_payload()
    with pytest.raises(VerifyError):
        verify_hook(settings=_Settings(), project=p, headers=_full_headers(body), body=body)


def test_verify_hook_missing_hook_token(tmp_path):
    p = make_project(tmp_path)
    body = github_payload()
    headers = _full_headers(body)
    del headers["X-Hook-Token"]
    with pytest.raises(VerifyError):
        verify_hook(settings=_Settings(), project=p, headers=headers, body=body)


def test_verify_hook_non_push_event(tmp_path):
    p = make_project(tmp_path)
    body = github_payload()
    headers = _full_headers(body)
    headers["X-GitHub-Event"] = "issues"
    with pytest.raises(VerifyError):
        verify_hook(settings=_Settings(), project=p, headers=headers, body=body)


def test_verify_hook_dedup(tmp_path):
    p = make_project(tmp_path)
    body = github_payload()
    store = DedupStore(window_secs=600)
    ctx = verify_hook(settings=_Settings(), project=p, headers=_full_headers(body), body=body, dedup=store)
    assert ctx.sha == "ab" * 20
    with pytest.raises(DuplicateError):
        verify_hook(settings=_Settings(), project=p, headers=_full_headers(body), body=body, dedup=store)
