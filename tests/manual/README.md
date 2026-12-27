# 手动验证与迁移参考

本目录只存放人工真机验证脚本和待迁移参考。默认 `make test` 不收集这些脚本。

## 真机验证

先在运行脚本的 Python 环境中安装本包（在仓库根目录执行 `python -m pip install .`），再按下表显式配置专用企微测试群的 webhook 环境变量，只选择需要验证的脚本。不要使用生产群地址，也不要把真实 URL 写进源码或日志。缺少配置时脚本会在发送前退出。

| 脚本 | 用途 | 必填环境变量 |
| --- | --- | --- |
| `all_features.py` | 交互式验证文本、Markdown、分段、并发、多 webhook、频控和顺序 | `WECOM_TEST_WEBHOOK_URLS`：两个 URL，以英文逗号分隔 |
| `pagination.py` | 对照单段消息和多段文本、Markdown 的页码 | `WECOM_TEST_WEBHOOK_URL`：一个 URL |
| `real_webhook_pool.py` | 验证单地址/地址池混用、分段分配和高频发送；会发送大量消息 | `WECOM_TEST_WEBHOOK_URLS`：三个 URL，以英文逗号分隔 |

## 待迁移参考（不可直接运行）

以下脚本依赖历史 API 或打桩路径。配置环境变量不会修复兼容性，也不表示可以运行。迁移统一由 [#59](https://github.com/zlxlabs/wecom-notifier/issues/59) 跟踪。

| 脚本 | 用途与当前限制 |
| --- | --- |
| `content_moderation.py` | 审核策略示例；仍使用已移除的 `log_level` 构造参数。入口预留 `WECOM_TEST_WEBHOOK_URL` 护栏。 |
| `sensitive_logging.py` | 敏感消息日志示例；仍使用已移除的 `log_level` 构造参数。入口预留 `WECOM_TEST_WEBHOOK_URL` 护栏。 |
| `rate_limit_retry.py` | 服务端频控重试的离线参考；仍使用旧的 HTTP 打桩路径，只包含 `key=test` 占位，不需要真实 webhook 或环境变量。 |
