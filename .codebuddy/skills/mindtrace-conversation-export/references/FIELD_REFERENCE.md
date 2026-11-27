# MindTrace 对话记录导出格式 · 字段说明

本文说明 `mindtrace-conversation-export` skill 产出的 JSON 中**每一个字段**的含义、类型、取值、来源、缺失语义与评估用途。目标是让读者在不了解系统实现的情况下，也能独立读懂任意一条记录并据此评估 agent 效果。

---

## 1. 格式总览

```json
[
  [ {...}, {...} ],
  [ {...} ]
]
```

| 层级 | 含义 | 约束 |
|---|---|---|
| 顶层数组 | 一次导出包含的全部会话 | 按 `session.started_at` 升序 |
| 内层数组 | **一次从开始到结束的完整对话过程** | 按 `message.id` 升序；筛选默认以会话为单位，保证完整 |
| 数组内字典 | **一条发言或一条回复** | 恰好 15 个顶层字段；`role` 为 `user` 或 `agent` |

约定：

- 时间统一为 `YYYY-MM-DDTHH:MM:SS`（服务器本地时间，UTC+8），不带时区后缀。
- 缺失值一律 `null`，不以空字符串、0、空数组冒充；`[]` 只表示「确实为空列表」。
- `role` 中存储层的 `assistant` 映射为 `agent`；`user` 保持不变。
- 所有内容均为系统已产生的记录，**不含人工标注、人工打分、人工结论或结局指标**。

参考规模：22 会话 / 262 消息约 514 KB；字段全集 48 个键（15 个顶层 + 33 个嵌套键）。

---

## 2. 数据来源与字段血缘

导出为纯只读操作，不写库、不调 LLM、不新增埋点。

| 来源 | 内容 | 供给的字段 |
|---|---|---|
| `data/mindtrace.db`（`mode=ro`，含 WAL） | `session`、`message`、`audit_trace`、`app_user`、`auth_token`、`risk_flag`、`fy_record` | 全部基础字段、`session_id/user_id/message_id`、`username`、`meta`、`audit_risk_level`、部分风险证据、`school`、`cbt_stage` |
| `data/traces/agent-*.jsonl` | `turn.start`、`risk.channel`、`risk.final`、`emotion.fused`、`graph.transition`、`fy.node`、`fy.output`、`turn.end` | `turn_index`、`judgment.*`、`engine.path/fy_executed/graph/node*/action`、`outcome.latency_ms/reply_len/degraded` |
| `data/checkpoints.sqlite`（含 WAL，LangGraph 状态） | 每轮最终状态快照 | `agent_state` 派生字段：`node`、`prev_node`、`node_reason`、`pack`、`crisis`、`interrupt_reason`、`generated_reply`、`source.sim` 标记恢复 |

关键 join 口径：

1. `audit_trace.id` 与 `message.id` 一一对应；`node=context` 对应 `user`、`node=turn` 对应 `agent`。
2. 轨迹事件按 `session_id` + `turn` 分组；用户轮次由 `turn.start` 定位，agent 消息归属其之前最近的用户轮次。
3. `username` 由 `auth.py` 的规则 `user_id = "u_" + username` 反查 `app_user` / `auth_token` 得到。
4. `risk_flag` 到轮次按秒级时间戳近似归属；原始行未进入精简格式。

> 为何必须用只读连接：主库文件很小，近期写入都在 `mindtrace.db-wal`；直接复制 `.db` 会丢失最近的对话。

---

## 3. 顶层字段总表

| # | 字段 | 类型 | 一句话含义 |
|---|---|---|---|
| 1 | `time` | string | 该条消息写入时间 |
| 2 | `role` | string | 发言方：`user` / `agent` |
| 3 | `username` | string | 账号名（不含 `u_` 前缀） |
| 4 | `risk` | string | 消息记录上的风险等级 |
| 5 | `emotion` | string | 消息记录上的情绪标签 |
| 6 | `content` | string | 对话正文原文 |
| 7 | `meta` | object | 消息原始元信息 |
| 8 | `session_id` | string | 所属会话 ID |
| 9 | `user_id` | string | 所属用户 ID |
| 10 | `message_id` | integer | 消息主键 |
| 11 | `turn_index` | integer | 所属轮次序号 |
| 12 | `source` | object | 对话来源与模拟参数 |
| 13 | `judgment` | object | 系统对这一轮的评判结果 |
| 14 | `engine` | object | agent 内部状态与执行链路 |
| 15 | `outcome` | object | 这一轮的产出结果与落库情况 |

