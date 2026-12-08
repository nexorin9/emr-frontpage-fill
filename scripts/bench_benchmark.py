#!/usr/bin/env python3
"""benchmark：把「惊艳点」从形容词变成可复核的数字。

用法::

    python3 scripts/bench_benchmark.py                       # 跑全部（合成语料 320 份 + 金标准 30 例）
    python3 scripts/bench_benchmark.py --corpus-limit 20     # 小样本快跑（测试用）
    python3 scripts/bench_benchmark.py --out /tmp/bench      # 写到别处

产物：``reports/benchmark.md`` 与 ``reports/benchmark.json``。

三件事、三个口径，**互不串味**：

1. **耗时（机器侧实测）** —— 跑的是产品自己的路径：文件投递适配器读病历包 →
   两节点编排取材 → 守门引擎核规则 → 逐条「回放出处 + 确认 + 写审计行」。
   量的是**产品侧**每份病历包、每条确认花多少机器时间。
   **人工读证据的时间本轮没有测**（无人工被试），因此报告里
   「人工基线 40–60 分钟/份」一栏明确标注为**文档基线**，不与实测值混排成
   「本产品 X 秒 vs 人工 Y 秒」的伪对照。

2. **病历级四项正确率（MER-TQ-03/04/05/06）** —— 口径是**病历**不是字段：
   官方《病案管理质量控制指标（2021 年版）》（国卫办医函〔2021〕28 号附件）
   指标二十一至二十四，量的是出院病历里主要诊断 / 主要手术的**填写**与
   **编码**正确率。分母是 30 例人工标注病历包（``tests/gold/``），
   **不是**字段级样本数，也不是 ``tests/stress/`` 生成集
   （生成集由规则/生成器自产，拿它算正确率是自证循环）。

3. **同机制族功能缺口对照** —— 对照对象是读**已填好的**首页导出表、
   不联网 / 不调模型 / 不写盘的开源核对器（见 ``research.md``「商业对标」）。
   本节是**功能矩阵**，不是跑分：开源核对器的输入是成品首页表，
   本产品的输入是病历包，两者的差异是**方向**上的，不是同一把尺子上的高低。

所有数字都从产品真实路径跑出来，报告里不写死任何结论数值。
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

PROJECT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_DIR / "src"
SCRIPTS_DIR = PROJECT_DIR / "scripts"
for _p in (str(SRC_DIR), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator  # noqa: E402
from frontpage_fill.agent.registry import build_default_registry  # noqa: E402
from frontpage_fill.confirm import ConfirmationChoice, ConfirmationGate  # noqa: E402
from frontpage_fill.errors import ExtractionError, NotConvergedError  # noqa: E402
from frontpage_fill.guard.rules import GuardEngine  # noqa: E402
from frontpage_fill.models import FieldStatus  # noqa: E402
from frontpage_fill.tools.evidence_anchor import replay_field_anchor  # noqa: E402
from frontpage_fill.tools.icd_mapping import load_icd_dictionary  # noqa: E402
from frontpage_fill.tristate import resolve_outcomes  # noqa: E402

from eval_gold import materialize_case  # noqa: E402  （金标准病历包 → 真实形态文件，同金标准回归口径）

GOLD_DIR = PROJECT_DIR / "tests" / "gold"
CORPUS_DIR = PROJECT_DIR / "data" / "corpus"
DEFAULT_REPORT_DIR = PROJECT_DIR / "reports"

#: 合成语料的默认份数（与 ``scripts/synth_case_pack.py`` 的默认口径一致）。
DEFAULT_CORPUS_COUNT = 320

#: 语料规模门槛（与 ``scripts/synth_case_pack.py`` 的 ``MIN_CASE_PACKS`` 一致）：
#: 磁盘上的语料少于这份数就当作「没生成」，重建到全量而不是拿残缺规模凑数。
MIN_CORPUS_PACKS = 300

#: 人工基线（编码员逐份填报首页的耗时口径）。**文档基线，不是本轮实测**。
#: 来源：``spec.md``「目标岗位与触发场景」→「单份人工 40–60 分钟」；
#: 该口径同时写在 ``ideas.md`` 惊艳点一栏与 ``research.md``。
HUMAN_BASELINE_SECONDS = (40 * 60, 60 * 60)

#: 字段名里带编码后缀的写法（「急性化脓性阑尾炎（穿孔性）（K35100）」）——
#: 拆出编码用于病历级编码核对。两种写法都认：医保版 6 位（K35100 / 470700）
#: 与临床版带小数点（K35.9 / 47.07）。
CODE_SUFFIX_RE = re.compile(r"（([A-Z]\d{2,6}(?:\.\d{1,3})?|\d{4,6}(?:\.\d{1,2})?)）$")

#: 四项病历级指标的官方编号与名称（国卫办医函〔2021〕28 号附件 指标二十一~二十四）。
MER_TQ = {
    "MER-TQ-03": "主要诊断填写正确率",
    "MER-TQ-04": "主要诊断编码正确率",
    "MER-TQ-05": "主要手术填写正确率",
    "MER-TQ-06": "主要手术编码正确率",
}


# —— 通用小工具 ——


def split_code(value: Optional[str]) -> tuple[str, str]:
    """把「名称（编码）」拆成 ``(名称, 编码)``；没有编码后缀则编码为空串。"""
    text = str(value or "").strip()
    match = CODE_SUFFIX_RE.search(text)
    if not match:
        return text, ""
    return text[: match.start()].strip(), match.group(1)


def quantile(values: list[float], q: float) -> float:
    """线性插值分位数（``q`` 取 0–1）。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


def describe(values: list[float]) -> dict[str, float]:
    """一组耗时的分布摘要（中位数 / 四分位 / p90 / 极值）。"""
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "min": round(min(values), 6),
        "p25": round(quantile(values, 0.25), 6),
        "median": round(statistics.median(values), 6),
        "p75": round(quantile(values, 0.75), 6),
        "p90": round(quantile(values, 0.90), 6),
        "max": round(max(values), 6),
        "mean": round(statistics.fmean(values), 6),
    }


def pct(value: float) -> str:
    if value == 0:
        return "0%"
    if abs(value) < 0.001:
        return f"{value * 100:.4f}%"
    return f"{value * 100:.1f}%"


def sec(value: float) -> str:
    """耗时显示：按量级自动换算，避免一堆 0.000s 看不出差别。"""
    if value < 0.001:
        return f"{value * 1_000_000:.0f}µs"
    if value < 1:
        return f"{value * 1000:.1f}ms"
    return f"{value:.3f}s"


def minutes(seconds: float) -> str:
    return f"{seconds / 60:.1f} 分钟"


def med(block: Any, digits: int = 1) -> str:
    """取一组分布的中位数；这一组为空时给「—」。

    语料缺失（``data/`` 不在版本库里、且重建失败）是**可能发生**的状态，
    报告要能把它如实写成「—」，而不是整份崩掉。
    """
    value = (block or {}).get("median")
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


# —— 产品路径 ——


