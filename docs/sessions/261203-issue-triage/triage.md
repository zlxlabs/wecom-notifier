# 2026-12-03 缺陷分诊与收口记录（zlxlabs/wecom-notifier）

- **风险等级**：`internal`（无 `.github/workflows/deploy.yml`，PyPI/手动发布）
- **基线范围**：全部 open `bug` / `type:bug` / `类型:缺陷` issue（`#10`、`#15`、`#16`；`#21` 为 `enhancement` 非缺陷单）

## 一、全量缺陷核实与处置结果

| Issue | 标题摘要 | 根因分组 | 处置与合入结果 |
|---|---|---|---|
| `#16` | 分段重试未排除已失败 Webhook、Notifier 隔离与池覆盖不足 | 调度/测试契约 | **已修复并关闭**（PR #26 已合入 `255db37226877cc4f0330731a9bf32ab53b6edaf`；PR #27 已合入 `432fdb74adfa4309060873d35ab3c48d8f54c26d`） |
| `#15` | 形式化验证：并发建孤儿 worker / stop_all 丢队 / send 后阻塞 / DNS 挂起 | Worker 生命周期与发送超时 | P1（CE-1/2/3/5）已通过 PR #24 合入（`b4396242d0eed7f20d09f0010710c6087ca3751d`）；**剩余 P2 `CE-4`**（`wecom_notifier/platforms/wecom/sender.py:192-197` `requests.post(timeout=...)` 不覆盖 `socket.getaddrinfo` DNS 挂起）待后续单卡收敛 |
| `#10` | 发布后版本 JSON 返回 404 导致校验失败（`10-B`） | 发布验收（`.github/workflows/publish.yml`） | 用户已裁决改为「有界轮询等待」，因涉及 `.github/workflows/publish.yml` 验证根，按纪律记入 `待用户批准` |

## 二、打回明细

| 轮次 | PR / 卡 | 审查结论 | 打回原因与修正方向 |
|---|---|---|---|
| 1 | PR #25 | 关闭打回 | 分段重试排除失败 URL 边界未闭合 → 关闭并重做为 PR #26（已合入 `255db3722687`）+ PR #27（`wcn-r27` PASS，已合入 `432fdb74adfa`） |

## 三、待用户批准

| 事项 | 目标路径 / 范围 | 说明与建议动作 |
|---|---|---|
| `#10-B` 发布后有界轮询等待 | `.github/workflows/publish.yml:184-196` | 按既定裁决将单次 GET 404 失败改为限定时长内轮询确认包可见、超时报错（动 workflow 验证根需用户确认派卡） |
| `#15-CE-4` DNS 解析超时边界（P2） | `wecom_notifier/platforms/wecom/sender.py:192-197` | 外部 DNS 挂起时 `requests.post(timeout=...)` 不生效导致队列阻塞，建议下一轮单卡收敛或文档声明 |

## 四、流程摩擦记录

- `#16` 在 PR #26 与 PR #27 合入后全部子项落地并关闭；`#10-B` 因涉及 `.github/workflows/publish.yml` 验证根未在本轮夜间直接修改工作流文件。
