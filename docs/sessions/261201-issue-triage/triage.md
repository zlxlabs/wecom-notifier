# wecom-notifier 缺陷分诊（2026-12-01，小仓合集 4）

- 风险等级：personal（P1 红线：数据丢失、静默出错、崩溃）
- 部署：PyPI 库，无自动部署；合并全绿即可，发版（打 tag / 上传 PyPI）须用户批准
- 基线：`d09f17acedf22729e9947be49329115aa1622ce9`
- 范围：open 且带 `bug` 标签的 issue：#10 #13 #14 #15 #16 #17（#13 #14 原无标签，核实为缺陷后已补）
- 核实：只读卡 `dlg-20261201-063930-f69df0`（cursor-pi），报告存于派发目录 `20261201-063936-big-cursor-pi-wecom-notifier/report.md`

## 1. 逐条核实结论

| issue | 子条目 | 判定 | 根因组 |
|---|---|---|---|
| #10 | 10-A 0.3.2 版本 JSON 404 | 不成立：现 GET 返回 200，文件哈希与 issue 记载一致 | — |
| #10 | 10-B 上传后单次 GET 校验，404 即失败 | 仍成立（`.github/workflows/publish.yml:184-196`） | 发布判据 |
| #13 | 分页页码位数变化致页数 9↔15 振荡，worker 死循环 | 仍成立（`core/segmenter.py:76-98`，3789 字节链接×8 复现） | 分段器 |
| #14 | 重叠敏感词按旧坐标替换，删掉未命中正文仍标成功 | 仍成立（`moderation/strategies.py:90-98`） | 审核坐标 |
| #15 | 15-1 并发首发同一 webhook 无锁建出孤儿 worker | 仍成立（`platforms/wecom/notifier.py:288-310`） | worker 生命周期 |
| #15 | 15-1b 多份限流器、分段交错 | 不成立：限流器按 URL 复用，未复现交错 | — |
| #15 | 15-2 stop_all 丢弃未取队列，SendResult 永远 pending | 仍成立（`manager.py:98-101,301-307`） | worker 生命周期 |
| #15 | 15-3 stop_all 后 send 仍入队，wait 永不返回 | 仍成立（`manager.py:75-87`） | worker 生命周期 |
| #15 | 15-4 一次 post 挂起则队列停摆 | 仍成立（`sender.py:191-194`） | worker 生命周期 |
| #16 | D1 第二个实例劫持第一个的敏感审计日志 | 仍成立（`moderation/sensitive_logger.py:45-66`） | 身份欠定 |
| #16 | D2 词库缓存固定文件名，下载失败读到别的 URL 的词 | 仍成立（`moderation/word_loader.py:32,160-167`） | 身份欠定 |
| #16 | D3 重试排除集用整条消息用过的 URL，留半条消息 | 仍成立（`core/pool_base.py:184-226,396-399`） | 池重试 |
| #16 | D4 审核后重组时闭围栏与下一页开围栏粘行 | 仍成立（`core/segmenter.py:215-250`） | 分段器 |
| #16 | D5 在 lower() 副本取下标切原文，U+0130 错位 | 仍成立（`moderation/filter.py:97-107`） | 审核坐标 |
| #16 | S1-S4 外仓手工脚本、无断言伪测试、弱断言池测试、assert 被 except 吞 | 仍成立 | 测试减法 |
| #16 | G1-G5 对应 D1-D5 的测试缺口 | 仍成立，随各修复卡交付 | — |
| #17 | HTTP 非 2xx 但 errcode=0 判成功（飞书 sender 同根） | 仍成立，**已修：PR #18** | 成功判据 |

## 2. 根因组与根治层

- **成功判据**（#17）：成功只看业务码不看 HTTP 状态。根治：两个 sender 在解析 JSON 前判 2xx。只修企微会漏飞书。
- **分段器**（#13、#16 D4）：页数不动点循环不保证终止；重组把页界当可无缝拼接。根治：页数迭代必然终止（单调或按最坏位数预留），重组保留页界。只加迭代上限会把死循环变成「随机失败」。
- **审核坐标**（#14、#16 D5，两家顾问均建议合并）：在派生/已变更的字符串上取坐标再用到原文。根治：在原文上取忽略大小写的匹配区间，合并重叠区间，从左到右一次重建。分开修会让两处坐标契约继续分叉。
- **worker 生命周期**（#15-1/2/3 同根，#15-4 单列）：worker 注册表与停止状态没有同一把锁保护；停止只是线程事件，未终结已接结果。根治：原子地查找或创建；停止时先拒新、再把所有 pending 结果终结为失败。#15-4 按设计单 worker 顺序发送，真问题是发送超时可被放空，收紧为不可放空的上限即可。
- **身份欠定**（#16 D1/D2）：固定名 logger、固定名缓存文件，值依赖的维度（实例、词表来源）不在键里。根治：键由全部输入维度派生。
- **池重试**（#16 D3）：排除集语义混用。根治：当前页重试只排除本页失败过的 URL。
- **发布判据**（#10-B）：见第 4 节待定。
- **测试减法**（#16 S1-S4）：只删或改写为真实断言，不新增框架。