@dataclass
class CaseTiming:
    """一份病历包在产品路径上的耗时与规模。"""

    case_id: str
    dataset: str
    ingest_s: float
    extract_s: float
    guard_s: float
    confirm_s: float
    total_s: float
    fields_filled: int
    fields_absent: int
    fields_failed: int
    fields_confirmed: int
    fields_blocked: int
    candidates: int
    documents: int
    doc_chars: int
    anchors_verified: int
    anchors_failed: int
    anchors_no_value: int
    quote_chars: int
    converged: bool


def run_product_path(case_path: Path):
    """跑产品真实路径：入站 → 编排取材 → 守门。返回 ``(package, state, guard_report)``。

    编排未收敛不是异常退出：已取到的候选对编码员仍然有用，缺口字段清单
    随状态一起带回来（与 ``cli.py run`` 同一处置）。
    """
    package = load_case_pack(case_path)
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    try:
        state = orchestrator.run(package)
    except NotConvergedError as err:
        state = err.state
    guard_report = GuardEngine().evaluate_candidates(state.candidates)
    return package, state, guard_report


def confirm_case(package, state) -> dict[str, Any]:
    """逐条确认：回放出处（2 步）→ 采纳 / 留空并说明 → 写审计行。

    这一段就是编码员逐条过目的那一下的**产品侧**：点一条字段、看到出处与
    原文句、按下三选一。机器时间量在这里；人工读原文的时间不在这里。
    """
    gate = ConfirmationGate(
        operator="benchmark",
        document_ids={doc.doc_id for doc in package.documents},
    )
    gate.load(state.candidates)
    outcomes = resolve_outcomes(state.candidates, document_ids=gate.document_ids)

    confirmed = 0
    blocked = 0
    anchors_verified = 0
    anchors_failed = 0
    anchors_no_value = 0
    quote_chars = 0
    per_field: list[float] = []

    for field_name, outcome in outcomes.items():
        if outcome.status is FieldStatus.FAILED:
            # 失败字段不可确认 —— 守卫会拒（E4001 / E4003），产品不许把
            # 「取材失败」抹成「留空」。这里真的去确认一次，把拦截记下来。
            try:
                gate.confirm(
                    field_name,
                    ConfirmationChoice.ADOPT,
                    confirmed_by="benchmark",
                )
            except ExtractionError:
                blocked += 1
            continue

        start = time.perf_counter()
        if outcome.status is FieldStatus.FILLED:
            # 回放的就是这一栏**将被确认的那一条候选**（与界面、审计、提交体
            # 同一条），不是候选池里的第一条。
            primary = outcome.candidate
            resolution = replay_field_anchor(
                field_name,
                state.candidates,
                package,
                value=primary.value if primary is not None else None,
            )
            if resolution.replayed:
                anchors_verified += 1
                quote_chars += len(resolution.quote or "")
            else:
                anchors_failed += 1
            gate.confirm(field_name, ConfirmationChoice.ADOPT, confirmed_by="benchmark")
        else:
            # 来源中确无：这一栏没有值可回放，也不该被回放 —— 走「留空并说明」
            anchors_no_value += 1
            gate.confirm(
                field_name,
                ConfirmationChoice.BLANK_WITH_REASON,
                reason="来源中确无，按 `-` 提交并说明",
                confirmed_by="benchmark",
            )
        per_field.append(time.perf_counter() - start)
        confirmed += 1

    return {
        "gate": gate,
        "outcomes": outcomes,
        "confirmed": confirmed,
        "blocked": blocked,
        "anchors_verified": anchors_verified,
        "anchors_failed": anchors_failed,
        "anchors_no_value": anchors_no_value,
        "quote_chars": quote_chars,
        "per_field_s": per_field,
    }


def measure_case(case_path: Path, dataset: str) -> CaseTiming:
    """量一份病历包的机器侧耗时与规模。"""
    import time

    t0 = time.perf_counter()
    package = load_case_pack(case_path)
    t1 = time.perf_counter()
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    try:
        state = orchestrator.run(package)
        converged = True
    except NotConvergedError as err:
        state = err.state
        converged = False
    t2 = time.perf_counter()
    guard_report = GuardEngine().evaluate_candidates(state.candidates)
    t3 = time.perf_counter()
    confirm = confirm_case(package, state)
    t4 = time.perf_counter()

    outcomes = confirm["outcomes"]
    counts = {"filled": 0, "absent": 0, "failed": 0}
    for outcome in outcomes.values():
        counts[outcome.status.value] = counts.get(outcome.status.value, 0) + 1

    doc_chars = sum(len(doc.text or "") for doc in package.documents)
    return CaseTiming(
        case_id=case_path.name,
        dataset=dataset,
        ingest_s=t1 - t0,
        extract_s=t2 - t1,
        guard_s=t3 - t2,
        confirm_s=t4 - t3,
        total_s=t4 - t0,
        fields_filled=counts.get("filled", 0),
        fields_absent=counts.get("absent", 0),
        fields_failed=counts.get("failed", 0),
        fields_confirmed=confirm["confirmed"],
        fields_blocked=confirm["blocked"],
        candidates=len(state.candidates),
        documents=len(package.documents),
        doc_chars=doc_chars,
        anchors_verified=confirm["anchors_verified"],
        anchors_failed=confirm["anchors_failed"],
        anchors_no_value=confirm["anchors_no_value"],
        quote_chars=confirm["quote_chars"],
        converged=converged,
    )


# —— 病历级正确率（MER-TQ-03/04/05/06）——

#: 人工标注的栏位 → 病历级指标编号。只有这四栏落在 MRQ 指标二十一~二十四的口径里，
#: 其余栏位（病理诊断 / 离院方式 / 其他诊断 / 住院号 …）不计入本报告的四项，
#: 但仍在 ``reports/gold-matrix.md`` 的字段级口径里统计。
FIELD_TO_METRIC = {
    "主要诊断": "MER-TQ-03",
    "诊断代码": "MER-TQ-04",
    "主要手术": "MER-TQ-05",
    "手术代码": "MER-TQ-06",
}


@dataclass
class AnnotationOutcome:
    """一条人工标注在本轮产品输出上的核对结果。"""

    case_id: str
    field_name: str
    metric: str
    expected_verdict: str
    expected_value: str
    passed: bool
    detail: str


@dataclass
class GoldCaseResult:
    """一份金标准病历包的病历级核对结果。"""

    case_id: str
    annotations: list[AnnotationOutcome] = field(default_factory=list)
    diag_name_product: str = ""
    diag_code_product: str = ""
    diag_codes: list[str] = field(default_factory=list)
    diag_code_layer: str = ""
    op_name_product: str = ""
    op_code_product: str = ""
    op_codes: list[str] = field(default_factory=list)
    op_code_layer: str = ""
    adjudication_fields: str = ""
    source_failures: str = ""


def _case_codes(case: dict[str, Any]) -> dict[str, list[str]]:
    """取病历包结构化行里出现的诊断码与手术码（供编码类标注核对用）。"""
    diagnosis: list[str] = []
    operation: list[str] = []
    for row in case.get("structured_rows", []):
        if "诊断代码" in row and row.get("诊断代码"):
            diagnosis.append(str(row["诊断代码"]))
        if "手术代码" in row and row.get("手术代码"):
            operation.append(str(row["手术代码"]))
    return {"diagnosis": diagnosis, "operation": operation}


