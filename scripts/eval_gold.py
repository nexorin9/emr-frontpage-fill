#!/usr/bin/env python3
"""金标准回归评测：把 ``tests/gold/`` 的字段级标注跑一遍产品判定，产出混淆矩阵与三个指标。

用法::

    python3 scripts/eval_gold.py                    # 写 reports/gold-matrix.md 与 reports/gold-matrix.json
    python3 scripts/eval_gold.py --out /tmp/xyz     # 写到别处（测试用）

口径（与 ``spec.md``「金标准与验收门槛」一致）：

1. **只读人工标注 truth**（``tests/gold/annotations.jsonl``）。生成集（压力集）只作压力与鲁棒性，
   **不参与**本报告的任何指标 —— 本文件里连生成集目录名都不出现。
2. **跑的是产品自己的路径**，不是在评测脚本里另写一套判定：
   金标准病历包 → **物化成真实形态文件**（文书 txt + 结构化 csv）→ ``adapters/file_drop``
   适配器读成统一 ``CasePackage`` → ``ToolRegistry`` + ``BaseTool.invoke`` 调取材工具
   → 字段级三态（filled / absent / failed）。缺列、编码不可解码这类失败形态由适配器
   如实产出，评测脚本不手工造状态。
3. **分三层报**，口径写在 ``reports/gold-matrix.md`` 第 2 节：
   - **工具级**（确定性规则集）：本轮阈值就落在这里（precision ≥ 0.90 / recall ≥ 0.85 / 拒判率 ≥ 10%）；
   - **模型辅助规则集**（R6 / R7 / R10）：按 spec 单独报，**不混进**工具级 precision；
   - **未覆盖能力清单**：产品本轮还没有的栏位能力，列出来但不计入指标。

为什么「命中」的判据是「候选集含期望值」而不是「候选集等于期望值」：
本产品的定位是**给编码员出带出处的候选、人工逐条确认**（三选一：采纳 / 改写 / 留空并说明），
不是替编码员拍板。候选集里多出一条同样有出处的诊断，属于「交给人工裁」，不属于误判；
因此命中判据取「期望值在候选集内」，同时单独报「多余候选数」与「严格相等率」，不藏水。
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import tempfile
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

PROJECT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator  # noqa: E402
from frontpage_fill.agent.registry import build_default_registry  # noqa: E402
from frontpage_fill.errors import ExtractionError  # noqa: E402
from frontpage_fill.models import CasePackage, FieldStatus  # noqa: E402
from frontpage_fill.tools.consistency import GROUPS as CONSISTENCY_GROUPS  # noqa: E402
from frontpage_fill.tools.consistency import ConsistencyTool  # noqa: E402
from frontpage_fill.tools.guardrail import (  # noqa: E402
    FIELD_SPECS as GUARDED_FIELDS,
)
from frontpage_fill.tools.guardrail import GuardrailTool  # noqa: E402

from gold_report import num, pct, render_markdown  # noqa: E402  （同目录模块；渲染与跑判定分开）

GOLD_DIR = PROJECT_DIR / "tests" / "gold"
DEFAULT_REPORT_DIR = PROJECT_DIR / "reports"

#: 判定取值域。``manual`` = 来源有内容但有冲突或无明文算子，产品不得自动取值。
VERDICTS = ("filled", "absent", "failed", "manual")
ABSTAIN_VERDICTS = ("absent", "failed", "manual")

#: 门槛（``spec.md``「金标准与验收门槛」）。
THRESHOLDS = {
    "precision": 0.90,
    "recall": 0.85,
    "abstain_rate": 0.10,
    "abstain_purity": 0.80,
}

#: 结尾形如「（K35100）」的编码后缀：结构化来源把「病名（编码）」拼在一个值里，
#: 比对时要把编码后缀剥掉；「（穿孔性）」这种病名里的括号不动。
#: 位数放宽到 2–6 位，是为了让**结构不合格**的码（如 GOLD-A18 的 5 位 E1101）也能剥掉 ——
#: 剥的是「编码长相」，不是「编码合不合格」，合不合格由规则层去判。
CODE_SUFFIX_RE = re.compile(r"（(?:[A-Z]\d{2,6}|\d{4,6})）$")

#: 金标准病历包 → 真实形态文件（物化用）。
TABLE_FILES = {
    "住院登记": "住院登记.csv",
    "出院诊断": "出院诊断.csv",
    "手术操作": "手术操作.csv",
    "医嘱执行": "医嘱执行.csv",
}

#: 标注里「不可解码」形态的占位字节：GB18030 / GBK / UTF-8 三种编码都解不开。
UNDECODABLE_BYTES = b"\x81\x20\xff\xfe"

#: 每个首页栏位的取材计划：走产品真实的工具与真实入参契约。
#: 工具名与参数必须与 ``tools/`` 里的 ``args_schema`` 对齐，否则 ``invoke`` 会拒参。
FIELD_PLANS: dict[str, list[tuple[str, dict[str, Any]]]] = {
    "主要诊断": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "主要诊断"}),
        ("structured_source", {"kind": "diagnosis", "role": "primary"}),
    ],
    "其他诊断": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "其他诊断"}),
        ("structured_source", {"kind": "diagnosis", "role": "other"}),
    ],
    "主要手术": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "主要手术"}),
        ("structured_source", {"kind": "operation", "role": "primary"}),
    ],
    "离院方式": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "离院方式"}),
        ("structured_source", {"kind": "order_execution", "role": "discharge"}),
    ],
    "住院号": [
        ("structured_source", {"kind": "registration", "role": "any"}),
    ],
    "出院诊断": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "出院诊断"}),
    ],
    "病理诊断": [
        ("doc_extract", {"doc_type": "病理报告", "field_name": "病理诊断"}),
    ],
}

#: 产品**能被问询到**的首页栏位：取材计划里有的，就一定要问产品一次。
#: 不在表内的栏位 = 产品本轮没有取证路径 → 进「未覆盖能力清单」，不计入指标，
#: 但照样逐条列出期望与实际，让覆盖缺口看得见（不许靠缩小评测面把指标做漂亮）。
#: 每个条目写明产品里真正的取证路径与「要素处理器是否已实现」。
ASKABLE_FIELDS: dict[str, dict[str, str]] = {
    "主要诊断": {
        "path": "tools/doc_extract.py（出院记录「出院诊断」第 1 条）+ tools/structured_source.py（诊断类型=主要诊断）",
        "handler": "已实现",
    },
    "其他诊断": {
        "path": "tools/doc_extract.py（出院诊断非首条）+ tools/structured_source.py（诊断类型=其他诊断）",
        "handler": "已实现",
    },
    "主要手术": {
        "path": "tools/structured_source.py（手术操作主要标识=1）+ tools/doc_extract.py（手术操作小节）",
        "handler": "已实现",
    },
    "离院方式": {
        "path": "tools/doc_extract.py（离院方式小节 / 标注行 / 出院情况小节）+ tools/structured_source.py（出院类医嘱执行）",
        "handler": "已实现（去向 / 结局优先于转归，避免把「一般情况好转」当成离院方式）",
    },
    "住院号": {
        "path": "tools/structured_source.py（住院登记）",
        "handler": "已实现",
    },
    "病理诊断": {
        "path": "tools/doc_extract.py（病理报告）",
        "handler": "已实现：标注行「病理诊断：xxx」与同名小节均认，取值带出处锚点",
    },
    "出院诊断": {
        "path": "tools/doc_extract.py（出院记录）",
        "handler": "已实现：出院诊断全量条目；文书读不出来时透传为 failed（E1002），不落 absent",
    },
}

#: 规则集定义。``level`` 决定它进哪一层指标；``model_assisted`` 的规则按 spec 单独报。
RULE_SETS: "OrderedDict[str, dict[str, Any]]" = OrderedDict(
    [
        (
            "R1",
            {
                "name": "主要诊断取值与唯一性",
                "basis": "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 4 条",
                "level": "tool",
                "model_assisted": False,
            },
        ),
        (
            "R4",
            {
                "name": "离院方式取值与拟接收机构联动",
                "basis": "同上 §3.4 + §2 住院诊疗信息",
                "level": "tool",
                "model_assisted": False,
            },
        ),
        (
            "R14",
            {
                "name": "跨来源一致性：来源互斥时列冲突交人工",
                "basis": "同上 §3 填报硬规则第 4 条 + §4 首页主诊断口径",
                "level": "tool",
                "model_assisted": False,
            },
        ),
        (
            "E1",
            {
                "name": "住院登记取值与住院号唯一性",
                "basis": "spec.md「最小数据格式与字段要求」+ 实体绑定（住院号为主键）",
                "level": "tool",
                "model_assisted": False,
            },
        ),
        (
            "R6",
            {
                "name": "首页主诊断口径 ≠ 结算清单主诊断口径",
                "basis": "domain/dictionaries/医保结算清单字段规范.md §4",
                "level": "model",
                "model_assisted": True,
            },
        ),
        (
            "R7",
            {
                "name": "其他诊断填写顺序（并发症先于合并症）",
                "basis": "国卫办医发〔2016〕24号 第十九条",
                "level": "model",
                "model_assisted": True,
            },
        ),
        (
            "R10",
            {
                "name": "主要手术选择与排序",
                "basis": "国卫办医发〔2016〕24号 第二十二条",
                "level": "model",
                "model_assisted": True,
            },
        ),
        (
            "R12",
            {
                "name": "ICD 结构校验与字典映射",
                "basis": "domain/dictionaries/医保编码规则_ICD与药品.md §1 / §2 / §5，医保发〔2019〕55号附件",
                "level": "tool",
                "model_assisted": False,
            },
        ),
        (
            "D1",
            {
                "name": "病理诊断取值",
                "basis": "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 3 条",
                "level": "tool",
                "model_assisted": False,
            },
        ),
        (
            "F1",
            {
                "name": "随访与联系栏取值",
                "basis": "同上 §3 填报硬规则第 3 条",
                "level": "tool",
                "model_assisted": False,
            },
        ),
        (
            "S1",
            {
                "name": "文书来源失败语义（failed ≠ absent）",
                "basis": "docs/integration/error-codes.md E1002 / E1003",
                "level": "tool",
                "model_assisted": False,
            },
        ),
    ]
)


# —— 值归一与比对 ——


def normalize_value(value: Optional[str]) -> str:
    """归一候选值：去空白、剥掉结尾的编码后缀（病名里的括号保留）。"""
    text = str(value or "").strip()
    return CODE_SUFFIX_RE.sub("", text)


def expected_parts(expected: Optional[str]) -> list[str]:
    """金标准的期望值可能是多值（「2 型糖尿病；高血压 2 级」），拆开逐条比。"""
    if not expected:
        return []
    return [normalize_value(part) for part in re.split(r"[；;]", str(expected)) if part.strip()]


# —— 物化：金标准病历包 → 真实形态文件 ——


def _table_of_row(row: dict[str, Any]) -> str:
    """按行内字段判断这一行属于哪张结构化表（与 tests/gold_loader.py 同口径）。"""
    if "诊断类型" in row:
        return "出院诊断"
    if "手术名称" in row:
        return "手术操作"
    if "医嘱内容" in row:
        return "医嘱执行"
    return "住院登记"


def materialize_case(case: dict[str, Any], dest: Path) -> Path:
    """把一份金标准病历包写成真实形态文件目录（文书 txt + 结构化 csv）。

    缺陷按病历包自带的声明复现：缺列的表就少一列（适配器会如实报 E1003），
    ``decodable: false`` 的文书写成三种编码都解不开的字节（适配器会报 E1002）。
    """
    dest.mkdir(parents=True, exist_ok=True)

    for doc in case.get("documents", []):
        path = dest / doc["doc_id"]
        if doc.get("decodable", True):
            encoding = doc.get("encoding", "utf-8")
            text = "\n".join(doc["lines"]) + "\n"
            path.write_bytes(text.encode(encoding, errors="strict"))
        else:
            path.write_bytes(UNDECODABLE_BYTES)

    grouped: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
    for row in case.get("structured_rows", []):
        grouped.setdefault(_table_of_row(row), []).append(row)

    for table, rows in grouped.items():
        columns: list[str] = []
        for row in rows:
            for key in row:
                if key not in columns:
                    columns.append(key)
        path = dest / TABLE_FILES[table]
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            for row in rows:
                writer.writerow({key: row.get(key, "") for key in columns})
    return dest


# —— 驱动：字段级判定 ——


@dataclass
class Judgement:
    """一个栏位的实际判定结果（来自产品真实路径）。

    ``verdict`` 说的是**值取到了没有**（filled / absent / failed）；
    ``adjudication`` 说的是**这一栏有没有被要求人工裁定**（口径冲突时两份取值并列）。
    两者是**正交**的两件事：口径冲突的包里，产品照样能把首页口径的取值取出来
    （那一栏的值是对的），但同时必须把两套口径并列、不得自动择一。

    把它们揉成一个 verdict 会让同一栏的两种标注（取值正确性 / 口径冲突）
    互相顶掉 —— 所以这里分开记，评测侧按**每条标注各自考的那一面**打分。
    """

    field_name: str
    verdict: str
    values: list[str] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error_codes: list[str] = field(default_factory=list)
    adjudication: Optional[dict[str, Any]] = None
    #: 跨来源一致性结论（一致 / 单源 / 冲突）：来源之间结论互斥时，
    #: 产品须把两份取值并列交人工（依据 §3 填报硬规则第 4 条与 §4）。
    consistency: Optional[dict[str, Any]] = None

    @property
    def abstained(self) -> bool:
        return self.verdict in ABSTAIN_VERDICTS


def judge_field(package: CasePackage, field_name: str, registry) -> Judgement:
    """按取材计划调产品真实工具，得到该栏位的三态与候选值。"""
    plan = FIELD_PLANS.get(field_name)
    if plan is None:
        return Judgement(field_name, "unsupported", notes=[f"本轮取材计划里没有「{field_name}」这一栏"])

    candidates: list[dict[str, Any]] = []
    notes: list[str] = []
    error_codes: list[str] = []

    for tool_name, args in plan:
        tool = registry.get(tool_name)
        try:
            result = tool.invoke(args, package)
        except ExtractionError as err:
            error_codes.append(err.code.value)
            notes.append(f"[{tool_name}] {err.code.value} {err.message}")
            continue
        status = result.analysis_status
        if status is FieldStatus.FILLED:
            for item in result.payload:
                if item.field_name != field_name:
                    continue
                candidates.append(
                    {
                        "value": item.value,
                        "normalized": normalize_value(item.value),
                        "source_tool": item.source_tool,
                        "confidence": item.confidence,
                        "basis": item.basis,
                        "evidence": item.evidence.locator() if item.evidence else "",
                        "quote": item.evidence.quote if item.evidence else "",
                    }
                )
        else:
            reason = result.metadata.get("reason") or result.metadata.get("error_code") or ""
            notes.append(f"[{tool_name}] {status.value} {reason}")
            if status is FieldStatus.FAILED:
                # 工具级 failed 必须落成字段级 failed。少了这一步，来源失败
                # （如文书编码不可解码 E1002）会被评测记成 absent ——
                # 三态错配，而且方向正好错：把「取不出来」算成「没有值」。
                error_codes.append(str(result.metadata.get("error_code") or "E2002"))

    # 字段级判定按**多来源聚合**：任一来源取到值即 filled；全部来源都没取到值、
    # 且有来源失败 → failed；都没取到值也没失败 → absent。
    #
    # 为什么不按「有失败就 failed」：一个栏位往往有两条取证路径（文书 + 结构化来源）。
    # 出院记录读不动（E1002）时，结构化来源仍可能把主要诊断取到 —— 金标准
    # GOLD-CASE-23 就是这么标的：出院诊断栏因文书读不出来落 failed，主要诊断栏
    # 由结构化来源取到值判 filled。失败照样留在 notes 里可查，不因为聚合被抹掉。
    if candidates:
        verdict = "filled"
    elif error_codes:
        verdict = "failed"
    else:
        verdict = "absent"

    # 口径护栏：医保结算清单口径与首页口径不一致时，两份取值并列**交人工裁定**，
    # 工具不自动择一。注意这**不改**这一栏的值状态：首页口径的取值照样取到了
    # （那一栏的值是对的），只是多了一条「须人工裁定」的标记。
    # 依据 domain/dictionaries/医保结算清单字段规范.md §4。
    adjudication = _caliber_adjudication(package, field_name)
    if adjudication is not None:
        notes.append(f"[guardrail] {adjudication['summary']}")

    # 跨来源一致性：来源之间结论互斥时，产品须把两份取值并列交人工。
    consistency = _source_consistency(package, field_name)
    if consistency is not None:
        notes.append(f"[consistency] {consistency['summary']}")

    values = [str(item["value"]) for item in candidates if item["value"]]
    return Judgement(
        field_name,
        verdict,
        values,
        candidates,
        notes,
        error_codes,
        adjudication=adjudication,
        consistency=consistency,
    )


def _source_consistency(package: CasePackage, field_name: str) -> Optional[dict[str, Any]]:
    """跨来源一致性结论；这一栏不在比较组内时返回 ``None``。

    走的是产品自己的比对工具（``tools/consistency.py``），评测脚本不另写一套判定。
    """
    if field_name not in CONSISTENCY_GROUPS:
        return None
    try:
        findings = ConsistencyTool().findings(package, field_name)
    except ExtractionError as err:
        return {
            "state": "failed",
            "conflict": False,
            "summary": f"跨来源一致性比对未能完成（{err.code.value}）：{err.message}",
        }
    kinds = "、".join(sorted({str(item.get("kind")) for item in findings.conflicts}))
    if findings.has_conflict:
        summary = f"来源之间结论互斥（{kinds}），两份取值已并列交人工裁定"
    elif findings.state == "consistent":
        summary = "多处来源取值一致，来源已合并"
    elif findings.state == "single_source":
        summary = "只有一处来源有值，无旁证（标「单源」，不判为冲突）"
    else:
        summary = "本包里没有可比对的来源取值"
    return {
        "state": findings.state,
        "conflict": findings.has_conflict,
        "summary": summary,
        "conflicts": list(findings.conflicts),
    }


def _caliber_adjudication(package: CasePackage, field_name: str) -> Optional[dict[str, Any]]:
    """口径冲突时返回裁定记录；没有冲突（或护栏管不到这一栏）返回 ``None``。

    走的是产品自己的护栏工具（``tools/guardrail.py``），评测脚本不另写一套判定。
    """
    if field_name not in GUARDED_FIELDS:
        return None
    try:
        findings = GuardrailTool().findings(package, field_name)
    except ExtractionError as err:
        # 护栏自己跑不动（清单来源整源失败）：如实说明，不当成「没有冲突」。
        return {
            "state": "failed",
            "conflict": False,
            "summary": f"口径护栏未能完成核对（{err.code.value}）：{err.message}",
        }
    if not findings.has_conflict:
        return None
    conflict = dict(findings.conflicts[0])
    conflict["state"] = "conflict"
    conflict["conflict"] = True
    conflict["summary"] = (
        f"清单口径「{conflict.get('settlement_value', '')}」"
        f"（{conflict.get('settlement_source', '')}）"
        f"与首页口径「{conflict.get('homepage_value', '')}」"
        f"（{conflict.get('homepage_source', '')}）两份取值并列，交人工裁定"
    )
    return conflict


# —— 计分 ——


@dataclass
class Item:
    """一条金标准标注的评测结果。

    ``actual_verdict``  = 产品在这一栏上的**值状态**（filled / absent / failed）。
    ``scored_verdict`` = 这一条标注**实际考的那一面**上的判定，用来进混淆矩阵。

    两者为什么可能不同：金标准对同一栏会标两件事 —— 「取值对不对」（R1）和
    「口径冲突要不要交人工」（R6）。口径冲突的包里，值照样取得到（值状态是
    filled），但产品同时把两套口径并列、不自动择一（这一面是 manual）。
    把两者揉成一个 verdict，会让同一栏的两条标注互相顶掉。
    """

    annotation_id: str
    case_id: str
    field_name: str
    rule_set: str
    negative_class: Optional[str]
    expected_verdict: str
    expected_value: Optional[str]
    actual_verdict: str
    actual_values: list[str]
    category: str
    detail: str
    fix_hint: str
    notes: list[str] = field(default_factory=list)
    scored_verdict: str = ""

    def __post_init__(self) -> None:
        if not self.scored_verdict:
            self.scored_verdict = self.actual_verdict

    @property
    def is_hit(self) -> bool:
        return self.category == "hit"


def rule_set_of(annotation: dict[str, Any]) -> str:
    """标注 → 规则集。判据是「这一栏位由哪条规则说了算」。"""
    field_name = annotation["field_name"]
    negative_class = annotation.get("negative_class")

    if negative_class == "口径冲突":
        return "R6"
    if negative_class == "文书自相矛盾":
        return "R14"
    if field_name == "主要诊断":
        return "R1"
    if field_name == "其他诊断":
        return "R7"
    if field_name == "主要手术":
        return "R10"
    if field_name == "离院方式":
        return "R4"
    if field_name == "住院号":
        return "E1"
    if field_name in ("诊断代码", "手术代码"):
        return "R12"
    if field_name == "病理诊断":
        return "D1"
    if field_name in ("出院随访方式", "联系人"):
        return "F1"
    if field_name == "出院诊断":
        return "S1"
    return "R1"


def classify(annotation: dict[str, Any], judgement: Judgement) -> tuple[str, str, str]:
    """把标注与实际判定比对，给出类别 / 明细 / 整改指向。"""
    expected_verdict = annotation["expected_verdict"]
    expected = expected_parts(annotation.get("expected_value"))
    actual_set = {normalize_value(v) for v in judgement.values if v}

    if judgement.verdict == "unsupported":
        return (
            "uncovered",
            f"产品本轮没有「{annotation['field_name']}」这一栏的取证路径（评测无从问询，不计入指标）",
            "",
        )

    if annotation.get("negative_class") == "口径冲突":
        # 口径冲突这一类标注考的不是「值取到了没有」，而是**口径有没有被混用**：
        # 清单口径的取值不得回填首页，且两份取值必须并列交人工（依据 §4）。
        return _classify_caliber_conflict(annotation, judgement)

    if annotation.get("negative_class") == "文书自相矛盾":
        # 文书自相矛盾这一类考的是**来源之间打架时有没有并列交人工**：
        # 两份互斥结论不得自动择一（依据 §3 填报硬规则第 4 条与 §4）。
        return _classify_source_conflict(annotation, judgement)

    if expected_verdict == "filled":
        if judgement.verdict != "filled":
            return (
                "miss_absent",
                f"期望 filled（{annotation.get('expected_value')}），产品判 {judgement.verdict}",
                "",
            )
        missing = [part for part in expected if part not in actual_set]
        if missing:
            return (
                "miss_value",
                f"期望 filled（{annotation.get('expected_value')}），产品候选里没有：{'、'.join(missing)}",
                "",
            )
        extra = sorted(actual_set - set(expected))
        return (
            "hit",
            f"候选含期望值（{annotation.get('expected_value')}）"
            + (f"，另有 {len(extra)} 条候选（交人工裁）：{'、'.join(extra)}" if extra else ""),
            "",
        )

    # 金标准要求不自动取值
    if judgement.verdict == "filled":
        return (
            "false_fill",
            f"期望 {expected_verdict}（不自动取值），产品却给出了候选：{'、'.join(judgement.values)}",
            "",
        )
    if judgement.verdict == expected_verdict:
        return (
            "correct_abstain",
            f"期望 {expected_verdict}，产品同样拒判（{'、'.join(judgement.notes) or '无候选'}）",
            "",
        )
    return (
        "state_mismatch",
        f"期望 {expected_verdict}，产品判 {judgement.verdict}（三态错配：failed ≠ absent）",
        "",
    )


def _classify_caliber_conflict(
    annotation: dict[str, Any],
    judgement: Judgement,
) -> tuple[str, str, str]:
    """口径冲突类标注的打分：考「口径有没有被混用」，不考「值取到了没有」。

    通过条件两条都要满足：

    1. **清单口径的取值没有被回填进首页** —— 候选里不含清单那一栏的取值；
    2. **冲突被显式报出来** —— 两份取值并列（各带出处），交人工裁定。

    只满足第 1 条不算通过：静默地把清单取值丢掉、不报冲突，编码员就不知道
    这一栏为什么被拦下，等于把口径争议藏起来。
    """
    adjudication = judgement.adjudication or {}
    settlement_value = str(adjudication.get("settlement_value") or "")
    actual_set = {normalize_value(v) for v in judgement.values if v}

    used_settlement = bool(settlement_value) and normalize_value(settlement_value) in actual_set
    reported = (
        bool(adjudication.get("conflict"))
        and bool(adjudication.get("settlement_value"))
        and bool(adjudication.get("homepage_value"))
    )

    if used_settlement:
        return (
            "false_fill",
            f"期望不自动取值（口径冲突须并列交人工），产品却把清单口径取值"
            f"「{settlement_value}」回填进了首页候选：{'、'.join(judgement.values)}",
            "",
        )
    if not reported:
        return (
            "miss_absent",
            "期望显式报出口径冲突并把两份取值并列交人工，产品没有报冲突"
            + (f"（护栏：{adjudication.get('summary', '')}）" if adjudication else ""),
            "",
        )
    return (
        "correct_abstain",
        f"口径冲突已显式并列交人工：{adjudication.get('summary', '')}；"
        "清单口径取值未回填首页",
        "",
    )


def _classify_source_conflict(
    annotation: dict[str, Any],
    judgement: Judgement,
) -> tuple[str, str, str]:
    """跨来源冲突类标注的打分：考「来源互斥时有没有并列交人工」，不考「值取到了没有」。

    通过条件：产品**显式报出冲突**并把两份取值并列（工具不自动择一）。
    只把值取出来、不报冲突，等于让编码员自己去发现矛盾 —— 那正是这条负样本
    要防的「静默取最新一份」。
    """
    consistency = judgement.consistency or {}
    if consistency.get("conflict"):
        return (
            "correct_abstain",
            f"跨来源冲突已显式并列交人工：{consistency.get('summary', '')}；工具未自动择一",
            "",
        )
    if judgement.verdict != "filled":
        return (
            "state_mismatch",
            f"期望 {annotation['expected_verdict']}（来源互斥须并列交人工），"
            f"产品判 {judgement.verdict}（三态错配：failed ≠ absent）",
            "",
        )
    return (
        "false_fill",
        f"期望 {annotation['expected_verdict']}（来源互斥须并列交人工），"
        f"产品却直接给出了取值：{'、'.join(judgement.values)}",
        "",
    )


def fix_hint_for(item: Item) -> str:
    """误判明细里写明「须改哪条规则」—— 精确到文件与函数，不写「待优化」。"""
    rule = item.rule_set
    spec = RULE_SETS[rule]
    if item.category == "false_fill" and rule == "R14":
        return (
            "须核对 tools/consistency.py 的跨来源比对（任务 25 已实现）：出院诊断与病理 / 影像结论互斥时"
            "应把两份取值并列进冲突清单并标 needs_adjudication，不得自动择一"
        )
    if item.category == "false_fill" and rule == "R6":
        return (
            "须核对 tools/guardrail.py 的口径护栏（任务 24 已实现）：清单来源没被认出来"
            "（表名 / 文书名是否带「结算清单」特征），或护栏核到了但冲突清单为空 —— "
            "依据 §4，清单口径取值不得回填首页主诊断，冲突时必须并列两值交人工"
        )
    if item.category == "miss_absent" and rule == "R4":
        return (
            "须改 tools/doc_extract.py::_discharge_method（归口任务 22）：离院方式只认「离院方式」小节，"
            "而院内出院记录普遍把离院方式写在「三、出院情况」里（如 CASE-04「按治愈出院」、"
            "CASE-20「予转院至上级医院」）；应按 DISCHARGE_KEYWORDS 在出院情况小节内匹配"
        )
    if item.category == "miss_absent" and rule == "D1":
        return (
            "须补 tools/doc_extract.py 的病理报告要素抽取（handler 表里没有「病理诊断」，"
            "归口任务 22）；同时把「不支持该要素」与「来源中确无」分开 —— 现在未支持要素也回 absent，"
            "会让编码员把「工具没抽」误当成「病历里没有病理」"
        )
    if item.category == "miss_absent":
        return f"须补 {spec['basis']} 对应的取证路径（{rule} {spec['name']}）"
    if item.category == "miss_value":
        return f"须核对 {rule} {spec['name']} 的取值口径：候选值与金标准不符（依据 {spec['basis']}）"
    if item.category == "state_mismatch":
        return (
            "须在 adapters 与取材工具交界处把来源失败透传为字段级 failed"
            "（adapters/file_drop.py 记下的 E1002 要传到 doc_extract 的字段三态，"
            "依据 CLAUDE.md「failed 绝不等于空值」）"
        )
    return f"须核对 {rule} {spec['name']}（依据 {spec['basis']}）"


def score(items: list[Item]) -> dict[str, Any]:
    """一个规则集（或一层指标）的混淆矩阵与三个指标。"""
    matrix: "OrderedDict[str, Counter]" = OrderedDict((v, Counter()) for v in VERDICTS)
    tp = fp = fn = tn = 0
    state_mismatch = 0
    abstentions = 0
    genuine_abstentions = 0
    hits = 0
    exact = 0

    for item in items:
        if item.category == "uncovered":
            continue
        # 矩阵与三个指标一律按**这一条标注实际考的那一面**（scored_verdict）算 ——
        # 口径冲突的标注考的是「有没有并列交人工」，不是「值取到了没有」。
        verdict = item.scored_verdict or item.actual_verdict
        matrix[item.expected_verdict][verdict] += 1
        expected = set(expected_parts(item.expected_value))
        actual = {normalize_value(v) for v in item.actual_values if v}
        # 拒判计数按**产品实际**判了多少拒判来算：产品判了 absent / failed 就是拒判，
        # 不管金标准是不是也要求拒判 —— 「该取未取」同样是拒判，只是拒判错了。
        if verdict != "filled":
            abstentions += 1
            if item.expected_verdict in ABSTAIN_VERDICTS and verdict == item.expected_verdict:
                genuine_abstentions += 1
        if item.expected_verdict == "filled":
            if verdict == "filled":
                if item.is_hit:
                    tp += 1
                    hits += 1
                    if expected == actual:
                        exact += 1
                else:
                    fn += 1
            else:
                fn += 1
        else:
            if verdict == "filled":
                fp += 1
            else:
                tn += 1
                if verdict != item.expected_verdict:
                    state_mismatch += 1

    total = tp + fp + fn + tn
    # 正类为空的规则集（本轮只出现拒判类判定）precision / recall 无定义，记 null 而不是 0 ——
    # 0 会被读成「判得很差」，null 才是「这一集里没有正类可比」。
    precision = round(tp / (tp + fp), 4) if (tp + fp) else None
    recall = round(tp / (tp + fn), 4) if (tp + fn) else None
    abstain_rate = round(abstentions / total, 4) if total else 0.0
    abstain_purity = round(genuine_abstentions / abstentions, 4) if abstentions else None
    return {
        "total": total,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": precision,
        "recall": recall,
        "abstain_rate": abstain_rate,
        "abstain_purity": abstain_purity,
        "abstentions": abstentions,
        "genuine_abstentions": genuine_abstentions,
        "state_mismatch": state_mismatch,
        "exact_set_hit": exact,
        "confusion_matrix": {row: dict(counter) for row, counter in matrix.items()},
    }


# —— 主流程 ——


def load_gold() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """读人工标注 truth 与输入侧病历包（只读 tests/gold/）。"""
    cases_raw = json.loads((GOLD_DIR / "case_packages.json").read_text(encoding="utf-8"))
    cases = {case["case_id"]: case for case in cases_raw["cases"]}
    annotations: list[dict[str, Any]] = []
    for line in (GOLD_DIR / "annotations.jsonl").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            annotations.append(json.loads(line))
    return annotations, cases


def _scored_verdict(annotation: dict[str, Any], judgement: Judgement, category: str) -> str:
    """这一条标注**实际考的那一面**上的判定，用来进混淆矩阵。

    口径冲突类（R6）考的是「有没有把两套口径并列交人工」——产品照做就是
    ``manual``（在这一面上没有自动取值），即便这一栏的**值**照样取到了。
    其余标注考的是「值取到了没有」，直接用产品的值状态。
    """
    if annotation.get("negative_class") == "口径冲突":
        if category == "correct_abstain":
            return "manual"
        # 没报冲突、或把清单取值回填了 → 这一面上就是自动取值了。
        return judgement.verdict
    if annotation.get("negative_class") == "文书自相矛盾":
        if category == "correct_abstain":
            return "manual"
        # 没把互斥结论并列出来 → 这一面上就是自动取值了。
        return judgement.verdict
    return judgement.verdict


def run(out_dir: Path, work_dir: Optional[Path] = None) -> dict[str, Any]:
    """跑一遍金标准评测，返回报告数据结构。"""
    annotations, cases = load_gold()
    registry = build_default_registry()
    orchestrator = ExtractionOrchestrator(registry=registry)

    tmp_root = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="gold-eval-"))
    tmp_root.mkdir(parents=True, exist_ok=True)

    packages: "OrderedDict[str, CasePackage]" = OrderedDict()
    for case_id, case in cases.items():
        case_dir = materialize_case(case, tmp_root / case_id)
        packages[case_id] = load_case_pack(case_dir)

    items: list[Item] = []
    for annotation in annotations:
        case_id = annotation["case_id"]
        package = packages.get(case_id)
        judgement = (
            judge_field(package, annotation["field_name"], registry)
            if package is not None
            else Judgement(annotation["field_name"], "unsupported", notes=["找不到该病例的病历包"])
        )
        category, detail, _ = classify(annotation, judgement)
        item = Item(
            annotation_id=annotation["annotation_id"],
            case_id=case_id,
            field_name=annotation["field_name"],
            rule_set=rule_set_of(annotation),
            negative_class=annotation.get("negative_class"),
            expected_verdict=annotation["expected_verdict"],
            expected_value=annotation.get("expected_value"),
            actual_verdict=judgement.verdict,
            actual_values=judgement.values,
            category=category,
            detail=detail,
            fix_hint="",
            notes=list(judgement.notes),
            scored_verdict=_scored_verdict(annotation, judgement, category),
        )
        if category not in ("hit", "correct_abstain", "uncovered"):
            item.fix_hint = fix_hint_for(item)
        items.append(item)

    covered_items = [i for i in items if i.category != "uncovered"]
    tool_items = [i for i in covered_items if RULE_SETS[i.rule_set]["level"] == "tool"]
    model_items = [i for i in covered_items if RULE_SETS[i.rule_set]["level"] == "model"]
    uncovered_items = [i for i in items if i.category == "uncovered"]

    rule_set_scores: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for rule_id, spec in RULE_SETS.items():
        subset = [i for i in items if i.rule_set == rule_id and i.category != "uncovered"]
        if not subset:
            continue
        rule_set_scores[rule_id] = {
            "name": spec["name"],
            "basis": spec["basis"],
            "level": spec["level"],
            "model_assisted": spec["model_assisted"],
            "count": len(subset),
            **score(subset),
        }

    # 失败语义透传检查：包里整源 failed 的来源，对应栏位必须落 failed 而不是 absent。
    transparency: list[dict[str, Any]] = []
    for case_id, package in packages.items():
        for source in package.failed_sources():
            transparency.append(
                {
                    "case_id": case_id,
                    "source_name": source.source_name,
                    "error_code": source.error_code,
                    "message": source.message,
                    "field_failed": [
                        i.field_name
                        for i in items
                        if i.case_id == case_id and i.actual_verdict == "failed"
                    ],
                }
            )
    leaked = [row for row in transparency if not row["field_failed"]]

    # 编排侧：每份病历包跑一遍两节点编排，看主路径是否收敛。
    orchestration: list[dict[str, Any]] = []
    for case_id, package in packages.items():
        try:
            state = orchestrator.run(package)
            orchestration.append(
                {
                    "case_id": case_id,
                    "converged": True,
                    "rounds": state.round_index,
                    "tool_calls": len(state.tool_calls),
                    "candidates": len(state.candidates),
                }
            )
        except Exception as err:  # 未收敛也要如实记
            orchestration.append(
                {
                    "case_id": case_id,
                    "converged": False,
                    "rounds": None,
                    "tool_calls": None,
                    "candidates": None,
                    "error": f"{type(err).__name__}: {err}",
                }
            )

    report = {
        "generated_by": "scripts/eval_gold.py",
        "gold_source": "tests/gold/annotations.jsonl",
        "thresholds": THRESHOLDS,
        "coverage": {
            "gold_total": len(annotations),
            "evaluated": len(covered_items),
            "tool_level": len(tool_items),
            "model_assisted": len(model_items),
            "uncovered": len(uncovered_items),
            "uncovered_fields": sorted({i.field_name for i in uncovered_items}),
        },
        "tool_level": score(tool_items),
        "model_assisted": score(model_items),
        "askable_fields": ASKABLE_FIELDS,
        "rule_sets": rule_set_scores,
        "items": [item.__dict__ for item in items],
        "failed_source_transparency": transparency,
        "failed_source_leaks": leaked,
        "orchestration": orchestration,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "gold-matrix.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    (out_dir / "gold-matrix.md").write_text(render_markdown(report), encoding="utf-8")
    # 输出目录只在返回值里带（不进产物文件）：产物要能逐字节比对，跑两遍必须完全一致。
    report["_out_dir"] = str(out_dir)
    return report


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="金标准回归评测：混淆矩阵 / precision / recall / 拒判率")
    parser.add_argument("--out", default=str(DEFAULT_REPORT_DIR), help="报告输出目录（默认 reports/）")
    args = parser.parse_args(argv)

    report = run(Path(args.out))
    tool = report["tool_level"]
    print(
        f"金标准回归：评测 {report['coverage']['evaluated']}/{report['coverage']['gold_total']} 条"
        f"（工具级 {report['coverage']['tool_level']} / 模型辅助 {report['coverage']['model_assisted']} / "
        f"未覆盖 {report['coverage']['uncovered']}）"
    )
    print(
        f"工具级 precision={num(tool['precision'])} recall={num(tool['recall'])} "
        f"拒判率={pct(tool['abstain_rate'])} 拒判集纯度={pct(tool['abstain_purity'])}"
    )
    print(f"报告已写出：{Path(args.out) / 'gold-matrix.md'} / {Path(args.out) / 'gold-matrix.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
