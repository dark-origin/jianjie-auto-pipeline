# Webhook CI/CD 自动发布系统 · 时序泳道图

下图用 Mermaid 绘制。大多数 Markdown 编辑器与 GitHub/GitLab 可直接渲染。

```mermaid
sequenceDiagram
    autonumber
    actor Dev as 开发者
    participant Git as Git 平台<br/>GitHub / Gitee / Gitea / GitLab
    participant Nginx as Nginx 反代
    participant Web as Webhook 接口<br/>main.py
    participant Verify as 安全校验<br/>verify.py
    participant Queue as 任务队列<br/>pipeline.py
    participant Exec as 阶段执行<br/>bash -e × 4
    participant Feishu as 飞书通知<br/>notify.py
    participant FS as 发布目录<br/>plans/项目

    Dev->>Git: push master / main
    Git->>Nginx: POST /hook?token=xxx
    Note over Git,Nginx: 事件头 X-GitHub-Event / X-Gitee-Event / X-Gitea-Event / X-Gitlab-Event

    Nginx->>Web: HTTPS 终结 + X-Real-IP + 原始 body
    Note over Nginx: body 不改写；/hook 不记 query；body ≤ 5MB

    Web->>Verify: 原始字节 + 全部请求头
    Note over Verify: 校验链<br/>1 IP 白名单（X-Real-IP / CIDR）<br/>2 token 定位项目<br/>3 第二凭证 X-Hook-Token<br/>4 repo / branch 比对（去 refs/heads/）<br/>5 平台验签

    alt 任一步校验失败
        Verify-->>Git: 404，不暴露内部细节
    else ping 事件
        Verify-->>Git: 200
    else 重复 delivery
        Verify-->>Git: 202，忽略
    else 校验通过
        Verify->>Queue: 入队 job_id（按项目分队列）
        Verify-->>Git: 202，立即返回
        Queue->>Exec: 项目内串行取出任务

        rect rgb(225, 245, 238)
            Note over Exec: 阶段 1 checkout.txt
            Exec->>FS: cd $SRC_DIR → fetch → reset --hard
            Note over FS: 源码写入 src/；首次自动 clone
            Exec->>Feishu: 卡片 1 拉取结果 + 日志
        end

        rect rgb(225, 245, 238)
            Note over Exec: 阶段 2 build.txt
            Exec->>Exec: npm run build / pip wheel
            Exec->>FS: 产物写入 releases/提交哈希/
            Exec->>Feishu: 卡片 2 构建结果 + 日志
        end

        rect rgb(225, 245, 238)
            Note over Exec: 阶段 3 test.txt
            Exec->>Exec: pytest
            Exec->>FS: 日志写入 logs/任务ID/test.log
            Exec->>Feishu: 卡片 3 测试结果 + 日志
        end

        rect rgb(225, 245, 238)
            Note over Exec: 阶段 4 deploy.txt
            Exec->>FS: 最后一行 ln -sfn 切换 current_link
            Exec->>Feishu: 卡片 4 发布结果 + 整体耗时
        end

        alt 任一阶段失败
            Exec->>FS: 当前阶段日志落盘
            Exec->>Feishu: 红卡 @负责人
            Note over Exec,FS: 停止后续阶段；current_link 不动
        else 全部成功
            Exec->>FS: 清理旧版本，保留最近 5 个
            Note over FS: 回滚 = 把 current_link 切回上一个版本目录
        end
    end
```

## 节点逻辑详解

### 1. 开发者

- 开发者把代码 push 到 master 或 main。
- 分支名由项目配置决定。请求参数不能指定分支。
- Git 平台收到 push 后生成事件。

### 2. Git 平台

- Git 平台向 `/hook` 发送 POST 请求。
- 事件类型头包括 `X-GitHub-Event`、`X-Gitee-Event`、`X-Gitea-Event`、`X-Gitlab-Event`。
- 签名字段包括 `X-Hub-Signature-256`、`X-Gitee-Token`、`X-Gitea-Signature`、`webhook-signature`、`X-Gitlab-Token`。
- 首次配置时，平台发送 `ping` 事件。系统对该事件返回 200。
- 平台不等待部署完成。系统在 10 秒内返回响应。

### 3. Nginx 反代

- Nginx 终止 HTTPS，并把请求转发到本机服务端口。
- Nginx 用 `proxy_set_header X-Real-IP $remote_addr` 写入真实 IP。Nginx 禁止透传客户端自带的 `X-Forwarded-For`。
- Nginx 原样转发 body。代理层不改写、不压缩请求体。
- Nginx 对 `/hook` 关闭 query string 日志记录。
- Nginx 用 `client_max_body_size 5m` 限制请求体大小。
- 反代配置错误会让 IP 白名单失效。

### 4. Webhook 接口（main.py）

- 接口只暴露 `POST /hook` 和 `GET /health`。
- 接口读取原始 body 字节，并把字节交给安全校验模块。
- 接口不解析部署参数。仓库和分支都来自配置。
- 校验通过后，接口生成 `job_id`，并把任务投递给项目队列。
- 接口返回 `202` 和 `job_id`，后台继续执行任务。
- 接口把异常统一转为 `404`，不回传堆栈信息。

### 5. 安全校验（verify.py）

校验模块按顺序执行五步。任一步失败，模块立即返回失败，后续步骤不再执行。