def _product_codes(state, field_name: str) -> list[str]:
    """产品为某一栏产出的编码（取自候选值尾部的编码后缀）。"""
    codes: list[str] = []
    for candidate in state.candidates:
        if candidate.field_name != field_name or candidate.status is not FieldStatus.FILLED:
            continue
        _, code = split_code(candidate.value)
        if code:
            codes.append(code)
    return codes


def _findings_for(guard_report, rule_id: str) -> list[dict[str, Any]]:
    """某条规则产出的逐条发现（结构层 / 字典层 / 业务层）。"""
    outcome = guard_report.outcome_of(rule_id)
    if outcome is None:
        return []
    findings = outcome.context.get("findings")
    return list(findings or [])


def _check_name_annotation(
    annotation: dict[str, Any],
    outcome,
) -> tuple[bool, str]:
    """核对一条「栏位填写」类标注（主要诊断 / 主要手术）。"""
    verdict = str(annotation.get("expected_verdict") or "")
    expected = str(annotation.get("expected_value") or "")
    if verdict == "filled":
        actual = split_code(outcome.value if outcome else None)[0]
        if not expected:
            return False, "标注缺期望值，无法核对"
        if actual == expected:
            return True, f"产品取值「{actual}」与标注一致"
        return False, f"产品取值「{actual or '（空）'}」≠ 标注「{expected}」"
    if verdict == "manual":
        if outcome is not None and outcome.needs_adjudication:
            return True, "产品把口径冲突交人工，未自动择一"
        return False, "标注要求交人工裁定，产品未标出冲突"
    if verdict in ("absent", "failed"):
        actual_status = outcome.status.value if outcome is not None else "missing"
        if actual_status == verdict:
            return True, f"产品终态与标注一致（{actual_status}）"
        return False, f"产品终态 {actual_status} ≠ 标注 {verdict}"
    return False, f"未知标注判定 {verdict}"


def _check_code_annotation(
    annotation: dict[str, Any],
    state,
    guard_report,
    rule_id: str,
    code_type: str,
    case_codes: dict[str, list[str]],
) -> tuple[bool, str]:
    """核对一条「编码」类标注（诊断代码 / 手术代码）。"""
    verdict = str(annotation.get("expected_verdict") or "")
    expected = str(annotation.get("expected_value") or "")
    findings = _findings_for(guard_report, rule_id)
    findings_by_code: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        findings_by_code.setdefault(str(finding.get("code") or ""), []).append(finding)

    if verdict == "filled":
        produced = _product_codes(state, "主要诊断" if code_type == "diagnosis" else "主要手术")
        if expected and expected in produced:
            hits = findings_by_code.get(expected, [])
            if not hits:
                return True, f"产品产出编码 {expected}，三层校验无发现"
            kinds = "、".join(str(item.get("kind")) for item in hits)
            return False, f"产品产出编码 {expected}，但三层校验有发现（{kinds}）"
        return False, f"产品未产出编码 {expected}（实际：{'、'.join(produced) or '无'}）"

    if verdict == "manual":
        # 「字典未覆盖」：产品必须**显式标记**，不得静默通过
        pool = case_codes.get(code_type, [])
        for code in pool:
            hits = findings_by_code.get(code, [])
            if any(str(item.get("kind")) == "mapping_not_covered" for item in hits):
                return True, f"编码 {code} 已显式标「字典未覆盖」"
        return False, f"产品未对编码 {'、'.join(pool) or '（无）'} 显式标「字典未覆盖」"

    if verdict == "failed":
        # 结构不合格 / 字段缺失：产品必须显式报错，不得静默通过
        pool = case_codes.get(code_type, [])
        for code in pool:
            hits = findings_by_code.get(code, [])
            if hits:
                kinds = "、".join(str(item.get("kind")) for item in hits)
                return True, f"编码 {code} 被显式拦下（{kinds}）"
        failed_sources = [
            item for item in getattr(state, "failed_sources", lambda: [])()
        ] if hasattr(state, "failed_sources") else []
        if failed_sources:
            return True, "来源取材失败并带错误码，未静默通过"
        if not pool:
            return True, "编码栏缺列，来源整源 failed，未静默通过"
        return False, f"产品未对编码 {'、'.join(pool)} 显式报错"

    return False, f"未知标注判定 {verdict}"


def build_guard(dictionary: Any = None) -> GuardEngine:
    """守门引擎；给了字典表就把 R12 / R13 绑到那张表上。

    结构层按**字典表声明的编码体系**选口径（临床版 / 医保版），所以
    「编码正确率」到底多少，取决于院内字典表声明的是哪一套 —— 这不是
    产品的自由变量，是院内配置。benchmark 因此把两套口径都跑一遍。
    """
    from frontpage_fill.guard.icd_layers import (
        DiagnosisIcdLayerRule,
        OperationIcdLayerRule,
    )
    from frontpage_fill.guard.rules import default_rules

    rules = default_rules()
    if dictionary is not None:
        rules = [
            DiagnosisIcdLayerRule(dictionary=dictionary)
            if isinstance(rule, DiagnosisIcdLayerRule)
            else OperationIcdLayerRule(dictionary=dictionary)
            if isinstance(rule, OperationIcdLayerRule)
            else rule
            for rule in rules
        ]
    return GuardEngine(rules)


def evaluate_gold_case(
    case: dict[str, Any],
    annotations: list[dict[str, Any]],
    dictionary: Any = None,
) -> GoldCaseResult:
    """在一份金标准病历包上跑产品路径，逐条核对人工标注。

    **truth 只取人工标注**（``tests/gold/annotations.jsonl``），不拿病历包自己的
    结构化行当答案 —— 那正是产品的输入，拿输入当答案会得到必然为真的分数。
    """
    case_id = str(case.get("case_id"))
    result = GoldCaseResult(case_id=case_id)

    with tempfile.TemporaryDirectory() as tmp:
        case_dir = materialize_case(case, Path(tmp) / "case")
        package = load_case_pack(case_dir)
        orchestrator = ExtractionOrchestrator(
            registry=build_default_registry(),
            required_fields=["主要诊断", "主要手术", "离院方式"],
        )
        try:
            state = orchestrator.run(package)
        except NotConvergedError as err:
            state = err.state
        guard_report = build_guard(dictionary).evaluate_candidates(state.candidates)

    outcomes = resolve_outcomes(state.candidates, document_ids={d.doc_id for d in package.documents})
    case_codes = _case_codes(case)

    diag_outcome = outcomes.get("主要诊断")
    op_outcome = outcomes.get("主要手术")
    result.diag_name_product = split_code(diag_outcome.value if diag_outcome else None)[0]
    result.op_name_product = split_code(op_outcome.value if op_outcome else None)[0]
    result.diag_codes = _product_codes(state, "主要诊断")
    result.op_codes = _product_codes(state, "主要手术")
    result.diag_code_product = result.diag_codes[0] if result.diag_codes else ""
    result.op_code_product = result.op_codes[0] if result.op_codes else ""
    r12 = guard_report.outcome_of("R12")
    r13 = guard_report.outcome_of("R13")
    result.diag_code_layer = r12.status.value if r12 is not None else "not_applicable"
    result.op_code_layer = r13.status.value if r13 is not None else "not_applicable"
    result.adjudication_fields = "、".join(
        name for name, item in outcomes.items() if item.needs_adjudication
    )
    result.source_failures = "、".join(
        f"{item.get('source_id') or item.get('source_name') or ''}:{item.get('error_code') or ''}"
        for item in (getattr(state, "failed_sources", lambda: [])() or [])
    )

    for annotation in annotations:
        if str(annotation.get("case_id")) != case_id:
            continue
        field_name = str(annotation.get("field_name") or "")
        metric = FIELD_TO_METRIC.get(field_name, "")
        if not metric:
            continue
        if field_name in ("主要诊断", "主要手术"):
            outcome = diag_outcome if field_name == "主要诊断" else op_outcome
            passed, detail = _check_name_annotation(annotation, outcome)
        else:
            code_type = "diagnosis" if field_name == "诊断代码" else "operation"
            rule_id = "R12" if code_type == "diagnosis" else "R13"
            passed, detail = _check_code_annotation(
                annotation, state, guard_report, rule_id, code_type, case_codes
            )
        result.annotations.append(
            AnnotationOutcome(
                case_id=case_id,
                field_name=field_name,
                metric=metric,
                expected_verdict=str(annotation.get("expected_verdict") or ""),
                expected_value=str(annotation.get("expected_value") or ""),
                passed=passed,
                detail=detail,
            )
        )
    return result