## 3. 双顾问意见（Codex astra / CC fable5，跨 8 仓共一次咨询）

| 意见 | 来源 | 采纳 | 理由 |
|---|---|---|---|
| #14 与 #16 D5 合并为一张卡 | 两家 | 采纳 | 同一坐标契约，分开修互相覆盖 |
| #15-1 与 #15-2/3 同根合卡；#15-4 重新定性为超时问题 | fable | 采纳 | 注册表与生命周期需同一把锁；不改多 worker |
| 分段器卡须用原振荡样例证明终止，单加迭代上限不能过验收 | codex | 采纳 | 写入卡面行为验收 |
| #10-B 删除上传后 GET 校验 | fable | 暂缓 | 动 workflow（验证根）且属发布语义，列为待用户决定 |
| 复现测试随修复卡交付，测试减法只接剩余文件 | codex | 采纳 | 同一测试文件只归一张卡 |

## 4. 分批计划

| 批 | 卡 | 覆盖 | 文件 | 依赖 | 验收判据 |
|---|---|---|---|---|---|
| 已在途 | wcn-k1 HTTP 状态 | #17 | `platforms/wecom/sender.py`、`platforms/feishu/sender.py`、`tests/test_sender_http_status.py` | 无 | 503+业务码 0 判失败且带状态码；2xx 行为不变 → PR #18 |
| 2 | wcn-k2 分段器 | #13、#16 D4/G4 | `core/segmenter.py`、新测试文件 | 无 | 3789 字节×8 链接样例有界返回、页长合规；审核后重组围栏各占一行 |
| 2 | wcn-k3 审核坐标 | #14、#16 D5/G5 | `moderation/filter.py`、`moderation/strategies.py`、新测试文件 | 无 | 重叠词不删未命中后缀；U+0130 场景替换落在正确切片 |
| 3 | wcn-k4 worker 生命周期 | #15-1/2/3/4 | `platforms/wecom/notifier.py`、`platforms/wecom/manager.py`、`core/pool_base.py` 的 stop/enqueue 段 | sender 超时若需改 `sender.py`，依赖 wcn-k1 合并 | 16 线程首发只建 1 个 worker；stop 后所有已返回结果有限时间内终结为失败 |
| 3 | wcn-k5 审计日志与词库缓存 | #16 D1/D2/G1/G2 | `moderation/sensitive_logger.py`、`moderation/word_loader.py` | 无 | 两实例各写各的审计文件；换 URL 下载失败不得到旧来源词表 |
| 4 | wcn-k6 池重试排除集 | #16 D3/G3 | `core/pool_base.py` 的 `_retry_segment` 段 | 与 wcn-k4 同文件，串行在其后 | 第二页被 A 拒时仍可用 B 重发 |
| 5 | wcn-k7 测试减法 | #16 S1-S4 | `tests/manual/wechat_real.py`、`tests/test_multi_instance.py`、`tests/test_webhook_pool.py`、`tests/manual/real_webhook_pool.py` | 在 k4/k6 之后（S2/S3 改写依赖其生产行为） | 无无断言 test_ 函数；删除外仓依赖脚本 |

合集在途实现卡上限：冲线期（至 12-02 07:30）4 张，之后 2 张；本仓卡与其他 7 仓共享。

## 5. 待用户决定

