# 项目协作与目录规范

本文件定义 `jianjie-auto-pipeline` 仓库的目录职责和项目级约束。全局 rpi 规范仍适用；发生冲突时遵循更严格的约束。

## 目录职责

| 路径 | 用途 | 维护规则 |
|---|---|---|
| `app/` | FastAPI 应用与核心逻辑 | 按职责维护模块：`main.py` 路由、`config.py` 配置、`models.py` 数据模型、`verify.py` 校验、`pipeline.py` 流水线、`notify.py` 通知。避免跨模块重复实现。 |
| `tests/` | pytest 测试 | 测试按模块组织；共享 fixtures 放 `conftest.py`。文件系统测试使用 `tmp_path`，不得在仓库根或 `plans/` 写运行产物。 |
| `plans/<项目>/commands/` | 阶段命令清单 | 每个阶段一个 `<stage>.txt`。流水线以 `bash -e` 执行；文件不存在表示跳过该阶段。部署时服务账号应只读此目录。 |
| `plans/<项目>/files/` | 可选的静态伴随文件 | 由项目部署清单按需复制到发布目录。空目录可用 `.gitkeep` 保留。 |
| `plans/<项目>/src/` | Git 工作区 | 运行时检出和更新源码；自动生成，不提交源码副本。 |
| `plans/<项目>/releases/` | 按版本保存的发布产物 | 运行时生成；部署成功后按配置清理旧版本。 |
| `plans/<项目>/logs/` | job 与阶段日志 | 运行时生成；日志路径为 `logs/<job_id>/<stage>.log`。不得写入密钥。 |
| `plans/<项目>/current` | 当前发布版本入口 | 运行时软链接，由 deploy 阶段切换；不要将其作为普通文件提交。 |
| `doc/` | 系统设计与时序文档 | 保存 `webhook-cicd-design.md`、`webhook-cicd-sequence.md` 及配套 XMind 文件；涉及设计契约的改动应同步更新。 |
| `scripts/` | 本地开发便捷脚本 | `start.ps1` 创建虚拟环境、安装依赖并启动服务；不得写入凭证。 |
| `deploy/` | 生产部署模板 | 放置无真实密钥的配置模板、systemd 和 Nginx 示例。实际服务器配置与证书保存在目标环境。 |
| 仓库根目录 `config.toml` | 本地开发配置 | 仅使用开发凭证；不得放真实生产密钥。生产配置通过独立文件和环境变量管理。 |
| `doc/webhook-cicd-design.md`、`doc/webhook-cicd-sequence.md` | 设计与流程文档 | 修改安全校验顺序、阶段语义、配置契约或部署行为时同步更新。 |
| `README.md` | 用户入口文档 | 保持快速开始、接口、配置和目录说明与实现一致。 |
| `.venv/` | 本地 Python 虚拟环境 | 不提交；依赖版本由 `requirements.txt` 管理。 |
| `.rpi/` | 本地 agent 工具状态 | 不放项目源码或运行数据；不提交会话临时状态。 |

运行时目录 `plans/*/src/`、`releases/`、`logs/`、`current` 已由 `.gitignore` 排除。命令清单和静态伴随文件属于项目配置，可以纳入版本控制。

## 开发约定

- Python 代码遵循 PEP 8；公共函数与类提供清楚的 docstring。
- 安全校验失败不得回显内部凭证或详细错误；本地调试开关不得用于生产。
- 外部输入进入命令环境前必须校验。shell 命令中的路径和配置值应正确引用。
- 任务阶段失败时停止后续阶段；deploy 切换必须在构建与测试成功后执行。
- 发送通知失败应记录日志，不得改变发布结果。
- 临时脚本、下载物和探针写在 `~/.rpi/tmp/<独立目录>/`，工作结束后删除。
- 不读取 `.env`、`.env.*` 等凭证文件；不要把密钥写进测试输出、文档或日志。
- 未经用户明确要求，不执行 git 写操作或提交。

## 常用命令

Windows PowerShell：

```powershell
# 安装依赖
py -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt

# 启动本地服务
.venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8300

# 运行测试
.venv/Scripts/python.exe -m pytest tests
```

项目当前使用 Python 3.10；配置模块需要兼容 3.10 的 TOML 读取方式。阶段命令依赖 Bash，生产部署环境应提供 GNU Bash。