# —— 同机制族功能缺口对照 ——

#: 对照对象的功能特征，取自 ``research.md``「商业对标」里核对过的开源项目 README
#: 原文（第一手读取），本表只做**能力矩阵**，不编造跑分。
PEER_TABLE = [
    {
        "dimension": "输入方向",
        "peer_qc": "读**已填好的**首页导出表（每行一例出院病例）",
        "peer_icd": "读**已填好的**首页编码记录",
        "ours": "读**未填的住院病历包**（结构化来源 + 自由文书 + 报告接口）",
        "evidence": "research.md「商业对标」①：README 明写「核对一份病案首页导出表」",
    },
    {
        "dimension": "联网取数",
        "peer_qc": "不联网",
        "peer_icd": "不联网",
        "ours": "三路入站：HIS 只读视图 / EMR 文件投递 / LIS·PACS 报告接口",
        "evidence": "research.md「商业对标」①：README 明写「不联网」",
    },
    {
        "dimension": "模型取舍",
        "peer_qc": "不调用模型",
        "peer_icd": "不调用模型",
        "ours": "单一 ModelGateway（OpenAI-compatible）给候选与理由；不可达时只交原文片段与出处位置",
        "evidence": "research.md「商业对标」①：README 明写「不调用模型」",
    },
    {
        "dimension": "字段级出处",
        "peer_qc": "只报「哪一行、哪一栏、差什么」",
        "peer_icd": "只报「哪一行、哪一栏、差什么」",
        "ours": "每条候选带出处文书 + 行号 + 字符区间 + 原文句，2 步回放并随原文校验",
        "evidence": "src/frontpage_fill/tools/evidence_anchor.py（replay_field_anchor）",
    },
    {
        "dimension": "写回业务状态",
        "peer_qc": "不写盘",
        "peer_icd": "不写盘、不修改原件",
        "ours": "出站 POST 病案平台首页提交（幂等键 = 住院号 + 提交版本），回执状态机",
        "evidence": "src/frontpage_fill/outbound/mpi_submit.py + state/idempotency.py",
    },
    {
        "dimension": "多角色闭环",
        "peer_qc": "不替代审核人",
        "peer_icd": "不判合规、不认定责任、不替代审核人",
        "ours": "编码员逐条三选一（采纳 / 改写 / 留空并说明），确认人 + 确认时间入库",
        "evidence": "src/frontpage_fill/confirm.py（ConfirmationGate）",
    },
    {
        "dimension": "失败语义",
        "peer_qc": "未进差异清单的规则写进 skipped[] 并带原因",
        "peer_icd": "按依据分三层严重级封顶",
        "ours": "字段级三态（filled / absent / failed）+ 成因二分（取材失败 / 出处失效）",
        "evidence": "src/frontpage_fill/tristate.py + src/frontpage_fill/source_tristate.py",
    },
    {
        "dimension": "留痕与可回放",
        "peer_qc": "输出差异清单 issues[]",
        "peer_icd": "输出差异清单",
        "ours": "逐字段审计行 + 取材轨迹 JSON（工具调用与模型调用元数据）",
        "evidence": "src/frontpage_fill/audit/ledger.py + src/frontpage_fill/agent/trace.py",
    },
]


# —— 报告渲染 ——