1. **IP 白名单**：模块读取 Nginx 写入的 `X-Real-IP`，再用项目的 CIDR 列表匹配。地址不在列表内，模块返回失败。
2. **token 定位项目**：模块用 URL 中的 token 查 `config.toml`。token 必须唯一对应一个项目。查不到项目，模块返回失败。
3. **第二凭证**：模块读取自定义请求头 `X-Hook-Token`，并与项目配置的独立密钥比对。这个密钥由你自己设置，与平台签名无关。凭证不符，模块返回失败。
4. **repo / branch 比对**：模块从 payload 解析仓库标识和 `ref`。模块去掉 `refs/heads/` 前缀，再与项目配置比对。两者不一致，模块返回失败。
5. **平台验签**：模块按项目的 `platform` 字段选择算法。模块对原始 body 做校验。
   - GitHub：模块校验带 `sha256=` 前缀的 HMAC 十六进制值。
   - Gitee：模块校验 `timestamp + 换行 + secret` 的 HMAC 结果。Gitee 签名不覆盖 body。
   - Gitea：模块校验无前缀的 HMAC 十六进制值。
   - GitLab：模块校验签名令牌或明文 `X-Gitlab-Token`。
   - 模块用恒定时间比较结果。

- `ping` 事件直接返回 200。
- 系统用 delivery id 去重。Gitee 没有 delivery id，系统改用 commit sha 加时间戳窗口。

### 6. 任务队列（pipeline.py）

- 系统为每个项目建一个 `asyncio.Queue`。
- 同一项目的任务按顺序执行。不同项目的任务并行执行。
- 任务记录 `job_id`、项目名、commit sha、状态和创建时间。
- 任务状态依次经历排队、运行、成功或失败。
- 入队前，系统检查同 commit 是否已经排队或运行。重复任务会被丢弃。
- worker 设置超时时间。超时后，系统取消任务并记录失败。
- 队列保存在内存里。进程重启会丢失排队任务。需要持久化时，系统可换成 SQLite 任务表。

### 7. 阶段执行（pipeline.py）

- 系统按 `stages` 顺序读取阶段清单。
- 清单文件不存在时，系统跳过该阶段。
- 系统给每个阶段启动一个 `bash -e` 进程。进程工作目录设为 `plan_dir`。
- 系统把 stdout 和 stderr 追加到 `logs/任务ID/阶段.log`。
- 退出码为 0 时，系统进入下一阶段。退出码非 0 时，系统停止后续阶段。
- 阶段内部共享 `cd` 和变量。阶段之间互不影响。

| 阶段 | 清单 | 主要逻辑 | 产物 |
|---|---|---|---|
| checkout | `checkout.txt` | `src/` 为空时执行 clone；非空时执行 fetch 和 reset --hard | 源码进入 `src/` |
| build | `build.txt` | 在 `src/` 下执行构建命令 | 产物进入 `releases/提交哈希/` |
| test | `test.txt` | 执行 pytest，按退出码判定结果 | 日志进入 `logs/任务ID/` |
| deploy | `deploy.txt` | 复制伴随文件，最后一行执行 `ln -sfn` | `current_link` 指向新版本 |

### 8. 飞书通知（notify.py）

- 系统从项目配置读取 `feishu_webhook` 和 `feishu_secret`。
- 系统用秒级时间戳拼接 secret 生成签名，并把签名放进请求体。
- 每阶段结束时，系统发送一张卡片。卡片包含阶段名、结果、耗时、日志末尾 50 行、日志路径和版本号。
- 失败的卡片标红，并 @ `owner_id` 对应的负责人。
- 系统检查响应的 `code` 字段。HTTP 200 不代表发送成功。
- 飞书限制每分钟 100 条、每秒 5 条，单条消息不超过 20KB。
- 发送失败时，系统只写本地日志，不中断流水线。

### 9. 发布目录（项目目录）

- `src/` 保存唯一的源码副本。每次发布覆盖这个目录。
- `releases/` 保存构建产物。每个版本一个子目录，目录名取 commit 短哈希。
- 同一个 commit 重复推送时，系统复用已有目录。
- `current_link` 是指向 `releases/` 子目录的软链接。Nginx 的 root 指向 `current_link`。
- `ln -sfn` 是原子操作。切换过程中不存在半成品状态。
- 系统保留最近 5 个版本，并跳过 `current_link` 正指向的版本。
- 回滚时，系统把 `current_link` 切回上一个版本目录。
- 运行用户对 `src/` 和 `releases/` 拥有写权限，对 `commands/` 只有读权限。
- `src/`、`releases/`、`logs/` 不纳入版本控制。

## 关键约定

```text
plans/<项目>/
├── commands/
│   ├── checkout.txt
│   ├── build.txt
│   ├── test.txt
│   └── deploy.txt
├── src/
├── releases/
├── files/
└── logs/<job_id>/<阶段>.log
```

- 阶段顺序由项目配置 `stages` 决定，清单文件缺失即跳过。
- 注入环境变量：`REPO` / `BRANCH` / `RELEASE_ID` / `SRC_DIR` / `RELEASES_DIR` / `CURRENT_LINK` / `PLAN_DIR` / `STAGE`。
- 飞书卡片只带日志末尾 50 行，完整路径写在卡片内，单条消息不超过 20KB。
- 版本号取 commit sha，同 commit 重复推送复用同一目录。
