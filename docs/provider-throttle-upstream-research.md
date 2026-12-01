# provider-throttle：上游社区调研与代码借鉴记录

调研日期：2026-11-30。调研对象：NousResearch/hermes-agent 上关于 429 限流/主动节流的
社区生态。结论：需求通用、生态活跃，但相关 PR 全部 OPEN 零合并。上游仓库许可证
**MIT**，允许带归属复制。调研原始 diff 归档于本机
`D:/lattice_install/customization/provider-throttle/upstream/`（含 4 个 PR 全量 diff）。

## 上游生态全景

| PR / Issue | 内容 | 状态 |
|---|---|---|
| [#58061](https://github.com/NousResearch/hermes-agent/issues/58061) | provider 级限流/节流 feature request | OPEN |
| [#14029](https://github.com/NousResearch/hermes-agent/pull/14029) | 限流插件：固定窗口限流器 + /ratelimit 命令 + 共享状态文件 | OPEN |
| [#147130](https://github.com/NousResearch/hermes-agent/pull/147130) | 429 挂入 auto-recovery ladder + 智谱中文 reset 解析 | OPEN |
| [#159603](https://github.com/NousResearch/hermes-agent/pull/159603) | Z.AI Coding Plan 1302 adaptive long backoff（错误码分类学） | OPEN |
| [#128816](https://github.com/NousResearch/hermes-agent/pull/128816) | Relay 层 per-provider max_in_flight + requests_per_minute 准入 | OPEN |
| [#140255](https://github.com/NousResearch/hermes-agent/issues/140255) / [#49031](https://github.com/NousResearch/hermes-agent/issues/49031) | 429 结束回合根 issue / 可配置 backoff | OPEN |

## 已整合的实现（agent/provider_throttle.py）

| 借鉴件 | 来源 | 落点 |
|---|---|---|
| 智谱中文绝对时间 reset 解析（`将在 YYYY-MM-DD HH:MM:SS 重置`，UTC+8） | PR #147130 `_ZH_ABSOLUTE_RESET_RE` | `_ZH_RESET_RE` + `_parse_reset_seconds` 第三数据源 |
| Z.AI 13xx 分类学：1308/1310/1313（配额/公平使用）→ 等待无用，快速失败 | PR #159603 `is_zai_coding_throttle_error` | `_ZAI_QUOTA_CODES` + `on_rate_limited` fail-fast |
| 1302/1305 无 Retry-After → 默认等待 20s→30s | PR #159603 | `_ZAI_WAIT_CODES` + `record_rate_limit(default_wait=...)` |
| 状态文件过期清理（过期一天读时删除） | PR #14029 `get_rate_limit_remaining` | `cooldown_remaining` 尾部 unlink |
| RPM 值归一化（非法/负→关，>3600→3600） | PR #14029 `_validate_rpm` | `_rpm_cap` |
| `format_remaining` 人话时长 | PR #14029 同名函数 | 新函数 + 等待消息/日志 |
| 超长 usage-window 不硬等（`HERMES_429_WINDOW_MAX`，0=关） | PR #147130 reach 哲学 | `on_rate_limited` window_max 检查 |

测试：`tests/agent/test_provider_throttle.py`（借鉴行为段 7 用例，全文件 16 用例）。

## 评估过但未搬的

| 件 | 来源 | 原因 |
|---|---|---|
| FixedWindowRateLimiter（内存固定窗口） | #14029 | 窗首放行整批突发，比我们的匀速 min-gap 更易触发 provider RPM |
| tracker_*.json 跨进程滑窗 | #14029 | 跨进程想法好但实现无锁、每请求读改写 JSON、多进程丢更新 |
| /ratelimit 插件壳 + config.json 运行时开关 | #14029 | 依赖插件命令基础设施；env 旋钮已覆盖 |
| pre_llm_call/post_llm_call hook 层 | #14029 | pre_llm_call 无法阻断模型调用（作者自注 only inject context）；直挂 retry 循环更可靠 |
| relay 层准入整体架构 | #128816 | 集成面太大（十余文件），等其合并后整体采用 |

## 对照结论

- 本实现与 #14029 趋同（`$HERMES_HOME/rate_limits/` 共享状态、原子写、429 前拦截）。
- #14029 的 "time.sleep() always outside the lock" 与我们 review 修的 P0-1 同坑同修。
- 我们独有、社区没有的：credential-endpoint enforcement（provider 锁定凭据端点，
  物理拦断误路由 400）。
- 退役计划：上游 #128816 / #147130 / #159603 合并后，本地 pacing/wait 切官方配置，
  保留 enforcement。

## 相关提交

- `f8a0030fa5` 全 provider 主动限速 + 429 等待续跑（泛化 nous_rate_guard）
- `4ed5985c34` 凭据端点强制
- `bb2229967d` 严格 review P0 修复 + 测试
- `e6bafc225c` 上游社区借鉴整合（本文件所述）