def render_markdown(report: dict[str, Any]) -> str:
    timing = report["timing"]
    mer = report["mer_tq"]
    lines: list[str] = []
    add = lines.append

    add("# 病案首页智能填报 · benchmark 报告")
    add("")
    add(
        "> 惊艳点不写形容词，写数字：单份住院病历的病案首页填报，"
        "人工基线 40–60 分钟/份（文档口径），本轮实测产品侧"
        f"**{sec(timing['machine_side']['total']['median'])}/份**"
        "（入站 + 取材 + 守门 + 逐条回放与确认），"
        "病历级四项正确率见第 3 节（MER-TQ-03/04/05/06）。"
    )
    add("")

    # —— 1. 口径与证据等级 ——
    add("## 1. 口径与证据等级")
    add("")
    add("| 指标 | 口径 | 证据等级 | 来源 |")
    add("|---|---|---|---|")
    add(
        "| 人工基线耗时 | 编码员逐份填报一份出院病案首页 40–60 分钟 | "
        "**文档基线（本轮未实测）** | `spec.md` 目标岗位节 → 「单份人工 40–60 分钟」；"
        "同口径写在 `ideas.md` 惊艳点一栏 |"
    )
    add(
        "| 产品机器侧耗时 | 入站 → 两节点编排取材 → 守门 → 逐条回放出处 + 确认 + 写审计行 | "
        "**本轮实测** | 本脚本 `scripts/bench_benchmark.py`，走产品真实路径 |"
    )
    add(
        "| 人工读证据的耗时 | 编码员读原文句并下判断的时间 | **未测**（本轮无人工被试） | "
        "—— |"
    )
    add(
        "| 病历级四项正确率 | 分母 = 病历份数；量主要诊断 / 主要手术的填写与编码 | "
        "**本轮实测（30 例人工标注子集）** | 《病案管理质量控制指标（2021 年版）》"
        "（国卫办医函〔2021〕28 号附件）指标二十一~二十四 |"
    )
    add(
        "| 工具级字段口径 | 分母 = 字段级样本数；precision / recall / 拒判率 | "
        "**本轮实测（另一套口径，不与本报告混排）** | `reports/gold-matrix.md` |"
    )
    add("")
    add(
        "> **为什么把耗时分成两栏**：产品把「翻 4–6 份文书找那一句话」压成"
        "「一栏一句原文 + 一个字符区间」，省掉的是**翻找**；"
        "但**读这一句并判断**的时间仍在编码员身上，本轮没有人工被试，"
        "因此不把机器时间当成「总耗时」来宣传。"
    )
    add("")
    corpus_provenance = report.get("corpus_provenance") or {}
    if corpus_provenance.get("source") == "synthesized":
        add(
            f"> **语料来源**：本次运行本地没有合成语料（`data/` 不在版本库），"
            f"已用本地确定性合成器重建 {corpus_provenance.get('count')} 份"
            f"（seed={corpus_provenance.get('seed')}，编码覆盖 "
            f"{'、'.join(f'{k}={v}' for k, v in sorted((corpus_provenance.get('encodings') or {}).items()))}）；"
            "重建口径与 `scripts/fetch_synthea.py` 的降级口径一致，语料不参与正确率统计。"
        )
        add("")

    # —— 2. 耗时对照 ——
    add("## 2. 耗时对照")
    add("")
    add("### 2.1 产品机器侧实测（合成语料 + 金标准子集）")
    add("")
    add("| 口径 | 样本 | 中位数 | p25 | p75 | p90 | 最小 | 最大 |")
    add("|---|---|---|---|---|---|---|---|")
    rows = [
        ("入站读病历包（文件投递适配器）", timing["phases"]["ingest"]),
        ("两节点编排取材", timing["phases"]["extract"]),
        ("守门引擎核规则", timing["phases"]["guard"]),
        ("逐条确认（回放出处 + 三选一 + 写审计行）", timing["phases"]["confirm"]),
        ("**整份合计**", timing["machine_side"]["total"]),
    ]
    for label, block in rows:
        if not block.get("n"):
            continue
        add(
            f"| {label} | {block['n']} 份 | {sec(block['median'])} | {sec(block['p25'])} | "
            f"{sec(block['p75'])} | {sec(block['p90'])} | {sec(block['min'])} | {sec(block['max'])} |"
        )
    add("")
    field_block = timing["per_field"]
    if field_block.get("n"):
        add(
            f"**逐条确认（单栏）**：中位数 {sec(field_block['median'])}，"
            f"p90 {sec(field_block['p90'])}，样本 {field_block['n']} 条"
            f"（一栏 = 一次「回放出处 + 采纳/留空 + 写一行审计行」）。"
        )
        add("")
    add("### 2.2 与人工基线对照")
    add("")
    add("| 口径 | 值 | 证据等级 | 说明 |")
    add("|---|---|---|---|")
    add(
        f"| 人工基线（编码员填报一份） | {minutes(HUMAN_BASELINE_SECONDS[0])} ~ "
        f"{minutes(HUMAN_BASELINE_SECONDS[1])} | 文档基线，未实测 | "
        "含翻找文书、读原文、选主次、查编码、填表五段动作 |"
    )
    add(
        f"| 产品机器侧（整份） | {sec(timing['machine_side']['total']['median'])} | "
        "**实测** | 不含编码员读证据与判断的时间 |"
    )
    ratio = (
        timing["machine_side"]["total"]["median"] / HUMAN_BASELINE_SECONDS[0]
        if HUMAN_BASELINE_SECONDS[0]
        else 0.0
    )
    add(
        f"| 机器侧占人工基线 | {pct(ratio)}（以基线下限 40 分钟计） | 实测 ÷ 文档基线 | "
        "省掉的是翻找与誊抄，**不是**判断本身 |"
    )
    add(
        f"| 产品侧每栏证据回放 | {sec(field_block['median']) if field_block.get('n') else '—'} | "
        "**实测** | 编码员每确认一栏，产品侧的往返成本 |"
    )
    add("")
    add("### 2.3 规模与留痕（同期实测）")
    add("")
    add("| 项 | 合成语料 | 金标准子集 |")
    add("|---|---|---|")
    add(f"| 病历包份数 | {timing['corpus']['n']} | {timing['gold']['n']} |")
    add(
        f"| 每份文书份数（中位数） | {med(timing['corpus']['documents'])} | "
        f"{med(timing['gold']['documents'])} |"
    )
    add(
        f"| 每份正文总字数（中位数） | {med(timing['corpus']['doc_chars'], 0)} | "
        f"{med(timing['gold']['doc_chars'], 0)} |"
    )
    add(
        f"| 每份候选条数（中位数） | {med(timing['corpus']['candidates'])} | "
        f"{med(timing['gold']['candidates'])} |"
    )
    add(
        f"| 编码员实际要读的原文句字数（中位数） | "
        f"{med(timing['corpus']['quote_chars'], 0)} | "
        f"{med(timing['gold']['quote_chars'], 0)} |"
    )
    add(
        f"| 出处锚点回放校验通过 | {timing['corpus']['anchors']['verified']} 通过 / "
        f"{timing['corpus']['anchors']['failed']} 失败 | "
        f"{timing['gold']['anchors']['verified']} 通过 / "
        f"{timing['gold']['anchors']['failed']} 失败 |"
    )
    add(
        f"| 来源中确无、无值可回放的栏位 | {timing['corpus']['anchors']['no_value']} 栏 | "
        f"{timing['gold']['anchors']['no_value']} 栏 |"
    )
    add(
        f"| 失败字段被拦住（不可确认） | {timing['corpus']['fields_blocked']} 栏 | "
        f"{timing['gold']['fields_blocked']} 栏 |"
    )
    add("")

    # —— 3. 病历级四项 ——
    add("## 3. 病历级四项正确率（MER-TQ-03/04/05/06）")
    add("")
    add(
        "官方口径：《病案管理质量控制指标（2021 年版）》（国卫办医函〔2021〕28 号附件）"
        "指标二十一~二十四 —— 分别是主要诊断**填写**正确率、主要诊断**编码**正确率、"
        "主要手术**填写**正确率、主要手术**编码**正确率，分母是**出院病历份数**。"
    )
    add("")
    add("| 指标 | 官方名称 | 分母（有独立标注的病历） | 判对 | 正确率 | 标注条数 | 标注判对率 |")
    add("|---|---|---|---|---|---|---|")
    for code in ("MER-TQ-03", "MER-TQ-04", "MER-TQ-05", "MER-TQ-06"):
        item = mer[code]
        add(
            f"| {code} | {MER_TQ[code]} | {item['denominator']} | {item['correct']} | "
            f"**{pct(item['rate'])}** | {item['annotations']} | {pct(item['annotation_rate'])} |"
        )
    add("")
    add("### 3.1 口径说明（数字怎么来的）")
    add("")
    for note in mer["notes"]:
        add(f"- {note}")
    add("")
    supplement = mer.get("supplement", {})
    add("### 3.2 语料编码的整体守门结论（补充口径，不依赖人工标注）")
    add("")
    add("| 项 | 诊断编码 | 手术编码 |")
    add("|---|---|---|")
    add(
        f"| 语料中出现的编码条数 | {supplement.get('diag_codes_total', 0)} | "
        f"{supplement.get('op_codes_total', 0)} |"
    )
    add(
        f"| 被 R12 / R13 结构层拦下 | {supplement.get('diag_codes_blocked', 0)} | "
        f"{supplement.get('op_codes_blocked', 0)} |"
    )
    add("")
    alt = report.get("mer_tq_alt_regime")
    if alt:
        add("### 3.3 口径敏感性对照：同一批语料，换一张字典表再测一次")
        add("")
        add(
            "结构层按**字典表声明的编码体系**选口径（临床版要小数点、医保版要 6 位）。"
            "下表把同一批 30 例人工标注病历包换一张**医保版**字典表"
            "（`tests/gold/icd_sample_dictionary.json`，未声明版本 → 两套都认）再跑一遍，"
            "用来定位「编码正确率低」的成因究竟在产品还是在内院字典表口径。"
        )
        add("")
        add("| 指标 | 临床版字典表（随包默认，本轮口径） | 医保版字典表（口径对照） |")
        add("|---|---|---|")
        for code in ("MER-TQ-03", "MER-TQ-04", "MER-TQ-05", "MER-TQ-06"):
            base = mer[code]
            other = alt[code]
            add(
                f"| {code} {MER_TQ[code]} | {base['correct']}/{base['denominator']} 例"
                f"（{pct(base['rate'])}） | {other['correct']}/{other['denominator']} 例"
                f"（{pct(other['rate'])}） |"
            )
        add("")
        add(
            "**读法**：-03 / -05 两栏在两套口径下一样 —— 病名取对取错与编码体系无关；"
            "-04 / -06 两栏的差异全部来自**编码写法与字典表口径是否一致**，"
            "不是判定逻辑变了。院内落地时这一栏取决于两件事："
            "HIS 导出带的是哪套码、本院字典表声明的是哪套。"
        )
        add("")
    add("### 3.4 逐例明细")
    add("")
    add("| 病历 | 栏位 | 标注判定 | 标注期望 | 判对 | 核对结论 |")
    add("|---|---|---|---|---|---|")
    for row in mer["per_case"]:
        for item in row["annotations"]:
            add(
                f"| {row['case_id']} | {item['field_name']} | {item['expected_verdict']} | "
                f"{item['expected_value'] or '—'} | {'对' if item['passed'] else '错'} | "
                f"{item['detail']} |"
            )
    add("")
    add("**产品产出的取值（供人工核对，未标注的例也在表内）**")
    add("")
    add("| 病历 | 主要诊断候选 | 诊断码 | R12 | 主要手术候选 | 手术码 | R13 | 冲突交人工 |")
    add("|---|---|---|---|---|---|---|---|")
    for row in mer["per_case"]:
        add(
            f"| {row['case_id']} | {row['diag_name_product'] or '—'} | "
            f"{'、'.join(row['diag_codes']) or '—'} | {row['diag_code_layer']} | "
            f"{row['op_name_product'] or '—'} | {'、'.join(row['op_codes']) or '—'} | "
            f"{row['op_code_layer']} | {row['adjudication_fields'] or '—'} |"
        )
    add("")

    # —— 4. 功能缺口对照 ——
    add("## 4. 与同机制族开源核对器的功能缺口对照")
    add("")
    add(
        "对照对象：`dsh-medrec-qc`（核对已填好的首页导出表）与 `dsh-icd-rule-check`"
        "（核对首页编码记录），两者 README 明写**不联网、不调用模型、不写盘**。"
        "两者与本产品**不是同一把尺子上的高低**：它们的输入是**成品首页表**，"
        "本产品的输入是**未填的病历包**，动作方向相反（核对 vs 填）。"
        "下表只列**能力有无**，不编造跑分。"
    )
    add("")
    add("| 能力维度 | dsh-medrec-qc | dsh-icd-rule-check | 本产品 | 证据 |")
    add("|---|---|---|---|---|")
    for row in PEER_TABLE:
        add(
            f"| {row['dimension']} | {row['peer_qc']} | {row['peer_icd']} | "
            f"{row['ours']} | {row['evidence']} |"
        )
    add("")
    add("**三段缺口（本轮补上的）**：① 从多份文书取材；② 字段级出处；③ 写回提交。")
    add("")

    # —— 5. 结论与局限 ——
    add("## 5. 结论与局限")
    add("")
    for item in report["conclusions"]:
        add(f"- {item}")
    add("")
    add("### 局限与院内复测协议")
    add("")
    for item in report["limitations"]:
        add(f"- {item}")
    add("")
    return "\n".join(lines) + "\n"


