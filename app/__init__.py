"""Webhook CI/CD 自动发布系统。

模块划分：

* :mod:`app.config`：多项目配置加载与校验。
* :mod:`app.models`：任务与阶段结果数据模型。
* :mod:`app.verify`：四平台识别、五步安全校验链、幂等去重。
* :mod:`app.pipeline`：按项目分队列的任务调度与阶段执行。
* :mod:`app.notify`：飞书自定义机器人通知。
* :mod:`app.main`：FastAPI 路由入口。
"""

__all__ = ["config", "models", "notify", "pipeline", "verify"]
