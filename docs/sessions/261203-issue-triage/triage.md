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


## 余项清零与最终收口（2026-12-03）
- **#15（CE-4 HTTP 传输层解耦与子进程超时回收）**：
  - **Consult 采纳与驳回**：采纳 `codex-astra`（`20261203-120628-codex-astra-09e2bb`）将 HTTP 传输解耦为短生命周期独立子进程 worker 并在 `notifier` 逐队列停机回收的根治方案；无驳回项。
  - **PR 与落地**：[PR #33](https://github.com/zlxlabs/wecom-notifier/pull/33)（`wcn-k4e`，head `efa7aef7de742b8e4aa6e4bb79e54ebd6ba3d90b`，`wcn-r33` 终审 `PASS` `230 passed` on Python 3.14.3 & 3.11.15，`gate` `47053978408` SUCCESS）合并，merge commit `92eeac96e1b07764f405b508b235c9a1d6b1897d`（本仓为 PyPI 库，无 `deploy.yml`）。`wcn-r33` 记录两项非阻断兼容性注记（缺失 `POSIX_SPAWN_CLOSEFROM` 时的 `close_fds=False` 及复用进程 `NETRC` 变更）。
  - **Issue 关闭**：`#15` 已带合并 SHA 证据关闭。
- **#10（10-B 留待用户确认）**：修改 `.github/workflows/publish.yml:184-196` 为 PyPI 上传后有界轮询，动及发布 workflow，已整理为单条确认问题报用户。