# —— 主流程 ——


def collect_corpus_cases(limit: int) -> list[Path]:
    if not CORPUS_DIR.exists():
        return []
    cases = sorted(p for p in CORPUS_DIR.iterdir() if p.is_dir() and p.name.startswith("SYNTH-CASE-"))
    return cases[:limit] if limit > 0 else cases


def ensure_corpus(limit: int) -> dict[str, Any]:
    """语料不在本地时用本地确定性合成器补齐，返回来源说明。

    ``data/`` 在 ``.gitignore`` 内（体积大、可逐字节重建），克隆下来的仓库里没有它。
    这里沿用 ``scripts/fetch_synthea.py`` 的同一套降级口径：**拿不到语料不是构建失败**，
    回退到本地确定性合成器即可 —— 但要**说出来**，不能静默产出一份空报告。

    重建一律按**全量**份数（``DEFAULT_CORPUS_COUNT``）落盘：``limit`` 只是本次
    **测量**多少份的开关，不该决定磁盘上留下多少份。否则一次小样本跑批就会把
    语料削减成残缺规模，``tests/test_data_baseline.py`` 的规模门槛随即失守。

    字段级样本写到临时目录，**不碰** ``tests/stress/stress_samples.jsonl``：
    那份是入库的人工可见压力集，不能被一次 benchmark 跑批改写。
    """
    existing = collect_corpus_cases(limit)
    if existing and len(collect_corpus_cases(0)) >= MIN_CORPUS_PACKS:
        return {"source": "existing", "count": len(existing)}

    from synth_case_pack import DEFAULT_SEED, generate  # 延迟导入：只在真要重建时才付代价

    count = DEFAULT_CORPUS_COUNT
    with tempfile.TemporaryDirectory() as tmp:
        stats = generate(
            count=count,
            seed=DEFAULT_SEED,
            corpus_dir=CORPUS_DIR,
            stress_file=Path(tmp) / "stress_samples.jsonl",
            clean=True,
        )
    rebuilt = collect_corpus_cases(limit)
    return {
        "source": "synthesized",
        "count": len(rebuilt),
        "corpus_packs": stats.get("case_pack_count", count),
        "seed": stats.get("seed", DEFAULT_SEED),
        "encodings": stats.get("encodings", {}),
    }


def collect_gold_cases(limit: int) -> list[dict[str, Any]]:
    data = json.loads((GOLD_DIR / "case_packages.json").read_text(encoding="utf-8"))
    cases = list(data.get("cases") or [])
    return cases[:limit] if limit > 0 else cases