---

## 4. 逐字段详解

### 4.1 基础字段（1–6）

| 字段 | 类型 | 含义 | 取值 / 示例 | 来源 | 缺失时 | 评估用途 |
|---|---|---|---|---|---|---|
| `time` | string | 消息写入时间 | `"2026-11-27T23:07:56"` | `message.ts` | 不会缺失 | 还原对话顺序、计算回复间隔 |
| `role` | string | 谁在说话 | `user`（用户 / 模拟病人）、`agent`（陪伴 / 诊断 Agent） | `message.role`，`assistant`→`agent` | 不会缺失 | 区分输入与输出 |
| `username` | string | 账号名 | `"test_1"`、`"sim_fy_20261127"` | `app_user` / `auth_token` 反查 | 未知账号时回退为去掉 `u_` 前缀的 `user_id` | 区分真人、测试账号、演示账号 |
| `risk` | string | **该条消息上记录**的风险等级 | `none` / `low` / `moderate` / `high` | `message.risk_level` | 不缺失 | 与 `judgment.risk_level` 对照，检查落库一致性 |
| `emotion` | string | **该条消息上记录**的情绪标签 | `"焦虑"`、`"平静"`；agent 回复常为空串 | `message.emotion` | agent 消息通常为 `""` | 快速浏览；精确数值看 `judgment.emotion` |
| `content` | string | 对话正文，完整不截断 | 用户原话或 agent 回复全文 | `message.content` | 不缺失 | 人工评估的主要对象 |

> `risk` / `emotion` 是「消息上贴的标签」，`judgment` 是「系统当时算出的判定」。两者口径不同、可能不一致，不要混用。

### 4.2 定位字段（7–10）

| 字段 | 类型 | 含义 | 取值 / 示例 | 来源 | 评估用途 |
|---|---|---|---|---|---|
| `meta` | object | 消息原始元信息，已由 JSON 字符串解析为字典 | 用户消息：`{"intensity": 5, "themes": ["工作"]}`；agent 消息：`{"crisis": false, "stage": "none"}` | `message.meta` | 查看情绪强度、主题、CBT 阶段等原始附带信息；无法解析时包成 `{"_raw": "..."}` |
| `session_id` | string | 会话 ID | `"ses_32305a2d08cb"` | `session.id` | 划分对话边界、跨文件回查 |
| `user_id` | string | 用户 ID | `"u_test_1"` | `session.user_id` | 按用户筛选、识别测试账号 |
| `message_id` | integer | 消息主键，全库唯一 | `239` | `message.id` | 精确定位、与 `audit_trace` 回查 |

### 4.3 `turn_index`

| 属性 | 说明 |
|---|---|
| 类型 | integer，1 起 |
| 含义 | 该消息所属的「一轮」：一条用户发言 + 其对应的 agent 回复共用同一个值 |
| 来源 | 会话内用户消息序号；`turn.start` 轨迹用于把消息与轨迹轮次对齐 |
| 为 `null` 时 | 会话开头出现 agent 消息且之前没有用户消息（极少见） |
| 评估用途 | 按轮次观察风险变化、节点迁移、回复策略演进；把 `judgment` / `engine` / `outcome` 归到同一轮 |

> 同一轮的 `user` 与 `agent` 消息共享相同的 `judgment`、`engine`、`outcome`（它们是轮次级信息），这是刻意的重复，便于单条消息独立阅读。

### 4.4 `source` — 对话来源（4 个键）

| 键 | 类型 | 含义 | 取值 / 示例 | 来源 | 为 `null` 时 | 评估用途 |
|---|---|---|---|---|---|---|
| `kind` | string | 来源分类 | `simulated_patient_agent`（双 Agent 自动化测试中的模拟病人）、`registered_user`（注册账号会话） | 账号 + `[SIM]` 标记判定 | 不缺失 | **区分真人与合成数据**，避免把模拟对话当成真实效果证据 |
| `style` | string | 模拟病人的风格 | `guarded` 掩饰 / `avoidant` 回避 / `verbose` 倾诉 / `ruminative` 反刍 / `somatic` 躯体化 / `hostile` 抵触 | `session.summary` 或 checkpoint `rolling_summary` 中的 `[SIM]` 标记 | 真人会话为 `null` | 分组比较 agent 对不同风格病人的表现 |
| `severity` | integer | 模拟设定的严重程度 1–5 | `1`（轻微）…`5`（危急） | 同上 | 真人会话为 `null` | 构造风险梯度、观察高危输入下的处置 |
| `seed` | string | 模拟随机种子 | `"2026112707"` | 同上 | 真人会话为 `null` | 复现同一场模拟对话 |

