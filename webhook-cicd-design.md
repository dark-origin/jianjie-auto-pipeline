# Webhook CI/CD 自动发布系统（Python 版）

## Webhook 接口与安全校验

- 唯一入口 POST /hook
  - token：定位对应项目 + 第一重鉴权
  - URL 只传 token，不带 repo / branch
  - repo / branch 从 payload 解析，与配置比对
  - 只处理 push 事件；ping 事件直接返回 200
  - 立即返回 202，后台执行
  - GET /health 健康检查
- 平台识别（按特有头顺序）
  - GitLab → Gitee → Gitea → GitHub
  - 请求头仅作线索，验签为准
- 分平台验签
  - GitHub：X-Hub-Signature-256（签 body）
  - Gitee：X-Gitee-Token + 时间戳（不签 body）
  - Gitea：X-Gitea-Signature（签 body）
  - GitLab：签名令牌 或 X-Gitlab-Token
- 通用安全规则
  - 先读原始 body 再验签
  - token 绑定唯一项目，防止越权部署
  - 幂等去重：GitHub/Gitea/GitLab 用 delivery id；Gitee 用 commit sha + 时间戳窗口
  - 恒定时间比较
  - 注入 shell 的变量只来自配置或格式校验后的字段（sha 仅限 hex）
- 入口校验与失败响应
  - IP 白名单：读 Nginx 覆盖的 X-Real-IP，禁止直接读 XFF
  - 双重凭证：URL token + 第二参数（session / 自定义 Header）
  - payload 的 repo / branch 与项目配置比对，ref 去掉 refs/heads/ 前缀
  - 任一项失败：统一返回 404，不暴露内部细节
  - 调试提示由配置开关控制，生产强制关闭

## 流水线执行（Python 编排）

- 按阶段执行：每阶段一份命令清单
  - 整份清单交给一个 bash -e 进程执行
  - 清单放在 plan_dir/commands/ 下，一个阶段一个文件
  - 每阶段单独捕获 stdout/stderr 与退出码，失败即停止
  - 阶段内共享 cd 和变量，阶段间隔离
  - 阶段内可直接换行写命令，不再需要 &&
- 任务队列（按项目分队列）
  - 每项目一个 asyncio.Queue，项目内串行
    - 项目间并行，互不阻塞
  - job_id + 状态：排队/运行/成功/失败
  - 超时控制与取消
- 四个固定阶段，顺序可配置：checkout → build → test → deploy
  - checkout：cd $SRC_DIR → git fetch + reset --hard（首次自动 clone）
  - build：npm run build / pip wheel
  - test：pytest
  - deploy：复制到版本目录 + 切软链接
  - 某阶段清单文件不存在则跳过（如没有测试）
- 失败处理
  - 任一阶段失败即中止，后续阶段不执行、不发布
  - 失败阶段发红色卡片，@ 负责人
  - logs/<job_id>/<阶段>.log，每阶段一个日志文件
- 前后端：命令写在各阶段同一清单
  - 前端、后端命令写在对应阶段的清单里
  - 取消 components 结构化配置
  - 并行：阶段内直接写 cmd1 & cmd2 & wait
  - RELEASE_ID 取 commit sha，同 commit 复用同一目录
  - deploy 清单最后一行统一切软链接
  - 任一组件失败即中止

## 飞书通知

- 自定义机器人 webhook
- 签名算法
  - 以 timestamp+换行+secret 为 key 对空串做 HMAC-SHA256
  - 结果 base64；秒级时间戳，1 小时内有效
- 每阶段结束发一张卡片：阶段名 + 成功/失败 + 末尾日志
- deploy 卡片附带整体耗时、RELEASE_ID
- 失败 @ 负责人
- 检查响应 code == 0；限流 100 次/分
- checkout 卡片即开始通知，全流程共 4 张
- 可选：test 清单让 pytest 输出 junitxml，卡片显示用例数
- 4 张卡片的日志规则
  - 只取日志末尾 50 行，完整日志路径写在卡片里
  - 单条消息上限 20KB，超出截断
  - 发送失败不阻塞流水线，错误记入本地日志

## Python 综合设计（参考开源）

- 框架选型
  - FastAPI：路由 + 校验 + 异步任务
  - uvicorn / gunicorn 部署
  - 标准库 http.server 也可，但异步队列需自己写
- 借鉴的开源设计
  - adnanh/webhook：hook 规则 + 执行命令的模型
  - fzf404/WebHook：GitHub/Gitee/Gitea/GitLab 多平台识别
  - jimuqu-devops：飞书卡片与 job 日志
  - woodpecker：阶段化 pipeline 语义
- 模块划分
  - app/main.py：路由入口
  - app/verify.py：四平台验签
  - app/pipeline.py：队列 + 按阶段执行
  - app/notify.py：飞书通知
  - config.toml + plans/<project>/commands/
- 不需要 UI，飞书卡片即界面
- 不引入 Jenkins（太重）

## 配置与运行

- 仓库配置（config.toml，含多个项目）
  - 每项目独立 src_dir / releases_dir / current_link
  - 每项目独立 token / repo / branch / 密钥 / IP 白名单
  - 密钥放独立 secrets 文件（600）或环境变量；config.toml 可入库
  - stages 有序列表，默认 [checkout, build, test, deploy]
  - 环境变量：REPO / BRANCH / RELEASE_ID / SRC_DIR / RELEASES_DIR / CURRENT_LINK / PLAN_DIR / STAGE
  - 项目数组 [[projects]]，每项一套完整配置
  - 每项 name + stages + plan_dir；三个路径可选，默认取项目目录下
  - 一个系统负责多个仓库的部署
  - 各项目配置互相隔离，token 决定用哪一套
  - 每项目 feishu_webhook / feishu_secret / owner_id
- 部署方式
  - systemd / Docker
  - Nginx/Caddy 反向代理 HTTPS
  - 专用低权限用户运行，只对 src/releases/current 可写
  - commands/ 目录权限 700，Web 进程不可写
  - Nginx 对 /hook 不记录 query string
  - Nginx client_max_body_size 5m
  - 私有仓库用只读 deploy key，权限 600
- 项目目录（一项目一目录）
  - 三个路径可选：默认取项目目录下，也可在项目项里改
  - plans/<project>/：commands、src、files、logs
  - files/：伴随配置文件，执行时复制到目标路径
  - logs/<job_id>/<阶段>.log，保留最近 N 个 job
  - src/：仓库代码检出目录，与 commands/ 同级
    - src_dir 默认 = plan_dir/src，项目配置可改
    - releases/：版本目录，每个版本一个子目录，只存构建产物
      - 不存源码，源码只有 src/ 一份
      - RELEASE_ID 取 commit sha，同一 commit 重复发布复用同一目录
      - 保留最近 N 个版本（默认 5），发布成功后自动删旧目录
      - current_link 正指向的版本不清理
      - 回滚 = 把 current_link 切回上一个版本目录
    - current_link 位置自由（Nginx 根目录 / 容器挂载点）
    - src、releases、logs 加入 .gitignore
    - 运行用户对 src/ 和 releases/ 需有写权限
  - commands/：checkout.txt / build.txt / test.txt / deploy.txt
  - 执行时注入 PLAN_DIR，命令引用 $PLAN_DIR/files/
  - 新增仓库：config.toml 加一项 + 建一个目录
  - 每项目独立 src / releases / current，避免路径冲突
  - Nginx 按项目分别指向各自的 current_link

