# jianjie-auto-pipeline

基于 FastAPI 的多仓库 Webhook 自动发布系统。接收 GitHub、Gitee、Gitea、GitLab 的 push 事件，完成来源与签名校验后，按配置执行 checkout、build、test、deploy 阶段，并可通过飞书机器人发送阶段通知。

总体设计见 [doc/webhook-cicd-design.md](doc/webhook-cicd-design.md)，处理时序见 [doc/webhook-cicd-sequence.md](doc/webhook-cicd-sequence.md)。

## 功能

- 四个平台的 webhook 识别与验签。
- IP 白名单、URL token、`X-Hook-Token`、仓库与分支比对组成的请求校验链。
- 每个项目独立队列；项目内串行执行，项目间并行执行。
- 每阶段通过独立的 `bash -e` 进程运行命令清单；失败时停止后续阶段。
- 发布产物按 commit SHA 存放，部署阶段切换 `current` 软链接。
- 提供 `/health` 和带 token 鉴权的 `/status` 查询接口。
- 可配置飞书阶段通知。

## 目录结构

```text
.
├── .github/workflows/           # GitHub Actions CI：测试、编译检查与部署包构建
├── doc/                         # 自动发布系统设计与时序文档
├── scripts/                     # 本地启动等便捷脚本
├── app/                         # 应用代码
│   ├── main.py                  # FastAPI 路由与应用生命周期
│   ├── config.py                # TOML 配置读取、解析与校验
│   ├── models.py                # Job 与阶段结果数据模型
│   ├── verify.py                # webhook 校验、平台验签与去重
│   ├── pipeline.py              # 项目队列、阶段执行、发布目录清理
│   └── notify.py                # 飞书签名、卡片构造与发送
├── tests/                       # pytest 测试与共享 fixtures
├── plans/                       # 各项目的命令清单和运行目录
│   ├── web-frontend/
│   │   ├── commands/            # checkout/build/test/deploy 阶段脚本
│   │   ├── files/               # 可选的伴随配置文件
│   │   ├── src/                 # 运行时检出的源码（自动生成）
│   │   ├── releases/             # 运行时构建产物版本（自动生成）
│   │   ├── logs/                 # 运行时任务与阶段日志（自动生成）
│   │   └── current               # 当前发布版本链接（运行时生成）
│   └── local-demo/commands/      # 本地演示用阶段脚本
├── deploy/                      # 生产配置、systemd 与 Nginx 示例
├── config.toml                  # 本地开发配置；生产请使用 deploy 中的模板
├── requirements.txt             # Python 依赖
├── pytest.ini                   # pytest 配置
├── AGENTS.md                    # 本项目目录与协作规范
└── README.md                    # 项目介绍与使用说明
```

### 目录职责与维护规则

- `app/`：只放应用模块。路由、校验、流水线、通知、配置和数据模型分别维护在对应文件中。
- `tests/`：按被测模块组织测试，共享 fixture 放在 `conftest.py`。测试临时文件使用 pytest 的 `tmp_path`，不要写入项目目录。
- `plans/<项目>/commands/`：每个阶段一个 `<stage>.txt`，由流水线以 `bash -e` 执行。清单缺失时该阶段跳过。运行服务的账号应能读取清单，但不应能修改清单。
- `plans/<项目>/files/`：可选的静态伴随文件，部署脚本可将其复制到版本目录。
- `plans/<项目>/src/`、`releases/`、`logs/`、`current`：运行时状态和产物，不纳入版本控制。项目首次接入时可由运行服务创建。
- `doc/`：集中存放 Markdown 设计文档与配套 XMind 文件。
- `scripts/`：本地便捷脚本；`start.ps1` 创建虚拟环境、安装依赖并启动服务。
- `deploy/`：部署样例。实际密钥、证书和服务器专属配置不放在仓库。
- `config.toml`：当前是本地开发配置。不要把真实凭证写入并提交；生产配置以 `deploy/config.production.toml.example` 为起点，通过环境变量提供密钥。
- `.venv/`：本地 Python 虚拟环境，不纳入版本控制。