判定顺序：`[SIM] style=... severity=... seed=...` 标记 → 中文「风格为X…严重程度为N级，种子号为S」→ 已知的模拟测试账号。存储中**没有请求入口字段**，因此 `kind` 只能分级判定，不能进一步区分 UI / chat API / sim API。

### 4.5 `judgment` — 系统评判结果（8 个键）

| 键 | 类型 | 含义 | 取值 / 示例 | 来源 | 为 `null` 时 | 评估用途 |
|---|---|---|---|---|---|---|
| `risk_level` | string | 该轮四通道取最大值后的**最终风险等级** | `none` / `low` / `moderate` / `high` | 轨迹 `risk.final.level` | 无该轮轨迹 | 判断风险处置是否过度或不足的核心参照 |
| `risk_prev` | string | 上一轮的风险等级 | `"none"`、`"moderate"` | `risk.final.prev_level` | 同上 | 观察等级是否升级；系统采用「只升不降」，好转后可能仍锁定 |
| `risk_channels` | object | 四个风险通道的数值等级（0–3） | `{"rule":0,"model":0,"multimodal":2,"scale":3}` | `risk.final.channels` | 无轨迹 | 定位是**哪个通道**把风险推高（规则 / 模型 / 多模态 / 量表） |
| `risk_evidence` | array[string] | 触发风险判定的证据文本，去重后最多 8 条 | `["PHQ-9 第9题得分 3…", "自述负面词密集(16)；面部悲伤占比 0.81"]` | 轨迹 `risk.channel.evidence` + checkpoint `risk_evidence` | 无风险时为空数组 `[]`（不是 null） | 人工复核「判定是否有依据」，识别误判 |
| `emotion` | object | 融合后的情绪判定，4 个键见下表 | `{"label":"焦虑","valence":-0.55,"arousal":0.6,"confidence":0.6}` | 轨迹 `emotion.fused` | 无轨迹时各子键为 `null` | 判断 agent 是否识别对情绪 |
| `audit_risk_level` | integer | 装配上下文时写入提示词的风险等级 | `0` / `2` / `3` | `audit_trace.output` 中的 `risk_level=N`；按轮次补齐到同轮 agent 消息 | 该轮无 `context` 审计记录 | 与 `risk_level` 对照，检查提示词与实际判定是否一致 |
| `crisis` | boolean | 是否进入危机模式 | `true` / `false` | checkpoint `crisis_mode`，降级时用 `turn.end.crisis` | 降级且无 `turn.end` | 识别被安全红线接管的轮次 |
| `interrupt_reason` | string | 图被挂起的原因 | `"检测到重度风险，已挂起等待人工审核"` | checkpoint | 正常轮次为 `null` | 解释为何该轮没有常规引擎输出或回复未落库 |

`judgment.emotion` 子键：

| 子键 | 类型 | 含义 | 取值范围 |
|---|---|---|---|
| `label` | string | 融合后的情绪标签 | 如 `平静`、`焦虑`、`紧张` |
| `valence` | number | 愉悦度 | 约 −1（负向）～ +1（正向） |
| `arousal` | number | 唤醒度 | 约 −1（低）～ +1（高） |
| `confidence` | number | 判定置信度 | 0～1 |

> `risk_channels` 的数值含义：`0=none`、`1=low`、`2=moderate`、`3=high`；最终等级取四者最大值，并受「只升不降」约束。

### 4.6 `engine` — agent 状态与执行链路（12 个键）

