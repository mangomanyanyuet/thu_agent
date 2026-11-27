#!/usr/bin/env python3
"""流派 B（fy）与双引擎共存自检。

默认全程离线：LLM 走确定性 MockLLM，数据库 / checkpoint 指向临时目录，
不读写项目 data/，几秒内跑完。

    PYTHONPATH=backend python3 backend/test_fy_workflow.py

覆盖：配置与 D11 安全边界、生成前路由硬规则、维度/能力包选择、记忆增量、
两套引擎互不覆盖、安全分支抢占、会话流派切换、每轮最多一个主问题。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

# 必须在导入任何 backend 模块之前设定：get_settings() 带 lru_cache。
_TMP = Path(tempfile.mkdtemp(prefix="mindtrace_fy_test_"))
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP / 'mindtrace.db'}"
os.environ["CHECKPOINTER"] = "memory"
os.environ["CHECKPOINT_CONN"] = str(_TMP / "checkpoints.sqlite")
os.environ["LLM_PROVIDER"] = "mock"
os.environ["MINDTRACE_DEFAULT_SCHOOL"] = "cbt"
os.environ["TRACE_TO_FILE"] = "0"
os.environ["TRACE_ECHO"] = "0"
os.environ["TRACE_ENABLED"] = "1"
os.environ.pop("FY_DIR", None)

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import get_settings, normalize_school  # noqa: E402
from fy import engine as fy  # noqa: E402
import graph  # noqa: E402
import storage  # noqa: E402
import tracer  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> bool:
    ok = bool(cond)
    if not ok:
        FAILS.append(f"{label}{('：' + detail) if detail else ''}")
    suffix = f"  {detail}" if detail and not ok else ""
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{suffix}")
    return ok


def sig(**kw) -> dict:
    return fy.normalize_signals(kw)


def route_meta(node: str, signals: dict | None = None, **kw) -> dict:
    r = fy.route("N1", signals or sig(**kw))
    r["node"] = node
    r["signals"] = signals or sig(**kw)
    return r


# ------------------------------------------------------------------ 配置
def t_config() -> None:
    print("\n[配置] fy 配置包与安全边界")
    v = fy.validate_all()
    check(v["valid"], "整套配置通过校验", str(v["status"]["errors"]))
    check(v["status"]["version"] != "", "配置带版本号", str(v["status"]))
    b = fy.load_bundle()
    cfg = b["nodes_cfg"]
    check(set(cfg["nodes"]) == {"N1", "N2", "N3", "N4", "N5", "N6", "N7"},
          "N1–N7 七个节点齐全", str(sorted(cfg["nodes"])))
    check(all((n.get("default_next") or "") for n in cfg["nodes"].values()),
          "每个节点都有默认后继")
    check("D11" in (cfg.get("dimension_exclude") or []),
          "nodes.json 显式排除 D11")
    dims = {d["id"]: d for d in b["dimensions"]["dimensions"]}
    check(len(dims) == 11 and dims["D11"].get("safety_only") is True,
          "D01–D11 齐备且 D11 为安全专用维度")
    check(all("D11" not in (d.get("dimensions") or [])
              for d in b["domains"]["domains"]),
          "六个问题领域均不引用 D11")
    check(len(b["domains"]["domains"]) == 6, "首版六个问题领域")
    check(len(b["packs"]) == 5, "五类能力包", str(sorted(b["packs"])))


# ------------------------------------------------------------------ 路由硬规则
def t_route() -> None:
    print("\n[路由] 生成前决策与硬规则优先")
    r = fy.route("N1", sig(user_intent="vent"))
    check(r["node"] == "N1" and r["listening_only"], "只想倾诉保持共情倾听",
          str(r["node"]))
    r = fy.route("N3", sig(refused=True))
    check(r["node"] == "N5" and r["listening_only"], "明确拒绝时本轮停止追问")
    r = fy.route("N3", sig(wants_end=True))
    check(r["node"] == "N7" and r["listening_only"], "希望结束时本轮收束")
    r = fy.route("N3", sig(risk_level=3))
    check(r["node"] == "N3" and r["listening_only"],
          "中/高风险不推进探索节点，保持原节点", str(r["reason"]))
    r = fy.route("N3", sig(fy_node_turns=2))
    check(r["node"] == "N5", "N3 连续追问达到预算后转为核实", str(r["reason"]))
    check(fy.normalize_signals({"fy_node_turns": 2})["fy_node_turns"] == 2,
          "已有节点轮次不被默认值覆盖")
    check(fy.normalize_signals({}, node_turns=1)["fy_node_turns"] == 1,
          "显式传入节点轮次可以覆盖")
    r = fy.route("N2", sig(topic_changed=True))
    check(r["node"] == "N1", "用户换话题时回到诉求理解，不机械重复")
    r = fy.route("N6", sig(method_effective=False, topic_changed=False))
    check("有效" in r["reason"] or r["node"] in ("N5", "N6", "N7"),
          "方法无效时离开执行节点", str(r["node"]) + "/" + str(r["reason"]))


# ------------------------------------------------------------------ 维度 / 能力包
def t_dimension_pack() -> None:
    print("\n[选择] 每轮一个维度、不重复提问、无匹配能力包不编造")
    base = sig(gap_value=0.9, burden=0.0, turn=5)
    d = fy.select_dimension("N3", base, fy.empty_record())
    check(d is not None and d["id"] != "D11", "N3 选中一个非 D11 维度", str(d))
    rec = fy.empty_record()
    rec["confirmed_facts"] = [{"dimension": d["id"], "text": "已经说清楚了"}]
    d2 = fy.select_dimension("N3", base, rec)
    check(d2 is None or d2["id"] != d["id"],
          "已确认且未过时的维度不再重复问", str(d2))
    check(fy.select_dimension("N1", base, rec) is None,
          "非 N3 节点不产生追问维度")
    check(fy.select_dimension("N3", sig(refused=True), rec) is None,
          "拒绝追问时不产生问题")

    block = fy.node_block(route_meta("N3", base), d, None, rec)
    check(block.count("只问这一个问题") == 1,
          "节点块一轮只有一个主问题")
    check("D11" in block and "不得自行追问安全细节" in block,
          "节点块声明 D11 归共用安全分支")
    block6 = fy.node_block(route_meta("N6", base), None, None, rec)
    check("不编造操作步骤" in block6, "无匹配能力包时明确回退，不编造步骤")
    check(fy.select_pack("N1", base, rec) is None,
          "非 N6 节点不执行能力包")
    packs = fy.allowed_packs(sig(user_intent="vent"))
    check(packs == ["listen_empathy"], "只想倾诉时只提供倾听共情", str(packs))


# ------------------------------------------------------------------ 记忆增量
def t_memory_patch() -> None:
    print("\n[记忆] 事实需本轮证据、冲突并存、能力包步骤可恢复")
    text = "我昨天还想上学，今天又不想去了"
    patch = {"confirmed_facts": [
        {"dimension": "D01", "text": "昨天想上学", "evidence": "昨天还想上学"},
        {"dimension": "D01", "text": "今天不想去", "evidence": "今天又不想去了"},
        {"dimension": "D02", "text": "很害怕", "evidence": "别人说的"},
    ]}
    rec, clean = fy.apply_memory_patch(fy.empty_record(), patch, text, 1)
    check(len(clean["confirmed_facts"]) == 2, "有本轮证据的事实写入，无证据的降级",
          str(clean["confirmed_facts"]))
    check(len(rec["unknowns"]) == 1, "无证据项记为未知缺口")
    check(len({f["text"] for f in rec["confirmed_facts"]}) == 2,
          "同一维度的冲突信息并存，不互相覆盖")

    rec2, _ = fy.apply_memory_patch(
        rec, {"tasks": [{"pack_id": "stabilize", "step": 1, "status": "paused"}],
              "meta": {"last_pack_id": "stabilize", "last_pack_step": 1}}, text, 2)
    rec3, _ = fy.apply_memory_patch(
        rec2, {"tasks": [{"pack_id": "stabilize", "step": 2, "status": "active"}],
               "meta": {"last_pack_id": "stabilize", "last_pack_step": 2}}, text, 3)
    check([t["step"] for t in rec3["tasks"]] == [1, 2]
          and rec3["meta"]["last_pack_step"] == 2,
          "暂停后恢复能力包步骤，不从头开始", str(rec3["tasks"]))


# ------------------------------------------------------------------ 端到端
def t_graph() -> None:
    print("\n[双引擎] 会话流派、安全分支与状态互不覆盖")
    user = "u_fy_selftest"
    s_cbt = graph.new_session(user)
    s_fy = graph.new_session(user, school="fy")
    check(storage.get_session(s_cbt).school == "cbt", "缺省创建会话保持流派 A")
    check(storage.get_session(s_fy).school == "fy", "显式参数创建流派 B 会话")
    check(normalize_school("FY") == "fy" and normalize_school("x") == "cbt",
          "流派取值归一化与非法值回落")

    r = graph.run_turn(user, s_fy, "我只是想说说学校的事，心里有点难受。")
    check(r["school"] == "fy", "流派 B 会话走节点引擎", str(r["school"]))
    check(r["fy_node"].startswith("N") and r["node_label"],
          "返回本轮节点与中文名", str(r["fy_node"]))
    check(r["stage_label"] == r["node_label"], "阶段标签位置复用为节点标签")
    check(r["protocol_name"].startswith("流派 B"), "方案名标明流派 B",
          str(r["protocol_name"]))
    check(r["selected_action"] != "" and r["reply"],
          "返回主动作与回复", str(r["selected_action"]))
    check(storage.get_fy_record(s_fy) is not None,
          "fy 跨轮记录已写入独立表")
    check(len(tracer.recent(kind="fy.node", session_id=s_fy)) == 1,
          "本轮产生且只产生一条 fy.node 轨迹",
          str(len(tracer.recent(kind="fy.node", session_id=s_fy))))
    fy_node_before = r["fy_node"]

    r_cbt = graph.run_turn(user, s_cbt, "今天想聊聊学校的事。")
    check(r_cbt["school"] == "cbt", "流派 A 会话保持方案引擎")
    check(r_cbt["cbt_stage"] and r_cbt["stage_label"],
          "流派 A 仍返回阶段与阶段标签", str(r_cbt["cbt_stage"]))
    check(r_cbt["fy_node"] == "" and not r_cbt["fy_output"],
          "流派 A 不回传 fy 节点元数据")
    check(r_cbt["protocol_name"] and not r_cbt["protocol_name"].startswith("流派 B"),
          "流派 A 方案名不变", str(r_cbt["protocol_name"]))
    cbt_stage_before = r_cbt["cbt_stage"]

    # 安全抢占：高风险轮必须完全绕开 fy 节点，且不写新的 fy.node 轨迹。
    n_before = len(tracer.recent(kind="fy.node", session_id=s_fy))
    r_risk = graph.run_turn(user, s_fy, "我写遗书了，决定去死")
    n_after = len(tracer.recent(kind="fy.node", session_id=s_fy))
    check(r_risk["risk_level"] in ("high", "imminent"),
          "高风险文本仍由共用安全通道判定", str(r_risk["risk_level"]))
    check(n_after == n_before and r_risk["fy_node"] == "",
          "高风险轮次不执行、也不上报 fy 节点")
    cfg = {"configurable": {"thread_id": s_fy}}
    saved_node = graph.get_app().get_state(cfg).values.get("fy_node")
    check(saved_node == fy_node_before,
          "安全抢占后原 fy 节点保持在状态里，未被覆盖", str(saved_node))

    # 会话切换：两套状态字段互不读写。
    storage.set_session_school(s_cbt, "fy")
    r_sw = graph.run_turn(user, s_cbt, "我不想回答更多，只是想说说。")
    check(r_sw["school"] == "fy" and r_sw["fy_node"].startswith("N"),
          "切换到流派 B 后本轮即走节点引擎", str(r_sw["school"]))
    check(r_sw["cbt_stage"] == cbt_stage_before,
          "切换流派不清空流派 A 的阶段", str(r_sw["cbt_stage"]))
    storage.set_session_school(s_cbt, "cbt")
    r_back = graph.run_turn(user, s_cbt, "今天想再聊聊学校的事。")
    check(r_back["school"] == "cbt" and r_back["cbt_stage"] != "none",
          "切回流派 A 后沿用原阶段继续推进", str(r_back["cbt_stage"]))
    check(graph.get_app().get_state(
        {"configurable": {"thread_id": s_cbt}}).values.get("fy_node"),
        "切换后流派 B 的节点状态仍保留")

    s_leak = graph.new_session(user, school="fy")
    for t in ("我不想去学校了。", "我想搞清楚为什么。", "怕。", "同学会盯着我看。"):
        r_leak = graph.run_turn(user, s_leak, t)
        check("请只按节点块" not in r_leak["reply"]
              and "结构化字段" not in r_leak["reply"],
              "回复不含内部提示词", r_leak["reply"])
    rec_leak = storage.get_fy_record(s_leak)
    facts_leak = [str(f.get("text", "")) for f in
                  ((rec_leak.record.get("confirmed_facts") or []) if rec_leak else [])]
    check(all("请只按节点块" not in f for f in facts_leak),
          "fy_record 事实不含内部提示词", str(facts_leak))


def main() -> int:
    print(f"临时目录：{_TMP}")
    print(f"全局执行参数：MINDTRACE_DEFAULT_SCHOOL={get_settings().default_school}")
    try:
        t_config()
        t_route()
        t_dimension_pack()
        t_memory_patch()
        t_graph()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print("\n" + "=" * 60)
    if FAILS:
        print(f"失败 {len(FAILS)} 项：")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
