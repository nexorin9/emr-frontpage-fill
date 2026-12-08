"""金标准回归报告的 Markdown 渲染（数据在 eval_gold.py，这里只管排版）。

拆开是为了让评测脚本只管「跑判定、算指标」，渲染单独一处改，
不必在千行脚本里找字符串拼接。
"""

from __future__ import annotations

from typing import Any, Optional

#: 判定取值域（与 eval_gold.VERDICTS 一致；此处独立持有，避免循环导入）。
VERDICTS = ("filled", "absent", "failed", "manual")


def pct(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def num(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value:.3f}"


def render_markdown(report: dict[str, Any]) -> str:
    """把报告数据渲染成人读的 Markdown。"""
    thresholds = report.get("thresholds", {})
    tool = report["tool_level"]
    model = report["model_assisted"]
    coverage = report["coverage"]
    lines: list[str] = []
    add = lines.append

    add("# 金标准回归报告（任务 19）")
    add("")
    add(
        "> 数据源：`tests/gold/` 人工标注 60 条字段级判定 ｜ 生成命令：`python3 scripts/eval_gold.py` "
        "｜ 生成物：`reports/gold-matrix.md`、`reports/gold-matrix.json`"
    )
    add("")
    add(
        "本报告只跑人工标注 truth；生成集（压力集）不参与任何指标。"
        "判定走的是产品自己的路径：金标准病历包物化成真实形态文件 → `adapters/file_drop` 读成 "
        "`CasePackage` → `ToolRegistry` 调取材工具 → 字段级三态。"
    )
    add("")

    add("## 1. 一句话结论")
    add("")
    add(
        f"工具级（确定性规则集）precision **{num(tool['precision'])}**（门槛 ≥ {thresholds['precision']}）、"
        f"recall **{num(tool['recall'])}**（门槛 ≥ {thresholds['recall']}）、"
        f"拒判率 **{pct(tool['abstain_rate'])}**（门槛 ≥ {pct(thresholds['abstain_rate'])}）——"
        f"{'三项均达标' if _tool_thresholds_met(tool, thresholds) else '未全部达标，未达标项见第 5 节'}。"
    )
    add("")
    add(
        f"拒判集纯度 **{pct(tool['abstain_purity'])}**（门槛 ≥ {pct(thresholds['abstain_purity'])}）："
        f"产品共拒判 {tool['abstentions']} 条，其中与金标准**同态拒判**的只有 "
        f"{tool['genuine_abstentions']} 条；其余是「该取未取」（离院方式、病理诊断漏抽）"
        f"与「三态错配」（文书来源失败被写成 absent）—— 逐条整改指向见第 5 节。"
    )
    add("")
    add(
        f"三态错配 **{tool['state_mismatch']}** 条：来源取不出来时必须落 failed，"
        "不得写成「来源中确无」（CLAUDE.md「failed 绝不等于空值」）。"
    )
    add("")

    add("## 2. 口径定义")
    add("")
    add("| 指标 | 定义 |")
    add("|---|---|")
    add("| 命中（TP） | 金标准判 filled，且产品候选集**含**期望值 |")
    add("| 误填（FP） | 金标准判不自动取值，产品却给出了候选 |")
    add("| 漏判（FN） | 金标准判 filled，产品未给出候选，或候选里没有期望值 |")
    add("| 正确拒判（TN） | 金标准判不自动取值，产品也没给候选 |")
    add("| 三态错配 | 双方都拒判，但一态是 failed、另一态是 absent（failed ≠ absent） |")
    add("| 拒判率 | 实际拒判条数 ÷ 评测条数 |")
    add("| 拒判集纯度 | 拒判条数中「金标准也判为不自动取值、且三态一致」的占比 |")
    add("| 命中判据 | 取「候选集含期望值」而非「候选集等于期望值」：本产品出候选、人工确认，多一条同样有出处的候选属于交人工裁 |")
    add(
        "| 计分面（scored_verdict） | 每条标注按**它自己考的那一面**打分：取值类标注（R1 等）考「值取到了没有」；"
        "口径冲突类标注（R6）考「有没有把两套口径并列交人工」。两者是同一栏的两件事，揉成一个判定会互相顶掉 |"
    )
    add(
        "| 口径冲突的计分 | 口径冲突的包里，首页口径的取值**照样取得到**（值状态仍是 filled），"
        "产品同时把清单口径取值拦下、两值并列交人工 —— 清单取值类标注按 filled 计（值取对了），"
        "口径冲突类标注按 manual 计（没有自动择一） |"
    )
    add("| 规则集分层 | 工具级（确定性规则集）／模型辅助（R6、R7、R10，单独报，不混进工具级 precision）／未覆盖能力（不计入指标） |")
    add("| 评测面 | 产品能被问询到的栏位（见第 6 节能力表）；本轮无取证路径的栏位进未覆盖清单，不计入指标 |")
    add("")

    add("## 3. 分规则集指标")
    add("")
    add("| 规则集 | 名称 | 层级 | 条数 | TP | FP | FN | TN | precision | recall | 拒判率 | 依据 |")
    add("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for rule_id, data in report["rule_sets"].items():
        level = "工具级" if data["level"] == "tool" else "模型辅助"
        add(
            f"| {rule_id} | {data['name']} | {level} | {data['count']} | {data['tp']} | {data['fp']} | "
            f"{data['fn']} | {data['tn']} | {num(data['precision'])} | {num(data['recall'])} | "
            f"{pct(data['abstain_rate'])} | {data['basis']} |"
        )
    add("")
    add(
        "另有「严格相等」口径：候选集与期望值**完全相等**（不多不少）的条数记在 JSON 报告的 "
        "`exact_set_hit`，与命中率并排看 —— 例如 R7 其他诊断排序，金标准只列了两条，"
        "而结构化来源里还有一条同层诊断，命中但不相等。"
    )
    add("")
    add("| 层级 | 条数 | precision | recall | 拒判率 | 拒判集纯度 | 门槛判定 |")
    add("|---|---|---|---|---|---|---|")
    add(
        f"| 工具级 | {tool['total']} | {num(tool['precision'])} | {num(tool['recall'])} | "
        f"{pct(tool['abstain_rate'])} | {pct(tool['abstain_purity'])} | "
        f"{'precision/recall/拒判率达标' if _tool_thresholds_met(tool, thresholds) else '未达标项见第 5 节'} |"
    )
    add(
        f"| 模型辅助（R6/R7/R10，单独报） | {model['total']} | {num(model['precision'])} | "
        f"{num(model['recall'])} | {pct(model['abstain_rate'])} | {pct(model['abstain_purity'])} | "
        "按 spec 不并入工具级 precision |"
    )
    add("")

    add("## 4. 混淆矩阵（期望 × 实际）")
    add("")
    add("工具级：")
    add("")
    add("| 期望＼实际 | filled | absent | failed | manual |")
    add("|---|---|---|---|---|")
    for expected in VERDICTS:
        row = tool["confusion_matrix"].get(expected, {})
        cells = " | ".join(str(row.get(actual, 0)) for actual in VERDICTS)
        add(f"| {expected} | {cells} |")
    add("")
    add("模型辅助层（R6/R7/R10，单独报）：")
    add("")
    add("| 期望＼实际 | filled | absent | failed | manual |")
    add("|---|---|---|---|---|")
    for expected in VERDICTS:
        row = model["confusion_matrix"].get(expected, {})
        cells = " | ".join(str(row.get(actual, 0)) for actual in VERDICTS)
        add(f"| {expected} | {cells} |")
    add("")
    add(
        "工具级的 `manual` 列全空是事实：口径冲突（R6）与跨来源互斥（R14）按 spec 归模型辅助层，"
        "不并入工具级指标。模型辅助层的 `manual` 格子是口径冲突那几条 —— "
        "产品把两套口径并列交人工、在这一面上没有自动取值（R6 已由口径护栏实现）；"
        "R14（跨来源互斥）仍缺一致性比对，归口任务 25。"
    )
    add("")

    add("## 5. 误判明细（逐条写明须改哪条规则）")
    add("")
    misjudged = [i for i in report["items"] if i["category"] not in ("hit", "correct_abstain", "uncovered")]
    if not misjudged:
        add("本轮无误判条目。")
    else:
        add("| 标注 | 病例 | 栏位 | 规则集 | 期望 | 实际 | 类别 | 明细 |")
        add("|---|---|---|---|---|---|---|---|")
        for item in misjudged:
            add(
                f"| {item['annotation_id']} | {item['case_id']} | {item['field_name']} | {item['rule_set']} | "
                f"{item['expected_verdict']} | {item['actual_verdict']} | {item['category']} | "
                f"{item['detail']} |"
            )
        add("")
        add("逐条整改指向：")
        add("")
        for index, item in enumerate(misjudged, 1):
            reply = "；".join(item.get("notes", [])) or "（产品无回话）"
            add(f"{index}. **{item['annotation_id']}**（{item['rule_set']}）{item['fix_hint']}")
            add(f"   - 产品回话：{reply}")
    add("")

    add("## 6. 栏位能力表与未覆盖清单")
    add("")
    add("| 栏位 | 取证路径 | 要素处理器 |")
    add("|---|---|---|")
    for field_name, info in report["askable_fields"].items():
        add(f"| {field_name} | {info['path']} | {info['handler']} |")
    add("")
    uncovered = [i for i in report["items"] if i["category"] == "uncovered"]
    add(
        f"本轮评测覆盖 {coverage['evaluated']} / {coverage['gold_total']} 条；"
        f"未覆盖 {coverage['uncovered']} 条，涉及栏位：{'、'.join(coverage['uncovered_fields'])}"
        "（这些栏位产品本轮没有取证路径，不计入指标，但逐条列出，不藏）。"
    )
    add("")
    if uncovered:
        add("| 标注 | 病例 | 栏位 | 期望 | 产品实际 | 说明 |")
        add("|---|---|---|---|---|---|")
        for item in uncovered:
            add(
                f"| {item['annotation_id']} | {item['case_id']} | {item['field_name']} | "
                f"{item['expected_verdict']} | {item['actual_verdict']} | {item['detail']} |"
            )
    add("")

    add("## 7. 失败语义透传检查（failed ≠ absent）")
    add("")
    leaks = report["failed_source_leaks"]
    if not report["failed_source_transparency"]:
        add("本轮无整源失败的来源。")
    elif not leaks:
        add("所有整源失败的来源都对应到字段级 failed，失败语义没有被写成空值。")
    else:
        add("| 病例 | 失败来源 | 错误码 | 原因 | 落成 failed 的栏位 |")
        add("|---|---|---|---|---|")
        for row in leaks:
            add(
                f"| {row['case_id']} | {row['source_name']} | {row['error_code']} | {row['message']} | "
                "（无） |"
            )
        add("")
        add(
            "上表来源在产品里是**取不出来**，却没在任何栏位上落成 failed —— "
            "违反 CLAUDE.md「failed 绝不等于空值」，须在适配器与取材工具交界处补透传。"
        )
    add("")

    add("## 8. 编排侧（两节点编排跑 30 份病历包）")
    add("")
    converged = sum(1 for row in report["orchestration"] if row["converged"])
    add(f"收敛 {converged} / {len(report['orchestration'])} 份。")
    add("")
    add("| 病例 | 收敛 | 轮次 | 工具调用 | 候选数 | 备注 |")
    add("|---|---|---|---|---|---|")
    for row in report["orchestration"]:
        note = row.get("error", "")
        add(
            f"| {row['case_id']} | {'是' if row['converged'] else '否'} | {row['rounds'] or '-'} | "
            f"{row['tool_calls'] or '-'} | {row['candidates'] or '-'} | {note} |"
        )
    add("")

    add("## 9. 口径与已知局限")
    add("")
    add(
        "- 金标准是人工手写的脱敏教学样例，不是真实医院导出包（见 `tests/gold/PROVENANCE.md`）；"
        "本报告的指标是**夹具级**指标，不得当作真实院感准确率对外声称。"
    )
    add(
        "- 命中判据取「候选集含期望值」，与「严格相等」口径有差：本报告另给每条规则的"
        "`exact_set_hit`（严格相等条数），两者一起看才不误读（见 JSON 报告）。"
    )
    add(
        "- 「该取未取」（漏抽）与「误填」（不该填却填了）性质不同：前者是能力缺口，"
        "后者是责任边界越界，本报告分列，不合并成一个数字。"
    )
    return "\n".join(lines) + "\n"


def _tool_thresholds_met(tool: dict[str, Any], thresholds: dict[str, Any]) -> bool:
    """spec 点名的三道门槛：precision / recall / 拒判率。"""
    precision = tool["precision"]
    recall = tool["recall"]
    if precision is None or recall is None:
        return False
    return (
        precision >= thresholds["precision"]
        and recall >= thresholds["recall"]
        and tool["abstain_rate"] >= thresholds["abstain_rate"]
    )