def load_gold_annotations() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    path = GOLD_DIR / "annotations.jsonl"
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def build_timing_block(timings: list[CaseTiming], per_field: list[float]) -> dict[str, Any]:
    def block(items: list[float]) -> dict[str, float]:
        return describe(items)

    corpus = [t for t in timings if t.dataset == "corpus"]
    gold = [t for t in timings if t.dataset == "gold"]

    def scale(subset: list[CaseTiming]) -> dict[str, Any]:
        if not subset:
            return {
                "n": 0,
                "documents": {},
                "doc_chars": {},
                "candidates": {},
                "quote_chars": {},
                "anchors": {"verified": 0, "failed": 0, "no_value": 0},
                "fields_blocked": 0,
            }
        return {
            "n": len(subset),
            "documents": describe([float(t.documents) for t in subset]),
            "doc_chars": describe([float(t.doc_chars) for t in subset]),
            "candidates": describe([float(t.candidates) for t in subset]),
            "quote_chars": describe([float(t.quote_chars) for t in subset]),
            "anchors": {
                "verified": sum(t.anchors_verified for t in subset),
                "failed": sum(t.anchors_failed for t in subset),
                "no_value": sum(t.anchors_no_value for t in subset),
            },
            "fields_blocked": sum(t.fields_blocked for t in subset),
        }

    return {
        "phases": {
            "ingest": block([t.ingest_s for t in timings]),
            "extract": block([t.extract_s for t in timings]),
            "guard": block([t.guard_s for t in timings]),
            "confirm": block([t.confirm_s for t in timings]),
        },
        "machine_side": {"total": block([t.total_s for t in timings])},
        "per_field": describe(per_field),
        "corpus": scale(corpus),
        "gold": scale(gold),
    }


def build_mer_block(results: list[GoldCaseResult]) -> dict[str, Any]:
    """汇总病历级四项（分母 = 有独立人工标注的病历份数）。

    每条人工标注算一个「该栏是否被判对」的判定；同一栏有多条标注时
    （例如「编码员分歧项」+「口径冲突」并存）**全部判对才算这例判对**。
    """
    per_metric: dict[str, list[AnnotationOutcome]] = {code: [] for code in MER_TQ}
    for result in results:
        for item in result.annotations:
            per_metric[item.metric].append(item)

    def summarize(code: str) -> dict[str, Any]:
        items = per_metric[code]
        # 病历份数口径：同一例同一栏有多条标注时，按例计（全部判对才算对）
        by_case: dict[str, list[AnnotationOutcome]] = {}
        for item in items:
            by_case.setdefault(item.case_id, []).append(item)
        correct_cases = sum(1 for group in by_case.values() if all(i.passed for i in group))
        cases_total = len(by_case)
        annotation_ok = sum(1 for item in items if item.passed)
        return {
            "name": MER_TQ[code],
            "denominator": cases_total,
            "correct": correct_cases,
            "rate": (correct_cases / cases_total) if cases_total else 0.0,
            "annotations": len(items),
            "annotations_passed": annotation_ok,
            "annotation_rate": (annotation_ok / len(items)) if items else 0.0,
            "failed": [
                {
                    "case_id": item.case_id,
                    "field_name": item.field_name,
                    "expected_verdict": item.expected_verdict,
                    "expected_value": item.expected_value,
                    "detail": item.detail,
                }
                for item in items
                if not item.passed
            ],
        }

    block = {code: summarize(code) for code in MER_TQ}
    block["per_case"] = [
        {
            "case_id": result.case_id,
            "diag_name_product": result.diag_name_product,
            "diag_codes": result.diag_codes,
            "diag_code_layer": result.diag_code_layer,
            "op_name_product": result.op_name_product,
            "op_codes": result.op_codes,
            "op_code_layer": result.op_code_layer,
            "adjudication_fields": result.adjudication_fields,
            "annotations": [item.__dict__ for item in result.annotations],
        }
        for result in results
    ]
    block["notes"] = []

    # —— 补充口径：语料里全部编码的三层校验结论（不依赖人工标注，只看守门行为）——
    diag_codes_total = 0
    diag_codes_blocked = 0
    op_codes_total = 0
    op_codes_blocked = 0
    for result in results:
        diag_codes_total += len(result.diag_codes)
        if result.diag_code_layer not in ("ok", "pass", "passed", "not_applicable"):
            diag_codes_blocked += len(result.diag_codes)
        op_codes_total += len(result.op_codes)
        if result.op_code_layer not in ("ok", "pass", "passed", "not_applicable"):
            op_codes_blocked += len(result.op_codes)
    block["supplement"] = {
        "diag_codes_total": diag_codes_total,
        "diag_codes_blocked": diag_codes_blocked,
        "op_codes_total": op_codes_total,
        "op_codes_blocked": op_codes_blocked,
    }
    return block


def build_notes(mer: dict[str, Any], results: list[GoldCaseResult]) -> list[str]:
    notes: list[str] = []
    cases_total = len(results)
    annotated_cases = len({r.case_id for r in results if r.annotations})
    notes.append(
        f"**truth 只取人工标注**：分母是**有独立人工标注**的病历份数"
        f"（{annotated_cases}/{cases_total} 例），"
        "truth 全部来自 `tests/gold/annotations.jsonl`（人工逐条标注）。"
        "**不拿病历包自己的结构化行当答案** —— 那正是产品的输入，"
        "拿输入当答案会得到必然为真的分数。"
    )
    notes.append(
        "**填写正确（-03 / -05）**：产品按规则取到的主诊断 / 主手术候选与标注逐字相等记正确；"
        "标注判「口径冲突 / 文书自相矛盾」的例，产品必须**不自动择一**"
        "（把冲突交人工）才记正确 —— 「乱填一个」比「不填」更糟。"
    )
    notes.append(
        "**编码正确（-04 / -06）**：官方定义是「编码符合国家统一发布的"
        "《疾病分类与代码国家临床版》要求」。本轮以产品 R12 / R13 三层校验"
        "（结构 → 字典映射 → 业务）的结论为准；标注判「字典未覆盖」的例，"
        "产品必须**显式标记**而非静默通过，标注判「结构不合格 / 字段缺失」的例，"
        "产品必须**显式报错**。"
    )
    supplement = mer.get("supplement", {})
    if supplement.get("diag_codes_blocked") or supplement.get("op_codes_blocked"):
        notes.append(
            f"**本轮编码指标为什么低**：金标准语料里的编码写作**医保版 6 位**"
            f"（如 K35100 / 470700），而病案首页按国家临床版要求写"
            f"**带小数点的临床版**（如 K35.9 / 47.07）。"
            f"守门把语料里 {supplement.get('diag_codes_total', 0)} 条诊断码中的 "
            f"{supplement.get('diag_codes_blocked', 0)} 条、"
            f"{supplement.get('op_codes_total', 0)} 条手术码中的 "
            f"{supplement.get('op_codes_blocked', 0)} 条在结构层拦下 —— "
            "**拦下不等于产品编错码**，恰恰是 R12 / R13 存在的意义："
            "宁可拦住让人改，也不让它原样进首页。"
        )
    notes.append(
        "**与工具级口径分层**：本节是**病历级**（一份病历算一个分子）；"
        "`reports/gold-matrix.md` 的 precision / recall / 拒判率是**字段级**"
        "（一条标注算一个样本）。两者分母不同，不可互相替代或相加。"
    )
    notes.append(
        "**生成集不参与**：合成语料与 `tests/stress/` 由生成器自产，"
        "拿它算正确率是自证循环，因此本节分母只用人工标注子集；"
        "合成语料只用于第 2 节的耗时与规模实测。"
    )
    return notes


