"""配置加载与校验。

配置文件为 ``config.toml``，含多个 ``[[projects]]`` 项；机密值支持
``env:VAR_NAME`` 形式从环境变量取，避免把 token 写进可入库的文件。
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

if sys.version_info >= (3, 11):  # pragma: no cover - 取决于运行版本
    import tomllib
else:  # pragma: no cover
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore[no-redef]

#: 阶段清单文件名（不含扩展名）的合法字符。
_STAGE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
#: commit sha 的合法形式，防止注入 shell。
SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
#: 支持的平台。
PLATFORMS = ("github", "gitee", "gitea", "gitlab")


class ConfigError(RuntimeError):
    """配置缺失、冲突或不合法。"""


@dataclass
class ProjectConfig:
    """单个项目的部署配置。

    Attributes:
        name: 项目名，全局唯一，同时作为 ``plans/`` 下的目录名。
        platform: 触发平台，取值见 :data:`PLATFORMS`。
        repo: 期望的仓库标识，与 payload 比对（大小写不敏感）。
        branch: 期望分支名，不含 ``refs/heads/``。
        token: URL 查询参数里的第一重凭证。
        hook_token: 请求头 ``X-Hook-Token`` 的第二重凭证。
        secret: 平台验签密钥（GitHub/Gitea/GitLab 签名或 Gitee secret）。
        ip_allowlist: 允许的来源 CIDR 列表；空列表表示不限制。
        stages: 阶段执行顺序。
        plan_dir: 项目目录绝对路径。
        feishu_webhook: 飞书自定义机器人地址。
        feishu_secret: 飞书签名密钥，空表示机器人未开启签名校验。
        owner_id: 失败时 @ 的飞书 open_id。
        timeout_secs: 单任务整体超时秒数。
        keep_releases: 保留的历史版本数量。
        log_tail_lines: 飞书卡片带的日志末尾行数。
        debug: 是否在校验失败响应里附带原因（生产必须为 False）。
        git_url: 私有仓库 clone 地址，可选。
        deploy_key: 只读 deploy key 路径，可选。
    """

    name: str
    platform: str
    repo: str
    branch: str
    token: str
    hook_token: str
    secret: str
    ip_allowlist: list[ipaddress.ip_network] = field(default_factory=list)
    stages: list[str] = field(default_factory=lambda: list(DEFAULT_STAGES))
    plan_dir: Path = Path(".")
    feishu_webhook: str = ""
    feishu_secret: str = ""
    owner_id: str = ""
    timeout_secs: int = 1800
    keep_releases: int = 5
    log_tail_lines: int = 50
    debug: bool = False
    git_url: str = ""
    deploy_key: str = ""

    # ---- 派生路径 ----

    @property
    def commands_dir(self) -> Path:
        """阶段命令清单目录。"""
        return self.plan_dir / "commands"

    @property
    def src_dir(self) -> Path:
        """源码检出目录。"""
        return self.plan_dir / "src"

    @property
    def releases_dir(self) -> Path:
        """构建产物版本目录。"""
        return self.plan_dir / "releases"

    @property
    def current_link(self) -> Path:
        """指向当前生效版本的软链接。"""
        return self.plan_dir / "current"

    @property
    def files_dir(self) -> Path:
        """伴随配置文件目录。"""
        return self.plan_dir / "files"

    @property
    def logs_dir(self) -> Path:
        """任务日志根目录。"""
        return self.plan_dir / "logs"

    def stage_file(self, stage: str) -> Path:
        """返回阶段清单文件路径。

        Args:
            stage: 阶段名。

        Returns:
            ``commands/<stage>.txt`` 的路径，文件可能不存在。
        """
        return self.commands_dir / f"{stage}.txt"


#: 默认阶段顺序。
DEFAULT_STAGES = ("checkout", "build", "test", "deploy")


@dataclass
class Settings:
    """全局配置。

    Attributes:
        projects: 项目名到配置的映射。
        token_index: URL token 到项目名的反查表。
        dedup_window_secs: 去重记录保留窗口秒数。
        max_body_bytes: 请求体上限，超出直接拒绝。
        history_size: ``/status`` 保留的历史任务数量。
        notify_enabled: 是否启用飞书通知（测试环境可关）。
    """

    projects: dict[str, ProjectConfig] = field(default_factory=dict)
    token_index: dict[str, str] = field(default_factory=dict)
    dedup_window_secs: int = 600
    max_body_bytes: int = 5 * 1024 * 1024
    history_size: int = 100
    notify_enabled: bool = True

    def __post_init__(self) -> None:
        """token 索引为空时从 projects 自动派生，便于编程构造。"""
        if not self.token_index:
            self.token_index = {p.token: name for name, p in self.projects.items() if p.token}

    def by_token(self, token: str) -> ProjectConfig | None:
        """用 URL token 定位项目。

        Args:
            token: 查询参数 ``token`` 的值。

        Returns:
            匹配的项目配置，找不到返回 ``None``。
        """
        if not token:
            return None
        name = self.token_index.get(token)
        return self.projects[name] if name else None

    def by_name(self, name: str) -> ProjectConfig | None:
        """用项目名定位配置。"""
        return self.projects.get(name)


def _resolve_secret(value: str, *, where: str) -> str:
    """解析 ``env:VAR`` 形式的机密值。

    Args:
        value: 配置里的原始字符串。
        where: 报错时说明配置位置。

    Returns:
        真实机密值；空串原样返回。

    Raises:
        ConfigError: 声明了 ``env:`` 但对应环境变量未设置。
    """
    if not value:
        return ""
    if value.startswith("env:"):
        var = value[4:].strip()
        if not var:
            raise ConfigError(f"{where}: env: 后缺少变量名")
        got = os.environ.get(var)
        if got is None:
            raise ConfigError(f"{where}: 环境变量 {var} 未设置")
        return got
    return value


def _parse_allowlist(items: Iterable[Any], *, where: str) -> list[ipaddress.ip_network]:
    """把 CIDR 字符串列表解析为网络对象。

    裸 IP 自动补成 /32 或 /128。

    Raises:
        ConfigError: 任一条目不是合法 IP 或 CIDR。
    """
    nets: list[ipaddress.ip_network] = []
    for raw in items:
        text = str(raw).strip()
        if not text:
            continue
        try:
            nets.append(ipaddress.ip_network(text, strict=False))
        except ValueError as exc:
            raise ConfigError(f"{where}: 非法 IP/CIDR {text!r}（{exc}）") from exc
    return nets


def _require_str(data: dict[str, Any], key: str, *, where: str) -> str:
    """读取必填字符串字段。

    Raises:
        ConfigError: 字段缺失、类型错误或为空。
    """
    if key not in data:
        raise ConfigError(f"{where}: 缺少必填项 {key!r}")
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: {key!r} 必须是非空字符串")
    return value.strip()


def _build_project(item: dict[str, Any], root: Path, defaults: dict[str, Any]) -> ProjectConfig:
    """由一段 TOML 表构造 :class:`ProjectConfig`。

    Args:
        item: ``[[projects]]`` 中的一项。
        root: 配置文件所在目录，用于解析相对路径。
        defaults: ``[defaults]`` 段，提供可继承的默认值。

    Returns:
        校验通过的项目配置。

    Raises:
        ConfigError: 字段不合法或路径冲突。
    """
    name = _require_str(item, "name", where="project")
    where = f"projects[{name}]"

    platform = str(item.get("platform", "")).strip().lower()
    if platform not in PLATFORMS:
        raise ConfigError(f"{where}: platform 必须是 {'/'.join(PLATFORMS)} 之一，当前 {platform!r}")

    stages_raw = item.get("stages") or list(DEFAULT_STAGES)
    if not isinstance(stages_raw, list) or not stages_raw:
        raise ConfigError(f"{where}: stages 必须是非空数组")
    stages = [str(s).strip().lower() for s in stages_raw]
    for stage in stages:
        if not _STAGE_RE.match(stage):
            raise ConfigError(f"{where}: 阶段名 {stage!r} 只允许 [a-z][a-z0-9_]{{0,31}}")
    if len(set(stages)) != len(stages):
        raise ConfigError(f"{where}: stages 存在重复项 {stages}")

    plan_dir_raw = str(item.get("plan_dir") or f"plans/{name}").strip()
    plan_dir = Path(plan_dir_raw)
    if not plan_dir.is_absolute():
        plan_dir = (root / plan_dir).resolve()

    timeout_secs = int(item.get("timeout_secs", defaults.get("timeout_secs", 1800)))
    if timeout_secs <= 0:
        raise ConfigError(f"{where}: timeout_secs 必须为正整数")
    keep_releases = int(item.get("keep_releases", defaults.get("keep_releases", 5)))
    if keep_releases < 1:
        raise ConfigError(f"{where}: keep_releases 至少为 1")
    log_tail_lines = int(item.get("log_tail_lines", defaults.get("log_tail_lines", 50)))
    if log_tail_lines < 1:
        raise ConfigError(f"{where}: log_tail_lines 至少为 1")

    project = ProjectConfig(
        name=name,
        platform=platform,
        repo=_require_str(item, "repo", where=where),
        branch=_require_str(item, "branch", where=where),
        token=_resolve_secret(_require_str(item, "token", where=where), where=f"{where}.token"),
        hook_token=_resolve_secret(
            _require_str(item, "hook_token", where=where), where=f"{where}.hook_token"
        ),
        secret=_resolve_secret(str(item.get("secret", "")), where=f"{where}.secret"),
        ip_allowlist=_parse_allowlist(
            item.get("ip_allowlist") or defaults.get("ip_allowlist") or [], where=f"{where}.ip_allowlist"
        ),
        stages=stages,
        plan_dir=plan_dir,
        feishu_webhook=_resolve_secret(
            str(item.get("feishu_webhook", "")), where=f"{where}.feishu_webhook"
        ),
        feishu_secret=_resolve_secret(str(item.get("feishu_secret", "")), where=f"{where}.feishu_secret"),
        owner_id=str(item.get("owner_id", "")).strip(),
        timeout_secs=timeout_secs,
        keep_releases=keep_releases,
        log_tail_lines=log_tail_lines,
        debug=bool(item.get("debug", defaults.get("debug", False))),
        git_url=str(item.get("git_url", "")).strip(),
        deploy_key=str(item.get("deploy_key", "")).strip(),
    )

    if project.platform in ("github", "gitea", "gitlab") and not project.secret:
        raise ConfigError(f"{where}: {project.platform} 平台必须配置验签 secret")
    if project.platform == "gitee" and not (project.secret or project.token):
        raise ConfigError(f"{where}: gitee 平台必须配置 secret")

    if not (project.commands_dir.is_dir() and project.commands_dir.exists()):
        raise ConfigError(f"{where}: commands 目录不存在 {project.commands_dir}")
    return project


def load_settings(path: str | os.PathLike[str]) -> Settings:
    """加载并校验配置文件。

    Args:
        path: ``config.toml`` 路径。

    Returns:
        可直接供 verify/pipeline 使用的 :class:`Settings`。

    Raises:
        ConfigError: 文件不存在、TOML 语法错误、项目名或 token 冲突、字段不合法。
    """
    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise ConfigError(f"配置文件不存在: {cfg_path}")
    try:
        with cfg_path.open("rb") as fp:
            raw = tomllib.load(fp)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"配置文件解析失败 {cfg_path}: {exc}") from exc

    defaults_raw = raw.get("defaults") or {}
    defaults: dict[str, Any] = {
        "timeout_secs": int(defaults_raw.get("timeout_secs", 1800)),
        "keep_releases": int(defaults_raw.get("keep_releases", 5)),
        "log_tail_lines": int(defaults_raw.get("log_tail_lines", 50)),
        "debug": bool(defaults_raw.get("debug", False)),
        "ip_allowlist": list(defaults_raw.get("ip_allowlist") or []),
    }

    projects_raw = raw.get("projects")
    if not isinstance(projects_raw, list) or not projects_raw:
        raise ConfigError("config 至少需要一个 [[projects]]")

    root = cfg_path.resolve().parent
    projects: dict[str, ProjectConfig] = {}
    token_index: dict[str, str] = {}
    for item in projects_raw:
        if not isinstance(item, dict):
            raise ConfigError("[[projects]] 每一项必须是表")
        project = _build_project(item, root, defaults)
        if project.name in projects:
            raise ConfigError(f"项目名重复: {project.name}")
        if project.token in token_index:
            raise ConfigError(
                f"token 重复，无法定位唯一项目: {project.name} 与 {token_index[project.token]}"
            )
        if project.hook_token == project.token:
            raise ConfigError(f"projects[{project.name}]: token 与 hook_token 不能相同（双重凭证失效）")
        projects[project.name] = project
        token_index[project.token] = project.name

    global_raw = raw.get("global") or {}
    return Settings(
        projects=projects,
        token_index=token_index,
        dedup_window_secs=int(global_raw.get("dedup_window_secs", 600)),
        max_body_bytes=int(global_raw.get("max_body_bytes", 5 * 1024 * 1024)),
        history_size=int(global_raw.get("history_size", 100)),
        notify_enabled=bool(global_raw.get("notify_enabled", True)),
    )