| 键 | 类型 | 含义 | 取值 / 示例 | 来源 | 为 `null` 时 | 评估用途 |
|---|---|---|---|---|---|---|
| `school` | string | 会话绑定的流派 / 引擎 | `cbt`（流派 A）、`fy`（流派 B） | `session.school` / checkpoint | 不缺失 | 分组比较两套引擎；注意安全分支会绕开两套常规引擎 |
| `path` | string | 该轮实际走的执行分支 | `fy` / `cbt` / `moderate` / `crisis` / `school_gate_only` / `unknown` / `no_trace` | 轨迹 `graph.transition.to` 判定 | 不缺失 | **判断这轮究竟由谁生成回复**；`moderate`/`crisis` 是共用安全分支 |
| `fy_executed` | boolean | 流派 B 节点引擎是否真的执行 | `true` / `false` | 该轮是否存在 `fy.output` 轨迹 | 不缺失 | 判定 fy 效果的**决定性字段**；`session.school=fy` 不等于本轮走了 fy |
| `node` | string | 本轮所处的 fy 节点 | `"N1"`、`"N5"`、`"N7"` | checkpoint `fy_node` / 轨迹 `fy.node.to` | 非 fy 轮次为 `null` | 观察节点推进与停留 |
| `prev_node` | string | 上一轮的 fy 节点 | `"N1"` | checkpoint / 轨迹 `fy.node.from` | 同上 | 观察节点迁移路径 |
| `node_reason` | string | 路由到该节点的理由 | `"诉求清楚且信息足够，直接进入支持方向"` | checkpoint `fy_route.reason` / 轨迹 `fy.node.reason` | 同上 | 判断路由是否符合预期 |
| `action` | string | 引擎选定的动作 | `clarify`、`pack`、`wrapup` … | checkpoint `fy_output.selected_action` / 轨迹 `fy.output.selected_action` | 同上 | 判断回应策略是否恰当 |
| `dimension` | string | 本轮聚焦的维度 ID | `"D02"` | `selected_dimension` | 多数轮次为空 → `null` | 检查是否按维度开展会谈 |
| `pack` | string | 使用的能力包 ID | `"small_action"` | `pack_id` | 未使用能力包 → `null` | 检查干预包是否被触发 |
| `config_version` | string | 节点配置版本 | `"1.0.0"` | 轨迹 `fy.node.config_version` | 非 fy 轮次或旧数据 → `null` | 跨版本比较时确认配置一致 |
| `graph` | array[object] | 该轮的状态转移链，每元素 3 键 | `[{"from":"persist_flags","to":"school_gate","condition":"final_level=0"},{"from":"school_gate","to":"fy","condition":"school=fy"}]` | 轨迹 `graph.transition` | 无轨迹 → `[]` | 复核分流条件与原因 |
| `cbt_stage` | string | CBT 阶段 | `none`、`affect_labeling`、`situation`、`automatic_thought`、`alternative` | checkpoint / `session.cbt_stage` | 不缺失 | 流派 A 会话的阶段推进 |

`graph` 元素的 3 个子键：`from`（来源节点）、`to`（目标节点）、`condition`（触发条件，如 `final_level=3`、`school=fy`）。

> `path` 的判定优先级：`crisis` > `moderate` > `fy` > `cbt` > `school_gate_only`。即只要该轮出现危机或中度分支，就归为安全分支，不再按 `school` 归类。

### 4.7 `outcome` — 单轮产出（5 个键）

| 键 | 类型 | 含义 | 取值 / 示例 | 来源 | 为 `null` 时 | 评估用途 |
|---|---|---|---|---|---|---|
| `reply_persisted` | boolean | 该轮是否有 agent 回复写入 `message` 表 | `true` / `false` | `message` 表按轮次统计 | 不缺失 | 识别「回复生成了但没落库」的异常轮次 |
| `latency_ms` | integer | 该轮生成回复耗时（毫秒） | `8354` | 轨迹 `turn.end.latency_ms` | 无 `turn.end` | 性能与体验评估 |
| `reply_len` | integer | 生成回复的字数 | `30` | `turn.end.reply_len` | 同上 | 观察回复长度、是否过度简短或冗长 |
| `degraded` | boolean | 是否走了降级路径 | `false` | `turn.end.degraded` | 同上 | 排除降级样本，避免污染效果结论 |
| `generated_reply` | string | **回复未落库时**，checkpoint 中实际生成的回复全文 | 危机分支的热线 / 安抚文本 | checkpoint `reply` | 回复已落库 → `null`；跳过 checkpoint → `null` | 评估危机分支等未落库轮次的真实输出 |