## 本地运行

Windows PowerShell 可使用一键启动脚本。脚本会在缺少虚拟环境时创建 `.venv`，安装依赖，然后启动服务：

```powershell
.\scripts\start.ps1
```

可指定监听地址和端口；依赖已安装时可跳过安装：

```powershell
.\scripts\start.ps1 -HostAddress 0.0.0.0 -Port 8300 -SkipInstall
```

若执行策略阻止脚本，可临时绕过：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start.ps1
```

也可以手动运行以下命令：

```powershell
py -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
.venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8300
```

健康检查：

```powershell
Invoke-RestMethod http://127.0.0.1:8300/health
```

默认本地配置在 `config.toml`。它使用开发凭证、关闭飞书通知并开启调试错误信息；不要将这些设置用于生产。可通过 `HOOK_CONFIG` 环境变量指定其他 TOML 文件：

```powershell
$env:HOOK_CONFIG = "D:\path\to\config.toml"
.venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8300
```

运行测试：

```powershell
.venv/Scripts/python.exe -m pytest tests
.venv/Scripts/python.exe -m compileall -q app tests
```

GitHub Actions 工作流位于 `.github/workflows/ci.yml`，在 push、pull request 和手动触发时运行测试与编译检查，并上传 `webhook-cicd-<commit>.zip` 部署归档（保留 14 天）。归档包含 `app/`、`plans/`、`deploy/`、`requirements.txt` 和 `README.md`，不包含本地开发凭证配置。

## 配置与项目接入

1. 在 TOML 中添加一项 `[[projects]]`，配置唯一的 `name`、平台、仓库、分支、凭证和 `plan_dir`。
2. 在该项目的 `plan_dir/commands/` 中创建所需阶段清单。默认阶段为 `checkout`、`build`、`test`、`deploy`；也可通过 `stages` 调整顺序。
3. 检查命令清单使用的环境变量及产物路径。流水线提供 `REPO`、`BRANCH`、`SHA`、`RELEASE_ID`、`SRC_DIR`、`RELEASES_DIR`、`RELEASE_DIR`、`CURRENT_LINK`、`PLAN_DIR`、`FILES_DIR`、`LOGS_DIR`、`STAGE`、`JOB_ID` 和 `GIT_URL`。
4. 在 Git 平台配置 webhook URL `https://<域名>/hook?token=<项目token>`，并配置平台签名密钥与 `X-Hook-Token` 第二凭证。

机密支持 `env:VARIABLE_NAME` 写法。启动时会检查必需环境变量；缺失时应用启动失败，以避免服务在无凭证状态下运行。

## HTTP 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| `POST` | `/hook?token=...` | 接收 webhook；校验成功后返回 `202` 和 `job_id` |
| `GET` | `/health` | 服务健康检查 |
| `GET` | `/status` | 查询队列与任务历史；通过 `X-Status-Token` 提供项目的状态凭证 |

ping 事件返回 `200`。无效请求在生产模式下统一返回 `404`。队列当前保存在内存中，进程重启会丢失尚未执行的任务。

## 生产部署提示

- 部署样例位于 `deploy/`；通过 HTTPS 反向代理公开 webhook。
- Nginx 应覆盖 `X-Real-IP`、限制请求体大小，并避免记录包含 token 的 `/hook` 查询参数。
- Webhook 服务使用低权限专用账号；命令清单由运维维护，服务账号只读。
- 机密放在环境变量或权限受限的 secrets 文件中，不要提交到仓库。
- 生产环境关闭 `debug`，配置好签名密钥、IP 白名单和飞书通知参数。
- 软链接切换和部署清单以 Linux 生产环境为目标；Windows 本地环境可能受软链接权限限制。
