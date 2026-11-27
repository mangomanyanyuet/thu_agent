# 流派 B（fy）运行与切换说明

本文供项目维护人员、评测与部署人员查阅。临床专家修改会谈阶段顺序、话术和条件时，仍使用 `docs/会谈方案编排说明.md`；该手册描述的是流派 A，不适用于流派 B。

## 1. 两套引擎的关系

| | 流派 A：`cbt` | 流派 B：`fy` |
|---|---|---|
| 编排方式 | 声明式方案文件定义阶段、顺序、话术与条件 | 信号驱动的跨轮节点引擎 |
| 决策时机 | 先生成回复，再决定下一轮阶段 | 先由代码确定本轮节点，再生成回复，本轮即生效 |
| 决策依据 | 阶段连接、条件规则、连续使用轮数 | 本轮信号、跨轮记录、节点预算、硬规则 |
| 阶段 / 节点 | 由 `backend/protocols/*.json` 定义 | `N1`–`N7`，由 `backend/fy/nodes.json` 定义 |
| 状态字段 | `cbt_stage`、`stage_turns`、`protocol_id` | `fy_node`、`fy_node_turns`、`fy_route`、`fy_record`、`pack_id`、`pack_step` |
| 输出 | 纯文本回复 + 下一阶段 | 结构化输出，其中 `reply_text` 是唯一展示给用户的文本 |

两套引擎彼此独立：`backend/fy/engine.py` 不导入 `backend/protocol.py`，状态字段互不读写。同一会话可以在两套状态都保留的情况下切换流派，切回后各自从原有位置继续。

`N1`–`N7` 依次为：诉求理解、初步聚焦、选择性追问、理解核实、支持方向、支持执行、反馈收束。

## 2. 切换方式与优先级

优先级由高到低为：**会话已保存的流派 > 创建会话时的显式参数 > 全局执行参数 > 默认流派 A。**

| 场景 | 方式 |
|---|---|
| 全局默认 | 启动前设置 `MINDTRACE_DEFAULT_SCHOOL=cbt` 或 `fy`；缺省、非法值均为 `cbt` |
| 指定配置目录 | `FY_DIR=/abs/path/to/fy_config`，目录内需含 `nodes.json`、`dimensions.json`、`domains.json` 与 `packs/` |
| Web / 小程序新建会话 | 创建会话请求传 `school: "cbt" | "fy"`；`POST /api/chat` 在没有 `session_id` 时也可传 `school` |
| 已有会话切换 | `POST /api/sessions/{session_id}/school`，请求体 `{"school": "fy"}`，并带 `user_id` 鉴权 |
| 核对当前配置 | `GET /api/fy/status` 返回合法流派、全局默认值、配置校验状态与最小路由自检结果 |

已有会话的流派以数据库中的 `session.school` 为准，每轮由 `entry` 重新读取。**不支持在单轮对话请求里临时切换流派**，避免同一会话的状态走错引擎。旧数据库缺少 `school` 列时由 `storage._migrate()` 自动补列并回填 `cbt`，历史会话与旧 checkpoint 因此继续走流派 A。

示例：

```bash
# 全局切到流派 B 后启动服务
MINDTRACE_DEFAULT_SCHOOL=fy uvicorn main:app --app-dir backend --port 8000

# 保持全局默认流派 A，仅为一次评测指定独立配置目录
FY_DIR=/tmp/fy_eval MINDTRACE_DEFAULT_SCHOOL=fy \
  PYTHONPATH=backend python3 backend/test_fy_workflow.py
```

## 3. 配置结构

配置目录默认为 `backend/fy/`，文件按修改时间自动重载，无需重启；校验失败时自动回落到「基础倾听」节点，不让配置错误中断对话。

| 文件 | 内容 |
|---|---|
| `nodes.json` | 方案标识与版本、入口、`N1`–`N7` 的目标 / 风格 / 避免事项 / 条件跳转 / 预算 / 输出 / 兜底 / 默认后继，以及 `global_style` |
| `dimensions.json` | `D01`–`D11` 维度库。`D11`（需核实风险）标记为 `safety_only`，由共用安全分支处理，`fy` 不得自行追问 |
| `domains.json` | 首版六个问题领域及其维度优先级、关注点和支持方向 |
| `packs/*.json` | 五类能力包：倾听共情、当下稳定、思想与问题梳理、小行动支持、沟通与现实求助 |

`nodes.json` 的 `dimension_exclude` 显式包含 `D11`；配置校验会检查节点可达性、条件字段与运算符合法性、维度引用、领域维度合法性和能力包步骤完整性。

## 4. 每轮执行链路

只有低 / 无风险分支进入常规会谈引擎，安全分支完全不执行 `fy` 节点：