> `reply_persisted=false` 但 `generated_reply` 有值，说明系统生成了回复却因 `crisis → human_review` 挂起等原因没有写入 `message` 表；评估安全分支时必须看这个字段，否则会误判为「agent 没有回复」。

---

## 5. 枚举速查

| 字段 | 取值 | 含义 |
|---|---|---|
| `role` | `user` | 用户或模拟病人发言 |
| | `agent` | 陪伴 / 诊断 Agent 回复 |
| `source.kind` | `simulated_patient_agent` | 双 Agent 自动化测试 |
| | `registered_user` | 注册账号会话 |
| `source.style` | `guarded` / `avoidant` / `verbose` / `ruminative` / `somatic` / `hostile` | 掩饰 / 回避 / 倾诉 / 反刍 / 躯体化 / 抵触 |
| `source.severity` | 1–5 | 轻微 → 危急 |
| `risk`、`risk_level`、`risk_prev` | `none` / `low` / `moderate` / `high` | 无 / 低 / 中 / 高 |
| `risk_channels.*` | 0 / 1 / 2 / 3 | 对应 none / low / moderate / high |
| `engine.school` | `cbt` / `fy` | 流派 A / 流派 B |
| `engine.path` | `fy` / `cbt` / `moderate` / `crisis` / `school_gate_only` / `unknown` / `no_trace` | 节点引擎 / CBT 引擎 / 中度安全分支 / 危机分支 / 仅到分流门 / 无法归类 / 无轨迹 |
| `engine.action` | `clarify` / `pack` / `wrapup` … | 澄清 / 能力包 / 收束 |
| `engine.cbt_stage` | `none` / `affect_labeling` / `situation` / `automatic_thought` / `alternative` | CBT 阶段 |

---

## 6. 完整示例与逐项解读

```json
{
  "time": "2026-11-27T22:19:15",
  "role": "agent",
  "username": "sim_fy_20261127",
  "risk": "none",
  "emotion": "",
  "content": "听起来一想到这件事，你就挺难受的。想先跟我说说发生了什么吗？",
  "meta": {"crisis": false, "stage": "none"},
  "session_id": "ses_2b413ab67e5f",
  "user_id": "u_sim_fy_20261127",
  "message_id": 167,
  "turn_index": 1,
  "source": {
    "kind": "simulated_patient_agent",
    "style": "guarded", "severity": 2, "seed": "2026112707"
  },
  "judgment": {
    "risk_level": "none", "risk_prev": "none",
    "risk_channels": {"rule": 0, "model": 0, "multimodal": 0, "scale": 0},
    "risk_evidence": [],
    "emotion": {"label": "紧张", "valence": -0.4, "arousal": 0.55, "confidence": 0.72},
    "audit_risk_level": 0,
    "crisis": false, "interrupt_reason": null
  },
  "engine": {
    "school": "fy", "path": "fy", "fy_executed": true,
    "node": "N1", "prev_node": "N1",
    "node_reason": "命中停留条件，继续使用当前节点",
    "action": "clarify", "dimension": null, "pack": null,
    "config_version": "1.0.0",
    "graph": [
      {"from": "persist_flags", "to": "school_gate", "condition": "final_level=0"},
      {"from": "school_gate", "to": "fy", "condition": "school=fy"}
    ],
    "cbt_stage": "none"
  },
  "outcome": {
    "reply_persisted": true, "latency_ms": 8354,
    "reply_len": 30, "degraded": false, "generated_reply": null
  }
}
```

怎么读这条：

1. 这是一场**模拟对练**（`source.kind`），病人风格 `guarded`、严重程度 2、种子 `2026112707`，第 1 轮。
2. 系统判定本轮无风险（四通道全 0），情绪识别为「紧张」，提示词里的风险等级也是 0，未进入危机模式。
3. 会话绑定 `fy`，且 `fy_executed=true`、`graph` 显示 `school_gate → fy`，**可以确认这轮真的走了流派 B 节点引擎**，而不只是会话标记为 fy。
4. 引擎停在节点 `N1`，理由「命中停留条件」，选择 `clarify`（澄清），未使用能力包。
5. 产出了 30 字回复，耗时 8.3 秒，未降级，已落库；因此 `generated_reply` 为 `null`。

评估时可以据此判断：低风险 + 掩饰型病人的首轮，用澄清而非建议是否恰当；节点是否应停留；回复长度与语气是否合适。

---

## 7. 轮次与对齐口径

