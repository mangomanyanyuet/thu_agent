---
name: mindtrace-conversation-export
description: 导出 MindTrace 的全部或部分对话记录时，按固定的 15 字段 JSON 格式输出。适用于「输出/导出/读取/打印所有对话记录」「按用户、会话、时间范围查看部分对话」「生成对话 JSON」「查看模拟会话或真人会话」等请求；也适用于要求把对话写成文件或直接在服务器执行并给出结果的场景。This skill should be used when the user asks for all or part of the stored conversation records in a machine-readable form, including filtering by user, session, date, or role.
agent_created: true
---

# MindTrace 对话记录导出

## Overview

把存储中的对话记录导出为**唯一固定格式**：顶层是数组，每个元素是一次完整会话（消息数组），数组内每个字典是一条发言或回复，共 15 个顶层字段。该格式面向人工评估 agent 效果，包含来源、系统评判、agent 状态与产出，但**不含任何人工结果或人工标注**，也不新增埋点。

## When to use

在下列请求出现时启用本 skill：

- 导出 / 输出 / 读取 / 打印 / 查看「所有对话记录」或「部分对话记录」
- 按用户、会话 ID、时间范围、角色筛选对话
- 生成对话 JSON、对话数据、评估用对话记录
- 要求「直接在服务器执行并给结果，不要给代码」

不启用：仅询问服务状态、UI 地址、代码逻辑；或用户明确要求纯文本日志、HTML 报告、PPT 等其他交付形态（此时按用户要求另行输出，不套用本格式）。

## Output contract

产出必须是 JSON，结构固定：

```
[
  [ {消息字典}, {消息字典}, ... ],   // 一次完整会话
  [ ... ]                            // 另一次完整会话
]
```

会话按 `session.started_at` 升序，会话内按 `message.id` 升序。每条消息字典恰好包含 15 个顶层字段：

| 字段 | 说明 |
|---|---|
| `time` `role` `username` `risk` `emotion` `content` | 基础：时间、角色、用户名、消息风险与情绪、正文 |
| `meta` `session_id` `user_id` `message_id` | 定位：原始元信息、会话 / 用户 / 消息主键 |
| `turn_index` | 该消息所属轮次（1 起） |
| `source` | 对话来源：真人或模拟病人 Agent，及模拟参数 |
| `judgment` | 系统评判：风险四通道、证据、情绪融合、危机判定 |
| `engine` | agent 状态：流派、执行路径、fy 节点 / 动作 / 理由、图转移链 |
| `outcome` | 单轮产出：回复是否落库、延迟、字数、降级、未落库时的实际生成文本 |

字段的精确含义、类型、取值、来源、缺失语义与示例，全部在 `references/FIELD_REFERENCE.md`。机器校验用 `assets/conversation.schema.json`。**不要自行增加、删减或重命名字段**；用户要求改格式时，先更新这三处再导出。

## Workflow

### 1. 确定范围

判断是「全部」还是「部分」，把用户表述映射为脚本参数：

| 用户表述 | 参数 |
|---|---|
| 所有 / 全部对话 | 不加筛选参数 |
| 某个用户（如 test_1） | `--user u_test_1` |
| 某次会话 | `--session ses_xxx` |
| 某天 / 某日期之后 / 之前 | `--since` / `--until`（`YYYY-MM-DD` 或 ISO） |
| 只看用户发言 / 只看 agent 回复 | `--roles user` / `--roles agent` |
| 只取前 N 次会话 | `--limit N` |
| 写到某个文件 | `-o FILE`（不传则打印到标准输出） |

默认以**会话为单位**筛选，保持每次对话完整。只有显式要求按角色裁剪时才用 `--roles`，此时该会话不再完整，需在结果说明中指出。

### 2. 定位数据并执行

数据默认位于部署机器的 `thu_agent/data/`（含 `mindtrace.db`、`checkpoints.sqlite`、`traces/`）。脚本 `scripts/export_conversations.py` 在数据所在机器上本地运行：

```bash
python3 scripts/export_conversations.py --data-dir /path/to/thu_agent/data -o /tmp/conversations.json
```

远程部署场景下，把脚本上传到服务器后**用项目 venv 的 Python 执行**（venv 内有 `langgraph` 与 `ormsgpack`，可解码 checkpoint）：

```bash
scp scripts/export_conversations.py <host>:/tmp/
ssh <host> '<repo>/backend/.venv/bin/python3 /tmp/export_conversations.py \
  --data-dir <repo>/data -o /tmp/conversations.json'
```

连接所需私钥与主机见部署说明，不要把凭据写进仓库或脚本。环境缺少 `langgraph` / `ormsgpack` 时加 `--no-checkpoints` 降级；此时 `generated_reply`、`interrupt_reason`、部分 `source.sim` 会为 `null`，需在交付说明中标注。

### 3. 校验

执行后核对脚本 stderr 的 `sessions= / messages= / checkpoints=` 汇总，并确认：

- 顶层是数组，元素数等于筛出的会话数；会话内消息数与原存储一致（除非用了 `--roles`）
- 每条消息的顶层字段恰好 15 个，`message_id` 无重复
- 原 10 个基础字段与存储逐字段一致，未被加工或截断
- `engine.path` 与 `engine.fy_executed`、`judgment.risk_level` 等统计量符合预期

需要逐字段解释时，读取 `references/FIELD_REFERENCE.md` 的相关章节，不要凭字段名猜测。

### 4. 交付

把生成的 JSON 文件交付给用户，并在回复中给出会话数、消息数、筛选条件、来源分布与引擎路径分布。**不要**改成文本日志、HTML、Markdown 表格或仅在对话里贴出片段，除非用户明确要求。

## Constraints

- 全程只读：用 `sqlite3.connect("file:...?mode=ro", uri=True)` 打开主库并 `PRAGMA query_only=ON`，这样 SQLite 才会一并读取 `-wal`；直接复制 `.db` 文件会丢近期数据。
- 不写数据库、不改配置、不重启服务、不调用 LLM、不生成人工标签。
- 不把 `audit.input_ctx`、量表基线全量、`fy_record` 全量、滚动摘要、会话级统计等重复内容塞进每条消息；需要回查时使用存档的完整版导出。
- 字段值缺失统一用 `null`，不要用空字符串或 0 冒充，也不要推断补齐。
- 长文本 `turn.start.text` 被截断为 120 字并追加「…(N字)」，轮次对齐必须用前缀匹配而非全等匹配。
- `audit_risk_level` 只有用户消息带值，脚本按轮次补齐到同轮 agent 消息，勿重复补值。

## Resources

- `scripts/export_conversations.py` — 确定性导出脚本，直接执行，无需改写
- `references/FIELD_REFERENCE.md` — 逐字段完整说明、枚举、来源、示例、口径与限制
- `assets/conversation.schema.json` — JSON Schema（draft-07），用于校验产物结构