- **已合入、关单与用户裁决（2026-12-02）**：
  - **PR #22（`wcn-k3`，修复 `#14` 与 `#16 D5/G5`）**：合入 `cd71118aeff321ac93816a7565418761881ed4b8`，`#14` 已关闭。
  - **PR #23（`wcn-k5/k5b/k5c`，修复 `#16 D1/D2/G1/G2`）**：合入 `6b8672b5f3ac6a0e104d68ab012331d20a11ceb1`（`SensitiveMessageLogger` 按 `os.path.realpath` 规范化路径共享 `RotatingFileHandler`、异路径隔离、复用参数对齐；`SensitiveWordLoader` 按来源 URL 集合 SHA-256 派生缓存文件名）。
  - **PR #24（`wcn-k4/k4b/k4c/k4d`，修复 P1 `#15` CE-1/2/3/5）**：合入 `b4396242d0eed7f20d09f0010710c6087ca3751d`（`gate` run `46808389316` 绿；原生 `codex` 终审 `wcn-r24e` 判 `#24 可合并`，211 passed）。覆盖并发首发互斥、停机排空与 5s 超时失败终态冻结、停机后即时拒收、分段/重试/配额等待/同步 DEBUG sink 阻塞跨停机超时后均不再发出新 POST。
  - **#10-B（已裁决）**：用户裁决改为「有界等待（限定时长内轮询确认包可见，超时报错）」，已记入 `#10` 评论待后续卡实施（需动 `.github/workflows/publish.yml`）。
  - **P2/P3 改进项汇总**：已建 `zlxlabs/wecom-notifier#21`（`enhancement`）。
- **剩余排期（非本批 P1）**：
  - `#15` 第 4 条 P2（CE-4 外部网络/DNS 挂起）、`#16 D3/G3` 与 `S1-S4`、`#10-B`（按已裁决有界等待实施）、`wcn-r24e` 记入的 P2（`__getattr__` 透明代理替换内部 `notifier.sender` 时不经类型探测 `abort_scope`）。

## 6. 打回明细

| 卡号 | PR | 轮次 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|
| wcn-k1 | #18 | 1 | Codex 终审 | 机械：测试 | 9 个 2xx 兼容参数在 base 上本应通过，未按格式声明红验不适用，验收预检判红；另 P3 CHANGELOG 措辞过宽 | resume（codex-pi-sol） |
| wcn-k5 | #23 | 1 | 原生 codex 终审（`wcn-r23`） | P1 轮转丢数据 + P2 | 两审核器共用日志路径时各自 `RotatingFileHandler` 轮转删备份丢记录；私有 Logger 未注册跳过 `logging.disable()` | 新续修卡 `wcn-k5b`（codex-pi-sol） |
| wcn-k5b | #23 | 2 | 原生 codex 终审（`wcn-r23b`） | P1 软链接 + P2 | `os.path.abspath` 未解析目录软链接仍派生双 handler；复用时 `get_log_file_info()` 未对齐生效轮转参数 | 新续修卡 `wcn-k5c`（codex-pi-sol） |
| wcn-k4 | #24 | 1 | 原生 codex 终审（`wcn-r24`） | P1 超时后出站与字段改写 | 停机 5s 超时报告失败后仍发第 2 段 POST，且池 `used_webhooks`/`segment_count` 绕开终态锁被迟到响应改写 | 新续修卡 `wcn-k4b`（codex-pi-sol） |
| wcn-k4b | #24 | 2 | 原生 codex 终审（`wcn-r24b`） | P1 超时后重试与 `@all` | `sender.py` 内部重试循环与 `pool.py` `@all` 配额等待后未查终态，停机超时后仍可发出新 POST | 新续修卡 `wcn-k4c`（grok-pi） |
| wcn-k4c | #24 | 3 | 原生 codex 终审（`wcn-r24c`） | P1 同步日志阻塞窗口 + P2 | `Sender._send_request` 中止检查早于同步 `logger.debug`，同步 DEBUG sink 阻塞跨停机超时后仍发新 POST；`Mock()` 实例探测 `abort_scope` 报 `TypeError` | 新续修卡 `wcn-k4d`（glm-pi）→ `wcn-r24e` 通过合入 `b4396242` |

## 7. 流程摩擦记录

- 本仓多个核心源码文件为 CRLF（`filter.py`/`strategies.py`/`sensitive_logger.py`/`word_loader.py`/`notifier.py`/`manager.py`/`pool_base.py`），需在 `.gitattributes` 为改到的文件追加 `whitespace=cr-at-eol` 保持原换行风格过 `git diff --check`。
- 审只读审查卡若复用实现卡的 `Mechanism-Id` 会触发 `MECHANISM-STREAK-BLOCKED` 计数，已改为只读审查卡统一使用 `<id>-review` 后缀。
- PR #23 合并收尾时 `agent-config` 远端 `ledger/20261202-49cd2e58` 发生并发推进导致 `autorecord` 告警（合并本身成功 `6b8672b5`），留 `merge_ledger_reconcile` 补账。
- 跨仓返修摩擦已提上游 lesson `zlxlabs/agent-config#8765`。
