"""安全校验：平台识别、五步校验链、payload 解析、幂等去重。

校验顺序固定，任一步失败立即抛 :class:`VerifyError`，后续步骤不再执行：

1. IP 白名单（只信 Nginx 写入的 ``X-Real-IP``）
2. URL token 定位唯一项目
3. 第二凭证 ``X-Hook-Token``
4. payload 的 repo / branch 与项目配置比对
5. 按配置平台验签（请求头只作线索，不作为放行依据）
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping

from .config import ProjectConfig, SHA_RE

#: 提取 commit sha 时按顺序尝试的 payload 字段。
_SHA_KEYS = ("checkout_sha", "after", "head_commit", "head_commit_id")
#: 提取仓库标识时按顺序尝试的 payload 字段路径。
_REPO_KEYS = (
    ("project", "path_with_namespace"),
    ("repository", "full_name"),
    ("path_with_namespace"),
    ("repository", "name"),
)

_HEX_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")
_ALL_ZERO = re.compile(r"^0+$")


class VerifyError(Exception):
    """校验失败。

    Args:
        reason: 面向排障的失败原因，仅在 ``debug`` 开启时回传给调用方。
        status: 建议的 HTTP 状态码。生产默认由路由统一压成 404。
        kind: 失败分类，用于日志与计数。
    """

    def __init__(self, reason: str, *, status: int = 404, kind: str = "reject") -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.kind = kind


class DuplicateError(VerifyError):
    """重复事件，应返回 202 而非 404。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason, status=202, kind="duplicate")


class PingEvent(Exception):
    """平台连通性测试事件，返回 200 后不入队。"""

    def __init__(self, platform: str) -> None:
        super().__init__(f"ping event from {platform}")
        self.platform = platform


@dataclass
class HookContext:
    """校验通过后交给队列的上下文。

    Attributes:
        project: 命中的项目配置。
        repo: 规范化后的仓库标识（小写）。
        branch: 已去掉 ``refs/heads/`` 的分支名。
        sha: 校验过的十六进制 commit sha。
        delivery_id: 平台事件 ID，可能为空。
        client_ip: 来源 IP 字符串。
        platform: 请求头识别出的平台，可能与配置不同（仅作日志线索）。
        event: 归一化后的事件名。
    """

    project: ProjectConfig
    repo: str
    branch: str
    sha: str
    delivery_id: str
    client_ip: str
    platform: str
    event: str


# --------------------------------------------------------------------------
# 头部与 body 读取
# --------------------------------------------------------------------------