def run(
    out_dir: Path,
    *,
    corpus_limit: int = 0,
    gold_limit: int = 0,
    include_peer: bool = True,
) -> dict[str, Any]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    corpus_provenance = ensure_corpus(corpus_limit)
    corpus_cases = collect_corpus_cases(corpus_limit)
    gold_cases = collect_gold_cases(gold_limit)
    annotations = load_gold_annotations()

    timings: list[CaseTiming] = []
    per_field: list[float] = []

    # 预热一次（首次调用含模块级初始化，不计入统计）
    if corpus_cases:
        warm = corpus_cases[0]
        package = load_case_pack(warm)
        orchestrator = ExtractionOrchestrator(
            registry=build_default_registry(),
            required_fields=["主要诊断", "主要手术", "离院方式"],
        )
        try:
            orchestrator.run(package)
        except NotConvergedError:
            pass

    for case_dir in corpus_cases:
        timing = measure_case(case_dir, "corpus")
        timings.append(timing)
        package, state, _ = run_product_path(case_dir)
        per_field.extend(confirm_case(package, state)["per_field_s"])

    gold_results: list[GoldCaseResult] = []
    gold_results_alt: list[GoldCaseResult] = []
    alt_dictionary = None
    alt_dictionary_path = GOLD_DIR / "icd_sample_dictionary.json"
    if alt_dictionary_path.exists():
        alt_dictionary = load_icd_dictionary(alt_dictionary_path)
    for case in gold_cases:
        result = evaluate_gold_case(case, annotations)
        gold_results.append(result)
        if alt_dictionary is not None:
            gold_results_alt.append(evaluate_gold_case(case, annotations, dictionary=alt_dictionary))
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = materialize_case(case, Path(tmp) / "case")
            timing = measure_case(case_dir, "gold")
            timings.append(timing)
            package, state, _ = run_product_path(case_dir)
            per_field.extend(confirm_case(package, state)["per_field_s"])

    timing_block = build_timing_block(timings, per_field)
    mer_block = build_mer_block(gold_results)
    mer_block["notes"] = build_notes(mer_block, gold_results)
    alt_block = build_mer_block(gold_results_alt) if gold_results_alt else None

    total_median = timing_block["machine_side"]["total"]["median"]
    baseline_low, baseline_high = HUMAN_BASELINE_SECONDS
    conclusions = [
        f"**耗时**：产品机器侧整份中位数 {sec(total_median)}"
        f"（{timing_block['machine_side']['total']['n']} 份实测），"
        f"占人工基线下限（{minutes(baseline_low)}）的 "
        f"{pct(total_median / baseline_low if baseline_low else 0)}；"
        f"单栏确认中位数 {sec(timing_block['per_field'].get('median', 0))}。"
        "省掉的是翻找与誊抄，判断仍由编码员做。",
        f"**病历级**（分母 = 有独立人工标注的病历份数）："
        f"MER-TQ-03 主要诊断填写正确率 {pct(mer_block['MER-TQ-03']['rate'])}"
        f"（{mer_block['MER-TQ-03']['correct']}/{mer_block['MER-TQ-03']['denominator']} 例）、"
        f"MER-TQ-04 主要诊断编码正确率 {pct(mer_block['MER-TQ-04']['rate'])}"
        f"（{mer_block['MER-TQ-04']['correct']}/{mer_block['MER-TQ-04']['denominator']} 例）、"
        f"MER-TQ-05 主要手术填写正确率 {pct(mer_block['MER-TQ-05']['rate'])}"
        f"（{mer_block['MER-TQ-05']['correct']}/{mer_block['MER-TQ-05']['denominator']} 例）、"
        f"MER-TQ-06 主要手术编码正确率 {pct(mer_block['MER-TQ-06']['rate'])}"
        f"（{mer_block['MER-TQ-06']['correct']}/{mer_block['MER-TQ-06']['denominator']} 例）。",
        "**功能缺口**：同机制族开源核对器读的是已填好的首页导出表，"
        "且明写不联网、不调模型、不写盘；本产品多出「从多份文书取材」"
        "「字段级出处」「写回提交」三段 —— 这三段正是它们不做的事。",
    ]
    limitations = [
        "**耗时里没有人的时间**：本轮无人工被试，编码员读原文句并下判断的耗时未测；"
        "40–60 分钟/份是文档口径的基线，不是本轮实测值。"
        "院内复测协议：选同一批 10 份病历包，2 名编码员分别手工填与用本产品逐条确认，"
        "各计 3 轮，取中位数，再按同一口径比。",
        "**样本量与代表性**：30 例人工标注子集是脱敏教学样例，"
        "不代表任一家医院的真实水平；合成语料 320 份只用于规模与鲁棒性，"
        "不参与正确率统计。",
        "**编码正确率受字典表限制**：本轮字典表是样例快照，"
        "接院内真实字典表（`CF_ICD_DICTIONARY`）后，"
        "字典映射层的结论会变，MER-TQ-04 / -06 须重算。",
        "**金标准语料的编码形态**：语料里的编码是医保版 6 位写法，"
        "与病案首页的临床版写法不一致；本轮据此报「守门拦截率」，"
        "而非把拦截算成产品编错。",
    ]

    report = {
        "schema": "frontpage-fill/benchmark/1",
        "timing": timing_block,
        "mer_tq": mer_block,
        "mer_tq_alt_regime": alt_block,
        "conclusions": conclusions,
        "limitations": limitations,
        "human_baseline_seconds": {"low": baseline_low, "high": baseline_high},
        "corpus_provenance": corpus_provenance,
    }

    (out_dir / "benchmark.md").write_text(render_markdown(report), encoding="utf-8")
    (out_dir / "benchmark.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="benchmark：耗时实测 + 病历级 MER-TQ 四项 + 功能缺口对照")
    parser.add_argument("--out", default=str(DEFAULT_REPORT_DIR), help="报告输出目录（默认 reports/）")
    parser.add_argument("--corpus-limit", type=int, default=0, help="合成语料份数上限（0 = 全部）")
    parser.add_argument("--gold-limit", type=int, default=0, help="金标准例数上限（0 = 全部）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = run(Path(args.out), corpus_limit=args.corpus_limit, gold_limit=args.gold_limit)
    timing = report["timing"]
    mer = report["mer_tq"]
    print(
        f"耗时实测：{timing['machine_side']['total']['n']} 份病历包，"
        f"整份中位数 {sec(timing['machine_side']['total']['median'])}，"
        f"单栏确认中位数 {sec(timing['per_field'].get('median', 0))}"
    )
    print(
        f"病历级四项（分母 {mer['MER-TQ-03']['denominator']} 例）："
        f"MER-TQ-03 {pct(mer['MER-TQ-03']['rate'])} / "
        f"MER-TQ-04 {pct(mer['MER-TQ-04']['rate'])} / "
        f"MER-TQ-05 {pct(mer['MER-TQ-05']['rate'])} / "
        f"MER-TQ-06 {pct(mer['MER-TQ-06']['rate'])}"
    )
    print(f"报告已写出：{Path(args.out) / 'benchmark.md'} / {Path(args.out) / 'benchmark.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