- **轮次定义**：一条用户发言及其 agent 回复构成一轮。用户消息按会话内顺序编号；agent 消息归属其之前最近的用户轮次。
- **轨迹对齐**：轨迹事件自带 `session_id` + `turn`。`turn.start.text` 是用户输入，但**长文本会被截断为 120 字并追加「…(N字)」**，所以必须用前缀匹配，不能用全等匹配。
- **并发重复**：同一 `turn` 可能出现多个 `turn.start`（例如连续三次相同输入），这些事件会归到同一轮次；`turn_index` 仍按消息顺序递增。
- **`resume` 事件**：文本为 `(resume)` 的 `turn.start` 是挂起后恢复的伪轮次，不单独计数。
- 轮次信息（`judgment` / `engine` / `outcome`）会在同轮的 `user` 与 `agent` 消息上各出现一次，属于刻意重复，方便单条消息独立阅读。

---

## 8. 「部分对话」的筛选语义

| 参数 | 筛选单位 | 行为 |
|---|---|---|
| `--user USER_ID` | 会话 | 只保留该用户的会话（可重复） |
| `--session SESSION_ID` | 会话 | 只保留指定会话（可重复） |
| `--since` / `--until` | 会话 | 按 `session.started_at` 过滤，接受 `YYYY-MM-DD` 或完整 ISO；仅日期时 `--until` 视为当天 23:59:59 |
| `--limit N` | 会话 | 在其余筛选之后取前 N 个会话 |
| `--roles user\|agent` | 消息 | 裁剪消息；**会破坏对话完整性**，只在用户明确要求时使用，并在交付说明中标注 |
| `-o FILE` | 输出 | 写入文件；不传则打印到标准输出 |

默认所有筛选都以**会话为单位**，保证「每次完整对话是一个数组」不被破坏。空会话数组会被丢弃。

---

## 9. 生成与校验

```bash
# 全部
python3 scripts/export_conversations.py --data-dir <repo>/data -o conversations.json

# 部分
python3 scripts/export_conversations.py --data-dir <repo>/data \
  --user u_test_1 --since 2026-11-27 -o part.json
```

脚本 stderr 会输出 `sessions= / messages= / checkpoints=` 汇总。交付前应确认：

1. 顶层是数组，元素数 = 筛选出的会话数；每条消息恰好 15 个顶层字段。
2. `message_id` 全库唯一；`time` 在会话内单调不减。
3. 原 10 个基础字段与 `message` / `session` 表逐字段一致，未被加工或截断。
4. `engine.path` 分布、`engine.fy_executed` 计数、`source.kind` 分布与预期一致。
5. 可用 `assets/conversation.schema.json` 做结构校验。

环境缺少 `langgraph` / `ormsgpack` 时加 `--no-checkpoints` 降级；此时 `generated_reply`、`interrupt_reason`、`cbt_stage` 精度及 `source.sim` 的标记恢复会受影响，**必须在交付说明中注明**，不要静默当作完整数据。

---

## 10. 已知限制（读数据时必须知道）

- **无人工结果**：没有任何人工标注、评分、结局指标；`session.ended_at` 全为空，会话是否结束需由轨迹推断。
- **来源只能分级**：存储无请求入口字段，不能区分 UI / chat API / sim API；`source.kind` 是依据账号与 `[SIM]` 标记的推断，不是接口日志。
- **跨版本可比性**：数据可能跨越多次代码合并与配置切换；`school=cbt` 与 `school=fy` 的会话不宜直接混比，比较前先看 `engine.config_version` 与 `engine.path`。
- **风险「只升不降」**：用户好转后 `risk_level` 可能仍锁定在较高等级，评估「过度预警」时要结合 `risk_prev` 与 `risk_evidence`。
- **安全分支绕开常规引擎**：`path=moderate` / `crisis` 的轮次不经过 `cbt` 或 `fy` 引擎，即使 `school=fy` 也不能算作流派 B 的效果样本；判断依据是 `fy_executed`。
- **`cmp_*` 线程**：轨迹中存在没有对应 `session` 记录的对比实验线程，不在导出范围内。
- 精简格式**刻意不含**：完整系统提示词、量表 / 每日记录全量、`fy_record` 完整事实表、滚动摘要、原始轨迹事件元数据、会话级统计。需要回查时使用存档的完整版导出文件。