def _header(headers: Mapping[str, str], *names: str) -> str:
    """大小写不敏感地取第一个存在的请求头。

    Args:
        headers: 请求头映射（键可能是任意大小写）。
        names: 候选头名。

    Returns:
        头值，均不存在时返回 ``""``。
    """
    lowered = {str(k).lower(): v for k, v in headers.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value:
            return str(value).strip()
    return ""


def detect_platform(headers: Mapping[str, str]) -> str:
    """按特有头识别来源平台。

    识别顺序 GitLab → Gitee → Gitea → GitHub。结果只用于日志与提示，
    验签始终按项目配置的 ``platform`` 执行。

    Args:
        headers: 请求头映射。

    Returns:
        :data:`app.config.PLATFORMS` 之一，识别不出返回 ``""``。
    """
    lowered = {str(k).lower() for k, v in headers.items() if v}
    if "x-gitlab-event" in lowered:
        return "gitlab"
    if "x-gitee-event" in lowered:
        return "gitee"
    if "x-gitea-event" in lowered or "x-gitea-signature" in lowered:
        return "gitea"
    if "x-github-event" in lowered or "x-hub-signature-256" in lowered:
        return "github"
    return ""


def get_event(headers: Mapping[str, str], payload: Mapping[str, Any]) -> str:
    """提取并归一化事件名。

    Args:
        headers: 请求头映射。
        payload: 已解析的请求体。

    Returns:
        小写事件名，例如 ``push``、``ping``；取不到返回 ``""``。
    """
    raw = _header(
        headers,
        "X-GitHub-Event",
        "X-Gitee-Event",
        "X-Gitea-Event",
        "X-Gitlab-Event",
    )
    if not raw:
        kind = payload.get("object_kind") or payload.get("event") or ""
        raw = str(kind)
    return raw.strip().lower().replace(" hook", "")


def parse_body(body: bytes, *, max_bytes: int) -> dict[str, Any]:
    """解析 JSON 请求体。

    Args:
        body: 原始字节，验签必须用同一份字节。
        max_bytes: 允许的最大字节数。

    Returns:
        解析后的字典。

    Raises:
        VerifyError: 超过大小限制、不是合法 JSON 或顶层不是对象。
    """
    if len(body) > max_bytes:
        raise VerifyError(f"body too large: {len(body)} > {max_bytes}", kind="body")
    if not body:
        raise VerifyError("empty body", kind="body")
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerifyError(f"invalid json body: {exc}", kind="body") from exc
    if not isinstance(data, dict):
        raise VerifyError("json body must be an object", kind="body")
    return data


# --------------------------------------------------------------------------
# 步骤 1：IP 白名单
# --------------------------------------------------------------------------


def client_ip(headers: Mapping[str, str], *, peer: str = "") -> str:
    """取真实来源 IP。

    只读 Nginx 覆盖写入的 ``X-Real-IP``，禁止直接信任客户端可伪造的
    ``X-Forwarded-For``。

    Args:
        headers: 请求头映射。
        peer: 直连对端地址，作为兜底。

    Returns:
        IP 字符串，取不到返回 ``""``。
    """
    return _header(headers, "X-Real-IP") or peer.strip()


def check_ip(project: ProjectConfig, ip: str) -> None:
    """步骤 1：IP 白名单匹配。

    Args:
        project: 项目配置。
        ip: 来源 IP。

    Raises:
        VerifyError: 白名单非空且 IP 不在其中，或 IP 不可解析。
    """
    if not project.ip_allowlist:
        return
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError as exc:
        raise VerifyError(f"cannot resolve client ip {ip!r}", kind="ip") from exc
    for entry in project.ip_allowlist:
        # 兼容绕过 load_settings 构造的配置（字符串未预解析）
        net = entry if isinstance(entry, (ipaddress.IPv4Network, ipaddress.IPv6Network)) else ipaddress.ip_network(str(entry), strict=False)
        if addr in net:
            return
    raise VerifyError(f"client ip {ip} not in allowlist", kind="ip")


# --------------------------------------------------------------------------
# 步骤 2/3：凭证
# --------------------------------------------------------------------------


def check_hook_token(project: ProjectConfig, headers: Mapping[str, str]) -> None:
    """步骤 3：第二凭证 ``X-Hook-Token`` 恒定时间比对。

    Args:
        project: 项目配置。
        headers: 请求头映射。

    Raises:
        VerifyError: 头缺失或与配置不一致。
    """
    got = _header(headers, "X-Hook-Token")
    if not hmac.compare_digest(got.encode("utf-8"), project.hook_token.encode("utf-8")):
        raise VerifyError("hook token mismatch", kind="token2")


# --------------------------------------------------------------------------
# 步骤 4：payload 解析与比对
# --------------------------------------------------------------------------


def _norm_repo(value: str) -> str:
    """把各种仓库写法归一为 ``owner/name`` 小写。

    支持 ``git@host:owner/name.git``、``https://host/owner/name.git``、
    ``owner/name`` 三种形式；URL 里的端口（``host:22``）不会被误判成
    ``owner/name`` 分隔符。

    Args:
        value: 原始仓库标识。

    Returns:
        归一化字符串；无法识别时返回小写原值。
    """
    text = value.strip().lower()
    if not text:
        return ""
    if "://" in text:
        text = text.split("://", 1)[1]
        text = text.split("/", 1)[1] if "/" in text else ""
    elif text.startswith("git@") or re.match(r"^[^/\s]+@", text):
        text = text.split("@", 1)[1]
    if text.endswith(".git"):
        text = text[:-4]
    # scp 形式（git@host:owner/name）或带端口（host:22/owner/name）：
    # 冒号在首个斜杠之前时，丢弃主机段
    colon = text.find(":")
    slash = text.find("/")
    if colon != -1 and (slash == -1 or colon < slash):
        text = text[colon + 1 :]
        # 端口形式 host:22/owner/name：丢弃纯数字端口段
        parts = text.split("/", 1)
        if len(parts) == 2 and parts[0].isdigit() and "/" in parts[1]:
            text = parts[1]
    return text.strip("/")


def extract_repo(payload: Mapping[str, Any]) -> str:
    """从 payload 提取仓库标识。

    Args:
        payload: 已解析的请求体。

    Returns:
        归一化后的 ``owner/name``；找不到返回 ``""``。
    """
    for key_path in _REPO_KEYS:
        node: Any = payload
        for part in key_path:
            if isinstance(node, Mapping):
                node = node.get(part)
            else:
                node = None
                break
        if isinstance(node, str) and node.strip():
            return _norm_repo(node)
    # 兜底：从仓库 URL 推导
    repo = payload.get("repository")
    if isinstance(repo, Mapping):
        for url_key in ("html_url", "clone_url", "ssh_url", "url", "git_http_url", "git_ssh_url"):
            url = repo.get(url_key)
            if isinstance(url, str) and url.strip():
                got = _norm_repo(url)
                if got.count("/") == 1:
                    return got
    return ""


def extract_branch(payload: Mapping[str, Any]) -> tuple[str, str]:
    """从 payload 提取分支名。

    Args:
        payload: 已解析的请求体。

    Returns:
        ``(branch, ref)``；``ref`` 为原始值，非分支 ref 时 branch 为空。

    Raises:
        VerifyError: ref 指向 tag 或缺少 ref 字段。
    """
    ref = str(payload.get("ref") or "").strip()
    if not ref:
        raise VerifyError("payload has no ref", kind="ref")
    if ref.startswith("refs/tags/"):
        raise VerifyError(f"tag push is not supported: {ref}", kind="ref")
    if ref.startswith("refs/heads/"):
        return ref[len("refs/heads/") :], ref
    # Gitee 部分版本直接给分支名
    if "/" not in ref and ref not in ("HEAD",):
        return ref, f"refs/heads/{ref}"
    raise VerifyError(f"unsupported ref: {ref}", kind="ref")


def extract_sha(payload: Mapping[str, Any]) -> str:
    """从 payload 提取本次推送的 head commit sha。

    Args:
        payload: 已解析的请求体。

    Returns:
        小写十六进制 sha。

    Raises:
        VerifyError: 取不到 sha、格式不合法，或为全 0（分支删除事件）。
    """
    for key in _SHA_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            if _HEX_RE.match(value):
                if _ALL_ZERO.match(value):
                    raise VerifyError("branch deletion event (all-zero sha)", kind="sha")
                return value.lower()
        elif isinstance(value, Mapping):
            cid = value.get("id") or value.get("sha")
            if isinstance(cid, str) and _HEX_RE.match(cid):
                return cid.lower()
    commits = payload.get("commits")
    if isinstance(commits, list) and commits:
        last = commits[-1]
        if isinstance(last, Mapping):
            cid = last.get("id") or last.get("sha")
            if isinstance(cid, str) and _HEX_RE.match(cid):
                return cid.lower()
    raise VerifyError("cannot extract commit sha from payload", kind="sha")


def check_repo_branch(project: ProjectConfig, repo: str, branch: str) -> None:
    """步骤 4：repo / branch 比对。

    Args:
        project: 项目配置。
        repo: 归一化后的仓库标识。
        branch: 已去前缀的分支名。

    Raises:
        VerifyError: 任一不一致，防止一个 token 越权部署其他仓库。
    """
    want_repo = _norm_repo(project.repo)
    if not want_repo or repo != want_repo:
        raise VerifyError(f"repo mismatch: payload={repo!r} config={want_repo!r}", kind="repo")
    if branch != project.branch.strip():
        raise VerifyError(f"branch mismatch: payload={branch!r} config={project.branch!r}", kind="branch")


# --------------------------------------------------------------------------
# 步骤 5：分平台验签
# --------------------------------------------------------------------------


def _hmac_hex(secret: str, body: bytes) -> str:
    """对 body 做 HMAC-SHA256，返回小写十六进制。"""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _hmac_b64_empty(secret_key: str) -> str:
    """以 ``secret_key`` 为 key 对空串做 HMAC-SHA256，返回 base64。

    Gitee 与飞书共用该算法（key 均为 ``timestamp\\nsecret``）。
    """
    digest = hmac.new(secret_key.encode("utf-8"), b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _match(got: str, want: str) -> bool:
    """恒定时间比较，容忍前导/空白差异。"""
    return hmac.compare_digest(got.strip().encode("utf-8"), want.strip().encode("utf-8"))


def verify_signature(
    project: ProjectConfig,
    body: bytes,
    headers: Mapping[str, str],
    *,
    now: float | None = None,
    max_skew_secs: int = 300,
) -> None:
    """步骤 5：按配置平台验签。

    Args:
        project: 项目配置，决定算法。
        body: 原始请求体字节。
        headers: 请求头映射。
        now: 注入的当前时间，便于测试。
        max_skew_secs: 时间戳允许偏差秒数（仅带时间戳的平台使用）。

    Raises:
        VerifyError: 签名头缺失、时间戳过期或签名不匹配。
    """
    if not project.secret:
        raise VerifyError(f"projects[{project.name}]: secret is empty, cannot verify", kind="signature")

    if project.platform == "github":
        got = _header(headers, "X-Hub-Signature-256")
        if not got:
            raise VerifyError("missing X-Hub-Signature-256", kind="signature")
        want = "sha256=" + _hmac_hex(project.secret, body)
        if not _match(got, want):
            raise VerifyError("github signature mismatch", kind="signature")
        return

    if project.platform == "gitea":
        got = _header(headers, "X-Gitea-Signature")
        if not got:
            raise VerifyError("missing X-Gitea-Signature", kind="signature")
        if not _match(got, _hmac_hex(project.secret, body)):
            raise VerifyError("gitea signature mismatch", kind="signature")
        return

    if project.platform == "gitlab":
        plain = _header(headers, "X-Gitlab-Token")
        signed = _header(headers, "X-Gitlab-Webhook-Signature")
        if signed:
            want = base64.b64encode(
                hmac.new(project.secret.encode("utf-8"), body, hashlib.sha256).digest()
            ).decode("utf-8")
            if not _match(signed, want):
                raise VerifyError("gitlab signature mismatch", kind="signature")
            return
        if not plain:
            raise VerifyError("missing X-Gitlab-Token or X-Gitlab-Webhook-Signature", kind="signature")
        if not _match(plain, project.secret):
            raise VerifyError("gitlab token mismatch", kind="signature")
        return

    if project.platform == "gitee":
        # Gitee 密码模式不签 body，签名只覆盖时间戳，必须叠加时间窗口与 IP 白名单
        got = _header(headers, "X-Gitee-Token")
        stamp = _header(headers, "X-Gitee-Timestamp")
        if not got or not stamp:
            raise VerifyError("missing X-Gitee-Token or X-Gitee-Timestamp", kind="signature")
        if not _age_ok(stamp, now=now, max_skew_secs=max_skew_secs):
            raise VerifyError("gitee timestamp expired", kind="signature")
        want = _hmac_b64_empty(f"{stamp}\n{project.secret}")
        if not _match(got, want):
            raise VerifyError("gitee signature mismatch", kind="signature")
        return

    raise VerifyError(f"unknown platform {project.platform!r}", kind="signature")


def _age_ok(stamp: str, *, now: float | None, max_skew_secs: int) -> bool:
    """判断时间戳是否在允许窗口内，自动兼容秒级与毫秒级。

    Args:
        stamp: 请求头里的时间戳字符串。
        now: 当前时间，None 时取 ``time.time()``。
        max_skew_secs: 允许偏差秒数。

    Returns:
        合法且在窗口内返回 True；无法解析返回 False。
    """
    try:
        value = float(stamp)
    except ValueError:
        return False
    if value > 1e11:  # 毫秒级
        value /= 1000.0
    current = time.time() if now is None else now
    return abs(current - value) <= max_skew_secs


# --------------------------------------------------------------------------
# 幂等去重
# --------------------------------------------------------------------------


class DedupStore:
    """按时间窗口保留已处理事件 ID 的内存去重表。

    非线程安全，只在单事件循环内使用。
    """

    def __init__(self, window_secs: int = 600, max_size: int = 2048) -> None:
        """初始化。

        Args:
            window_secs: 记录保留窗口秒数。
            max_size: 表容量上限，超出时按时间淘汰最旧记录。
        """
        self._window = max(1, window_secs)
        self._max = max(16, max_size)
        self._seen: dict[str, float] = {}

    def check(self, key: str, *, now: float | None = None) -> bool:
        """登记事件键并判断是否首次出现。

        Args:
            key: 去重键，空串表示无法去重。
            now: 注入的当前时间，便于测试。

        Returns:
            首次出现返回 True（放行）；重复返回 False。
        """
        if not key:
            return True
        current = time.time() if now is None else now
        self._evict(current)
        if key in self._seen:
            return False
        self._seen[key] = current
        return True

    def _evict(self, now: float) -> None:
        """清理过期记录并在超容量时淘汰最旧项。"""
        cutoff = now - self._window
        for key, stamp in list(self._seen.items()):
            if stamp < cutoff:
                self._seen.pop(key, None)
        while len(self._seen) >= self._max:
            oldest = min(self._seen.items(), key=lambda kv: kv[1])[0]
            self._seen.pop(oldest, None)

    def __len__(self) -> int:
        return len(self._seen)


def dedup_key(
    project: ProjectConfig,
    headers: Mapping[str, str],
    payload: Mapping[str, str],
    *,
    sha: str = "",
    timestamp: str = "",
    bucket_secs: int = 600,
) -> str:
    """构造去重键。

    GitHub/Gitea/GitLab 用平台事件 ID；Gitee 无 delivery id，改用
    ``项目 + sha + 时间戳窗口``，同一窗口内只放行一次。

    Args:
        project: 项目配置。
        headers: 请求头映射。
        payload: 已解析的请求体。
        sha: 已校验的 commit sha。
        timestamp: Gitee 时间戳头原值（毫秒或秒）。
        bucket_secs: 无 delivery id 时的去重窗口秒数。

    Returns:
        去重键；无法构造时返回 ``""``（表示不去重）。
    """
    delivery = _header(
        headers,
        "X-GitHub-Delivery",
        "X-Gitea-Delivery",
        "X-Gitlab-Request-UUID",
        "X-Request-Id",
    )
    if not delivery:
        delivery = str(payload.get("uuid") or "")
    if delivery:
        return f"{project.name}:{delivery}"
    if not sha:
        return ""
    if not timestamp.replace(".", "", 1).isdigit():
        return f"{project.name}:{sha}:none"
    value = float(timestamp)
    if value > 1e11:  # 毫秒级
        value /= 1000.0
    return f"{project.name}:{sha}:{int(value // max(1, bucket_secs))}"


# --------------------------------------------------------------------------
# 总入口
# --------------------------------------------------------------------------


def verify_hook(
    *,
    settings: Any,
    project: ProjectConfig,
    headers: Mapping[str, str],
    body: bytes,
    peer_ip: str = "",
    dedup: DedupStore | None = None,
    now: float | None = None,
) -> HookContext:
    """对已定位项目的请求执行步骤 1、3、4、5 并解析上下文。

    步骤 2（token 定位项目）由路由完成，因为定位失败时没有项目配置可比对。

    Args:
        settings: :class:`app.config.Settings`，读取去重窗口等全局项。
        project: token 定位到的项目配置。
        headers: 请求头映射。
        body: 原始请求体字节，验签与解析共用同一份。
        peer_ip: 直连对端地址兜底。
        dedup: 去重表，None 时跳过去重。
        now: 注入当前时间，便于测试。

    Returns:
        :class:`HookContext`。

    Raises:
        VerifyError: 任一步校验失败。
        DuplicateError: 事件已处理过。
        PingEvent: 平台连通性测试事件。
    """
    ip = client_ip(headers, peer=peer_ip)
    check_ip(project, ip)

    payload = parse_body(body, max_bytes=settings.max_body_bytes)
    detected = detect_platform(headers)
    event = get_event(headers, payload)

    if event in ("ping", "pong", "hook_ping", "test"):
        raise PingEvent(detected or project.platform)
    if event and event != "push":
        raise VerifyError(f"unsupported event {event!r}", kind="event")

    check_hook_token(project, headers)

    repo = extract_repo(payload)
    branch, _ref = extract_branch(payload)
    sha = extract_sha(payload)
    if not SHA_RE.match(sha):
        raise VerifyError("commit sha failed format check", kind="sha")
    check_repo_branch(project, repo, branch)

    verify_signature(project, body, headers, now=now)

    delivery = _header(
        headers,
        "X-GitHub-Delivery",
        "X-Gitea-Delivery",
        "X-Gitlab-Request-UUID",
        "X-Request-Id",
    )
    if dedup is not None:
        key = dedup_key(
            project,
            headers,
            payload,
            sha=sha,
            timestamp=_header(headers, "X-Gitee-Timestamp"),
            bucket_secs=int(getattr(settings, "dedup_window_secs", 600)),
        )
        if not dedup.check(key, now=now):
            raise DuplicateError(f"duplicate event: {key or delivery}")

    return HookContext(
        project=project,
        repo=repo,
        branch=branch,
        sha=sha,
        delivery_id=delivery,
        client_ip=ip,
        platform=detected or project.platform,
        event=event or "push",
    )