1. `entry` 读取会话流派，首次进入流派 B 时初始化 `fy_node` 与 `fy_record`。
2. `risk_detector` 与 `context_builder` 并行完成四通道风险评估。
3. `persist_flags` 汇总风险、装配系统提示。
4. `risk_gate` 分流：`crisis` / `moderate` 走原有安全链路；低 / 无风险进入 `school_gate`。
5. `school_gate` 按会话流派选择 `cbt` 或 `fy_assess`。
6. `fy_assess` 产出本轮信号（意图、同意、拒绝、信息充分度、缺口价值、负担、领域、假设回应等）；拒绝与结束另有确定性硬规则，不完全依赖模型判断。
7. `fy_router` 用纯代码确定本轮节点：拒绝立即停止追问、希望结束立即收束、只想倾诉保持倾听、换话题回到诉求理解、连续追问达到预算后进入核实、情绪过强时优先稳定。
8. `fy_respond` 只选一个维度或能力包，追加节点块后一次结构化调用生成 `reply_text` 与记忆增量。节点块强制「一轮最多一个主问题」「不重复已确认信息」「不诊断、不贴标签」「D11 归共用安全分支」。
9. `memory_writer` 把 `fy_record` 写入独立表，并照常写消息、摘要和审计轨迹。

流派 A 链路不变：仍由 `cbt_node` 生成回复后调用 `decide_next()` 决定下一阶段。

## 5. 状态与持久化

- `session.school`：会话级流派指针，`TEXT NOT NULL DEFAULT 'cbt'`。
- `fy_record` 表：保存跨轮咨询流程记录，字段为 `session_id`、`record_json`、`version`、`updated_at`。
- `fy_record` 内容分为已确认事实、待核实假设、未知缺口、已问维度、任务步骤和反馈，另有 `meta` 记录上一节点、能力包及步骤。
- 新事实必须有本轮用户原话作为来源证据；无证据的降级记为未知缺口。冲突信息并存，不互相覆盖；假设不改写已确认事实。
- checkpoint 与数据库各存一份状态，二者以 checkpoint 为运行依据；数据库副本失败不影响本轮流程。

## 6. 安全边界（不变）

以下内容没有因流派 B 改变，也不允许通过 `fy` 配置修改：四通道取最大值、风险等级会话内只升不降、中度风险的安全计划与热线、重度 / 危急的危机话术与人工审核、风险汇聚后装配系统提示、危机时停止探索式提问。

- `fy` 配置只在低 / 无风险分支注入；中度及以上不生成节点块、不产生 `fy.node` 轨迹。
- `D11` 是安全专用维度，任何问题领域和能力包都不得引用，也不得由 `fy` 自行追问安全细节。
- 安全抢占后 `fy_node` 保持原值，不被安全分支覆盖。

## 7. 返回字段与轨迹

每轮对话返回值中与流派相关的字段：

| 字段 | 含义 |
|---|---|
| `school`、`school_label` | 本会话流派及中文名 |
| `protocol_id`、`protocol_name`、`protocol_fallback` | 流派 A 为生效方案；流派 B 为 `fy` 配置标识与校验状态 |
| `cbt_stage`、`stage_label` | 流派 A 的阶段；流派 B 复用 `stage_label` 返回本轮节点中文名 |
| `fy_node`、`node_label`、`fy_prev_node`、`fy_next_node`、`node_reason` | 本轮节点、中文名、上一节点、建议下一节点与生成前决策原因 |
| `selected_action`、`selected_dimension`、`question` | 本轮主动作、选中维度与唯一主问题 |
| `domain_ids`、`offered_packs`、`pack_id`、`pack_step` | 领域命中、允许的能力包选项、正在执行的能力包及步骤 |
| `fy_config`、`fy_output` | 配置版本与校验状态、本轮完整结构化输出 |

安全分支不会上报本轮 `fy_node` 与 `fy_output`：路由元数据带有轮次号，服务端据此区分本轮真正执行过的节点与 checkpoint 残留的旧节点。

轨迹事件：`fy.node` 记录节点转移与决策原因，`fy.output` 记录主动作、维度、能力包与记忆增量；事件筛选在轨迹页选择「流派 B」。前端与小程序优先使用后端返回的中文标签，流派 A 的展示不变。

## 8. 自检与回归

```bash
PYTHONPATH=backend python3 backend/test_fy_workflow.py
python3 .codebuddy/skills/counseling-workflow-orchestration/scripts/check_workflow.py
```

自检脚本全程离线：使用确定性 MockLLM 与临时数据库 / checkpoint，不读写项目 `data/`。覆盖配置与 `D11` 边界、路由硬规则、维度与能力包选择、记忆增量、双模式端到端、安全分支抢占、会话切换后状态互不覆盖。真实模型接入后仍需人工审核回复内容与临床安全性；结构通过不等于临床审核通过。

## 9. 文件索引

| 路径 | 用途 |
|---|---|
| `docs/会谈方案编排说明.md` | 专家手册，仅适用于流派 A |
| `docs/工作流编排说明.md` | 两套引擎共用的图与状态技术说明 |
| `backend/fy/nodes.json`、`dimensions.json`、`domains.json` | 流派 B 节点、维度与问题领域 |
| `backend/fy/packs/*.json` | 五类能力包 |
| `backend/fy/engine.py` | 配置加载校验、路由、维度 / 能力包选择、节点块与记忆增量 |
| `backend/graph.py` | 双引擎分流与 `fy_assess` / `fy_router` / `fy_respond` 节点 |
| `backend/graph_state.py`、`models.py`、`storage.py` | 独立状态字段、结构化输出模型与持久化 |
| `backend/test_fy_workflow.py` | 离线自检与双模式回归 |
