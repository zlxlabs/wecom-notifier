risk-tier: personal

本仓是 Python 通知组件库，默认测试入口为 `make test`；该命令创建 `.venv`、安装依赖并运行 `tests`。

- `wecom_notifier/core/` 放共享协议、分段、审核和资源池；`platforms/wecom/` 与 `platforms/feishu/` 分别实现平台发送与通知。
- 包根同名模块提供兼容导出；修改公开接口时检查旧导入路径和 `tests/test_backward_compatibility.py`。
- `examples/` 提供调用示例，`README.md` 与 `USAGE_GUIDE.md` 记录使用方式；行为变更应同步核对文档和测试。
- 不要提交真实 webhook、凭据或部署信息；网络响应、重试与停机行为应使用确定性测试验证。
