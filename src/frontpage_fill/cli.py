"""CLI 运维通道（岗位日常入口是桌面窗口）。

子命令：
- ``extract``：跑一份住院病历包，产出带出处的首页候选值与取材轨迹
- ``run``：运维跑单 —— 取材 + 守门 + 三态统计，产出候选 CSV、守门报告与轨迹
- ``replay``：从轨迹 JSON 重建字段候选与出处，输出可读复盘文本
- ``export``：导出三件套 —— 病案首页填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON
- ``submit``：端到端跑一单 —— 候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出
- ``eval``：跑金标准回归（precision / recall / 拒判率），并判门槛
- ``doctor``：环境变量与端点连通性自检（凭据位只报有没有配，不报明文）
- ``primary-diagnosis``：跑主要诊断候选判定（模型给候选与理由），产出候选 CSV
  与待确认清单（模型不可达时只给来源原文片段与出处位置，不选值）
- ``main-operation``：跑主要手术的选择与排序（第二十二条），产出候选 CSV 与
  排序 / 规则判定 JSON（模型不可达时仍给确定性的候选与规则判定）
- ``other-diagnosis``：跑其他诊断的排序（第十九条：并发症先于合并症），产出排序清单
  CSV 与规则判定 JSON（只重排顺序，不改诊断内容）
- ``admission-condition``：跑入院病情标志判定（取值域无 / 有 / 入院前已有 / 非本次入院），
  产出逐条诊断候选 CSV 与待确认清单（模型不可达时只给来源原文片段与出处位置，不选值）
- ``anchor``：出处回放 —— 字段 → 出处 → 原文句（2 步），并随当前原文校验锚点；
  原文被改写 / 区间越界 / 来源缺失都显式报错，不静默改区间

CLI 是**运维与排障通道**，不是岗位日常入口：编码员日常在桌面窗口里干活，
CLI 用来在窗口之外做「跑一份 / 复盘一单 / 导一批 / 跑回归 / 自检环境」。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from .adapters.file_drop import load_case_pack
from .agent.registry import ToolRegistry, build_default_registry
from .agent.trace import (
    TraceCollector,
    TracedGateway,
    digest_of,
    save_trace_batch,
)
from .degrade import ModelBackedExtraction, build_model_jobs, snapshot_path
from .errors import ErrorCode, ExtractionError, NotConvergedError
from .export import audit_rows_from_csv, export_bundle
from .guard import GuardEngine
from .models import CasePackage, FieldCandidate, FieldStatus
from .ops.doctor import check_env
from .ops.gold_eval import render_summary, run_gold_eval, summarize
from .ops.inbound import (
    SOURCE_FILE,
    SOURCE_HIS,
    SOURCE_REPORT,
    SOURCES,
    inbound_summary,
    load_inbound,
)
from .ops.pipeline import (
    CSV_COLUMNS,
    build_trace_document,
    caliber_guardrail,
    candidate_rows,
    evaluate_guard,
    extract_state,
    write_candidates_csv,
    write_guard_report,
)
from .ops.replay import anchor_statuses, load_replay_source, render_replay
from .ops.submit_flow import (
    EXIT_GUARD_BLOCKED,
    EXIT_NOT_CONVERGED,
    EXIT_OK,
    EXIT_PENDING_ACK,
    EXIT_PENDING_FIELDS,
    EXIT_REJECTED,
    EXIT_SUBMIT_ERROR,
    EXIT_USAGE,
    ConfirmationInstruction,
    parse_instruction,
    run_submit_flow,
)
from .state.pending import PendingList
from .tools.evidence_anchor import AnchorStatus, replay_all_anchors, replay_field_anchor
from .tools.main_operation import MainOperationTool
from .tools.admission_condition import AdmissionConditionTool
from .tools.other_diagnosis_order import OtherDiagnosisOrderTool
from .tools.primary_diagnosis import PrimaryDiagnosisTool
from .tristate import failure_counts, status_counts

#: 候选 CSV 的列真源在 ``ops/pipeline.py``（CLI 与提交链路共用一份表头）。

#: 主要诊断候选 CSV 的列（与 ``frontpage-candidates.csv`` 分开落盘：这一张是
#: 「模型给了哪几条候选、各自的理由与出处」，没有口径 / 跨来源冲突两列）。
PRIMARY_CANDIDATE_COLUMNS = [
    "字段名",
    "候选值",
    "理由",
    "置信",
    "出处文书",
    "出处定位",
    "原文句",
    "依据",
    "依据类型",
    "风险标记",
    "MDC 影响",
    "备注",
]


def build_registry() -> ToolRegistry:
    """按名字键登记取材工具（登记不实例化，取用时惰性构造）。"""
    return build_default_registry()


def _resolve_model_gateway() -> Optional[Any]:
    """按环境变量建模型网关；配置缺失返回 ``None``（由调用方走降级路径）。

    与工具层 ``PrimaryDiagnosisTool._resolve_gateway`` 同一口径：配置缺失
    不是异常，是「这次没法调模型」——调用方据此降级并留痕，不静默。
    """
    try:
        from .gateway.model_gateway import ModelGateway

        return ModelGateway()
    except ExtractionError:
        return None


def _save_trace_batch(
    collector: TraceCollector,
    out_dir: Path,
    package: CasePackage,
) -> Optional[Path]:
    """落可审计的轨迹批次（文件名带住院号 + 提交版本）。

    缺住院号时**显式报出来**（没有权威主键的轨迹事后对不上是哪一单），
    但不打断本次取材 —— 候选 CSV 与运行快照已经落盘，取材成果不该因为
    轨迹批次落不下去而白跑。
    """
    try:
        artifacts = save_trace_batch(
            collector,
            out_dir,
            inpatient_no=package.inpatient_no,
            submit_version=1,
            case_digest=digest_of(package.to_dict()),
        )
    except ExtractionError as err:
        print(f"可审计轨迹批次未落盘：[{err.code.value}] {err.message}", file=sys.stderr)
        return None
    return artifacts.trace_path


def _extract_state(
    package: CasePackage,
) -> tuple[CasePackage, Any, Optional[NotConvergedError]]:
    """跑一遍取材，返回 ``(病历包, 编排状态, 未收敛异常)``。

    实现放在 ``ops/pipeline.py``：CLI 运维通道与端到端提交链路必须走**同一段**
    取材代码，两处各写一遍迟早长得不一样。
    """
    return extract_state(package)


def _candidate_rows(state: Any) -> list[dict[str, Any]]:
    """候选 → 候选 CSV 的行（口径冲突 / 来源冲突两列一并标上）。"""
    return candidate_rows(state)


def _write_candidates_csv(rows: list[dict[str, Any]], path: Path) -> Path:
    """候选 CSV 落盘（UTF-8-BOM：Excel 双击可直接打开，不乱码）。"""
    return write_candidates_csv(rows, path)


def _build_trace_document(package: CasePackage, state: Any, guardrail: dict[str, Any]) -> dict[str, Any]:
    """取材轨迹文档（``extract`` / ``run`` / ``export`` 共用一份形状）。

    实现放在 ``ops/pipeline.py``：桌面界面的三件套导出要落**同一份**轨迹，
    两份实现迟早长得不一样，而长得不一样的轨迹没人敢拿去复盘。
    """
    return build_trace_document(package, state, guardrail)


def _caliber_guardrail(package: CasePackage) -> dict[str, Any]:
    """口径护栏结论（清单口径 ≠ 首页口径）。"""
    return caliber_guardrail(package)


def run_extract(case_path: Path, out_dir: Path) -> int:
    """跑一份病历包 → 候选值 CSV + 取材轨迹 JSON。"""
    package, state, not_converged = _extract_state(load_case_pack(case_path))

    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "frontpage-candidates.csv"
    trace_path = out_dir / "extraction-trace.json"

    rows = _candidate_rows(state)
    _write_candidates_csv(rows, csv_path)

    guardrail = _caliber_guardrail(package)
    guard_path = out_dir / "caliber-guardrail.json"
    guard_path.write_text(json.dumps(guardrail, ensure_ascii=False, indent=2), encoding="utf-8")

    trace = _build_trace_document(package, state, guardrail)
    trace_path.write_text(json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")

    # 可审计轨迹批次：工具调用逐条留痕（耗时 / 状态 / 失败 / 降级），
    # 文件名带住院号 + 提交版本 —— 与幂等键同源，事后不必靠时间对齐是哪一单。
    collector = TraceCollector(
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        label="extract",
    )
    collector.begin_run("extract")
    collector.ingest_tool_calls(state.tool_calls)
    batch_path = _save_trace_batch(collector, out_dir, package)

    # 统计口径：按**终态**数栏位，不按候选条数数 —— 一栏有三条候选也只算一栏。
    counts = status_counts(state.field_outcomes())
    causes = failure_counts(state.field_outcomes())
    print(f"病例包：{case_path}")
    print(f"住院号：{package.inpatient_no or '（未取到）'}　病案号：{package.case_no or '（未取到）'}")
    print(f"取材轮次：{state.round_index}　工具调用：{len(state.tool_calls)}　候选行：{len(rows)}")
    print(
        f"取到值字段：{counts['filled']}　来源中确无：{counts['absent']}"
        f"　失败字段：{counts['failed']}　收敛：{'是' if state.converged else '否'}"
    )
    if counts["failed"]:
        # 失败按成因分列：取材失败该重试取材，出处失效该人工核对原文。
        print(
            f"　其中取材失败：{causes['extraction']}（需重试取材）"
            f"　出处失效：{causes['provenance']}（原文被改写，需人工核对）"
        )
    if state.gap_fields:
        print(f"未收敛，缺口字段：{'、'.join(state.gap_fields)}")
    if state.blocked_fields:
        print(f"其中被取材失败卡住：{'、'.join(state.blocked_fields)}")
    print(f"候选值：{csv_path}")
    print(f"口径核对：{_guardrail_text(guardrail)}")
    adjudicated = sorted({c.field_name for c in state.candidates if c.needs_adjudication})
    if adjudicated:
        print(f"待人工裁定（口径冲突，两值并列）：{'、'.join(adjudicated)}")
    if state.consistency_states:
        summary = "；".join(
            f"{name} {_consistency_text(state_name)}"
            for name, state_name in state.consistency_states.items()
        )
        print(f"跨来源一致性：{summary}")
    if state.source_conflicts:
        fields = sorted({str(conflict.get("field_name")) for conflict in state.source_conflicts})
        print(f"待人工裁定（跨来源冲突，两值并列）：{'、'.join(fields)}")
    print(f"取材轨迹：{trace_path}")
    if batch_path is not None:
        print(f"可审计轨迹批次：{batch_path}")
    if not_converged is not None:
        # 退出码 3 = 编排未收敛（区别于 2 = 提取失败）：产物已落盘，缺口字段见上
        return 3
    return 0


def run_primary_diagnosis(case_path: Path, out_dir: Path, pending_path: Path) -> int:
    """跑主要诊断候选判定 → 候选 CSV + 待确认清单。

    这条命令**不选值**：模型给的是候选与理由，取值由编码员在界面上逐条确认。
    待确认清单落盘（``out/pending-confirmations.json``），编码员下班前可把它交给
    质控岗；再次运行时清单与上一轮比对，主要诊断换了取值会提示 MDC 归属随之改变。

    模型不可达 / 结构化校验失败时**不静默**：该栏落 ``failed``，来源原文片段与
    出处位置照落盘（``out/primary-diagnosis-degraded.json``），退出码 4 表示降级。
    """
    package = load_case_pack(case_path)
    pending = PendingList.read(pending_path)

    # 模型调用留痕：网关外层套一层 TracedGateway，这一次调用的耗时 / 用量 /
    # 请求 id / 输入与输出摘要哈希 / 是否降级，逐条落进轨迹。
    collector = TraceCollector(
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        label="primary-diagnosis",
    )
    collector.begin_run("primary-diagnosis")
    gateway = _resolve_model_gateway()
    if gateway is None:
        # 网关没配起来：这次调用根本发不出去 —— 记一条降级模型调用，
        # 免得事后看轨迹时以为「模型没被调用过」。
        collector.record_model(
            tool="primary_diagnosis",
            field_name="主要诊断",
            is_degraded=True,
            error_code=ErrorCode.MODEL_CONFIG_INVALID.value,
            error_message="模型网关未配置（缺 CF_MODEL_BASE_URL / CF_MODEL_API_KEY / CF_MODEL_NAME）",
        )
        tool = PrimaryDiagnosisTool(pending=pending)
    else:
        tool = PrimaryDiagnosisTool(
            gateway=TracedGateway(
                gateway,
                collector,
                tool="primary_diagnosis",
                field_name="主要诊断",
            ),
            pending=pending,
        )
    try:
        result = tool.invoke({}, package)
    finally:
        close = getattr(gateway, "close", None)
        if callable(close):
            close()

    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "primary-diagnosis-candidates.csv"
    pending_out = out_dir / "pending-confirmations.json"
    status = result.analysis_status

    if status is FieldStatus.FAILED:
        # 工具这一趟判失败 → 模型调用标降级（模型答了但产出不可用 / 压根没答）。
        collector.degrade_last_model_call(str(result.metadata.get("reason") or ""))
        degraded_path = out_dir / "primary-diagnosis-degraded.json"
        degraded_path.write_text(
            json.dumps(
                {
                    "analysis_status": status.value,
                    "error_code": result.metadata.get("error_code", ""),
                    "reason": result.metadata.get("reason", ""),
                    "raw_excerpts": result.metadata.get("raw_excerpts", []),
                    "rejected_candidates": result.metadata.get("rejected_candidates", []),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"病例包：{case_path}")
        print(
            f"主要诊断候选未产出（{result.metadata.get('error_code', '')}）："
            f"{result.metadata.get('reason', '')}"
        )
        print(f"来源原文片段与出处位置：{degraded_path}")
        batch_path = _save_trace_batch(collector, out_dir, package)
        if batch_path is not None:
            print(f"可审计轨迹批次：{batch_path}")
        print("未选值、未填字段、未提交 —— 等模型可达后重跑，或由编码员直接判断")
        return 4

    rows: list[dict[str, Any]] = []
    impact = result.metadata.get("mdc_impact") or {}
    for candidate in result.payload:
        evidence = candidate.evidence
        rows.append(
            {
                "字段名": candidate.field_name,
                "候选值": candidate.value or "",
                "理由": _reason_from_note(candidate.note),
                "置信": candidate.confidence,
                "出处文书": evidence.doc_type if evidence else "",
                "出处定位": evidence.locator() if evidence else "",
                "原文句": evidence.quote if evidence else "",
                "依据": candidate.basis,
                "依据类型": candidate.basis_kind,
                "风险标记": "高风险" if "高风险" in (candidate.note or "") else "",
                "MDC 影响": impact.get("hint", "") if impact.get("changed") else "",
                "备注": candidate.note,
            }
        )

    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=PRIMARY_CANDIDATE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    pending.write(pending_out)

    print(f"病例包：{case_path}")
    print(f"主要诊断候选：{len(rows)} 条（候选，不是结论；每条带理由与出处）")
    for row in rows:
        print(f"  · {row['候选值']}（置信 {row['置信']:.2f}，依据类型：{row['依据类型']}）")
        print(f"    出处：{row['出处定位']}")
    if impact.get("changed"):
        print(f"MDC 影响：{impact.get('hint', '')}")
    print(f"候选清单：{csv_path}")
    print(f"待确认清单：{pending_out}")
    batch_path = _save_trace_batch(collector, out_dir, package)
    if batch_path is not None:
        print(f"可审计轨迹批次：{batch_path}")
    print("未自动选定任何一条 —— 请由编码员逐条确认")
    return 0


def run_degrade(
    case_path: Path,
    out_dir: Path,
    pending_path: Path,
    *,
    resume: bool = False,
) -> int:
    """跑模型相关的那两栏取材（主要诊断候选 / 入院病情标志）。

    这一条命令是**降级路径**的产品入口：模型不可达、读取超时或结构化校验失败
    时，它只交出**来源原文片段与出处位置**，不自动选值、不填字段、不提交，
    整单停在 ``extracting``（状态不被误推进）。

    ``--resume``：模型恢复后重跑同一单。已解决的栏**不再调模型**
    （不重复计费），只补上一轮失败的那一栏；提交走幂等键，同键不重复提交。

    退出码：0 = 候选齐备（可交人工确认）；4 = 降级（未选值、未填字段、未提交）。
    """
    package = load_case_pack(case_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    pending = PendingList.read(pending_path)

    collector = TraceCollector(
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        label="degrade",
    )
    collector.begin_run("resume" if resume else "degrade")

    gateway = _resolve_model_gateway()
    jobs = build_model_jobs(gateway=gateway, pending=pending)
    runner = ModelBackedExtraction(
        gateway=gateway,
        collector=collector,
        submit_version=1,
        snapshot_dir=out_dir,
    )

    if resume:
        snapshot_file = snapshot_path(out_dir, package.inpatient_no or "", 1)
        outcome = runner.resume(package, jobs=jobs, snapshot=snapshot_file)
    else:
        outcome = runner.run(package, jobs=jobs)

    pending.write(pending_path)

    report_path = out_dir / "degradation.json"
    report_path.write_text(
        json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"病例包：{case_path}")
    print(
        f"整单状态：{outcome.order_state}"
        f"　降级：{'是' if outcome.degraded else '否'}"
        f"　取到值 {len(outcome.filled_fields)} 栏"
        f"　来源中确无 {len(outcome.absent_fields)} 栏"
        f"　失败 {len(outcome.failed_fields)} 栏"
    )
    if outcome.reused_fields:
        print(f"复用上一轮候选（未重复调用模型）：{'、'.join(outcome.reused_fields)}")
    if outcome.degraded:
        for event in outcome.events:
            print(
                f"  · {event.field_name}：降级（{event.error_code}）"
                f" —— 下一步：{event.next_action}"
            )
            print(f"    {event.reason}")
        print(f"原文候选片段与出处位置：{len(outcome.raw_excerpts)} 条")
        print(f"降级报告：{report_path}")
        print("未选值、未填字段、未提交 —— 等模型可达后重跑（--resume），或由编码员人工判断")
        return 4
    for name in outcome.filled_fields:
        print(f"  · {name}：已产出候选（未自动选定）")
    print(f"降级报告：{report_path}")
    if outcome.snapshot_path:
        print(f"续跑快照：{outcome.snapshot_path}")
    batch_path = _save_trace_batch(collector, out_dir, package)
    if batch_path is not None:
        print(f"可审计轨迹批次：{batch_path}")
    print("未自动选定任何一条 —— 请由编码员逐条确认")
    return 0


def _reason_from_note(note: str) -> str:
    """从候选备注里取回理由（备注是「理由：…；依据类型：…」的拼装）。"""
    text = note or ""
    if not text.startswith("理由："):
        return ""
    rest = text[len("理由：") :]
    for separator in ("；依据类型：", "；该字段影响 MDC 归属", "；【高风险】"):
        if separator in rest:
            return rest.split(separator)[0]
    return rest


#: 主要手术候选 CSV 的列。
MAIN_OPERATION_COLUMNS = [
    "字段名",
    "候选值",
    "状态",
    "取值来源",
    "出处文书",
    "出处定位",
    "原文句",
    "依据",
    "依据类型",
    "置信",
    "规则判定",
    "待人工裁定",
    "备注",
]


def run_main_operation(case_path: Path, out_dir: Path) -> int:
    """跑主要手术的选择与排序 → 候选 CSV + 排序 / 规则判定 JSON。

    这条命令**不选值**：它给的是候选与两条规则的判定结论，取值由编码员逐条确认。
    规则判定逐条落盘（「主手术在首行」「主手术与主要诊断有对应关系」），判定为
    「不满足」或「判不了」的条目在 CSV 里标出来，编码员照着核。

    退出码：0 正常产出；3 = 判不出主手术（来源没标主要项且模型不可达）；
    4 = 降级（模型不可达，本次取来源能确定的主手术，待人工确认）。
    """
    package = load_case_pack(case_path)
    result = MainOperationTool().invoke({}, package)
    out_dir.mkdir(parents=True, exist_ok=True)

    csv_path = out_dir / "main-operation-candidates.csv"
    json_path = out_dir / "main-operation-order.json"
    status = result.analysis_status

    if status is FieldStatus.FAILED:
        json_path.write_text(
            json.dumps(
                {
                    "analysis_status": status.value,
                    "error_code": result.metadata.get("error_code", ""),
                    "reason": result.metadata.get("reason", ""),
                    "operations": result.metadata.get("operations", []),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"病例包：{case_path}")
        print(
            f"主手术未产出（{result.metadata.get('error_code', '')}）："
            f"{result.metadata.get('reason', '')}"
        )
        print(f"手术清单与规则判定：{json_path}")
        return 3

    checks = result.metadata.get("rule_checks") or []
    rule_text = "；".join(f"{item['rule']}：{item['verdict']}" for item in checks)
    rows: list[dict[str, Any]] = []
    for candidate in result.payload:
        evidence = candidate.evidence
        rows.append(
            {
                "字段名": candidate.field_name,
                "候选值": candidate.value or "",
                "状态": candidate.status.value,
                "取值来源": result.metadata.get("selection_source", ""),
                "出处文书": evidence.doc_type if evidence else "",
                "出处定位": evidence.locator() if evidence else "",
                "原文句": evidence.quote if evidence else "",
                "依据": candidate.basis,
                "依据类型": candidate.basis_kind,
                "置信": candidate.confidence,
                "规则判定": rule_text if candidate.field_name == "主要手术" else "",
                "待人工裁定": "是" if candidate.needs_adjudication else "",
                "备注": candidate.note,
            }
        )

    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=MAIN_OPERATION_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    json_path.write_text(
        json.dumps(
            {
                "analysis_status": status.value,
                "selection_source": result.metadata.get("selection_source", ""),
                "selection_reason": result.metadata.get("selection_reason", ""),
                "main_operation": result.metadata.get("main_operation", {}),
                "filled_order": result.metadata.get("filled_order", []),
                "operations": result.metadata.get("operations", []),
                "rule_checks": checks,
                "conflicts": result.metadata.get("conflicts", []),
                "primary_diagnosis": result.metadata.get("primary_diagnosis", ""),
                "date_field_status": result.metadata.get("date_field_status", ""),
                "degraded": result.metadata.get("degraded", False),
                "auto_selected": result.metadata.get("auto_selected", False),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print(f"病例包：{case_path}")
    main_op = result.metadata.get("main_operation") or {}
    print(
        f"主手术候选：{main_op.get('name', '')}"
        f"（取值来源：{result.metadata.get('selection_source', '')}）"
    )
    for item in checks:
        print(f"  · {item['rule']}：{item['verdict']} —— {item['reason']}")
    print(f"候选清单：{csv_path}")
    print(f"排序与规则判定：{json_path}")
    if result.metadata.get("date_field_status") == "failed":
        print("手术日期缺失 —— 该栏落 failed，待补（不静默留空）")
    if result.metadata.get("degraded"):
        print("模型不可达 —— 本次取来源能确定的主手术，待人工确认")
    print("未自动选定 —— 请由编码员逐条确认")
    return 4 if result.metadata.get("degraded") else 0


#: 其他诊断排序 CSV 的列。
OTHER_DIAGNOSIS_COLUMNS = [
    "序号",
    "诊断名称",
    "诊断代码",
    "归类",
    "归类依据",
    "顺序依据",
    "顺序依据类型",
    "状态",
    "出处文书",
    "出处定位",
    "原文句",
    "备注",
]


def run_other_diagnosis(case_path: Path, out_dir: Path, hint: str = "") -> int:
    """跑其他诊断的排序（第十九条）→ 排序清单 CSV + 规则判定 JSON。

    这条命令**只重排顺序**：诊断名称、诊断代码、条目数量一概不动。它给的是
    「按并发症先于合并症排好的顺序 + 每条的顺序依据 + 每条的出处」，取值仍由
    编码员逐条确认。

    退出码：0 正常产出；3 = 本栏判不出（来源取材失败，或每条都缺诊断编码）。
    """
    package = load_case_pack(case_path)
    result = OtherDiagnosisOrderTool().invoke({"hint": hint}, package)
    out_dir.mkdir(parents=True, exist_ok=True)

    csv_path = out_dir / "other-diagnosis-order.csv"
    json_path = out_dir / "other-diagnosis-order.json"
    status = result.analysis_status

    if status is FieldStatus.FAILED:
        json_path.write_text(
            json.dumps(
                {
                    "analysis_status": status.value,
                    "error_code": result.metadata.get("error_code", ""),
                    "reason": result.metadata.get("reason", ""),
                    "ordered": result.metadata.get("ordered", []),
                    "rule_checks": result.metadata.get("rule_checks", []),
                    "source_failures": result.metadata.get("source_failures", []),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"病例包：{case_path}")
        print(
            f"其他诊断排序未产出（{result.metadata.get('error_code', '')}）："
            f"{result.metadata.get('reason', '')}"
        )
        print(f"排序清单与规则判定：{json_path}")
        return 3

    ordered = list(result.metadata.get("ordered") or [])
    rows: list[dict[str, Any]] = []
    for index, entry in enumerate(ordered):
        candidate = result.payload[index] if index < len(result.payload) else None
        rows.append(
            {
                "序号": index + 1,
                "诊断名称": entry.get("name", ""),
                "诊断代码": entry.get("code", ""),
                "归类": entry.get("tier", ""),
                "归类依据": entry.get("tier_reason", ""),
                "顺序依据": entry.get("order_reason", ""),
                "顺序依据类型": entry.get("order_basis_kind", ""),
                "状态": candidate.status.value if candidate else "",
                "出处文书": entry.get("source_name", ""),
                "出处定位": entry.get("locator", ""),
                "原文句": entry.get("quote", ""),
                "备注": candidate.note if candidate else "",
            }
        )

    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=OTHER_DIAGNOSIS_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    checks = result.metadata.get("rule_checks") or []
    json_path.write_text(
        json.dumps(
            {
                "analysis_status": status.value,
                "basis": result.metadata.get("basis", ""),
                "classify_basis": result.metadata.get("classify_basis", ""),
                "ordered": ordered,
                "rule_checks": checks,
                "intra_tier": result.metadata.get("intra_tier", {}),
                "missing_code_entries": result.metadata.get("missing_code_entries", []),
                "source_failures": result.metadata.get("source_failures", []),
                "auto_selected": result.metadata.get("auto_selected", False),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print(f"病例包：{case_path}")
    print(f"其他诊断：{len(rows)} 条（只重排顺序，不改诊断内容）")
    for row in rows:
        print(f"  {row['序号']}. {row['诊断名称']}（{row['归类']}）")
        print(f"     顺序依据：{row['顺序依据']}")
        print(f"     出处：{row['出处定位']}")
    for item in checks:
        print(f"  · {item['rule']}：{item['verdict']} —— {item['reason']}")
    intra = result.metadata.get("intra_tier") or {}
    if intra.get("note"):
        print(f"同层顺序：{intra['note']}")
    missing = result.metadata.get("missing_code_entries") or []
    if missing:
        print(f"缺诊断编码待补：{'、'.join(missing)}（该条落 failed，不静默通过）")
    print(f"排序清单：{csv_path}")
    print(f"排序与规则判定：{json_path}")
    print("未自动选定 —— 请由编码员逐条确认")
    return 0


#: 入院病情标志候选 CSV 的列。
ADMISSION_CONDITION_COLUMNS = [
    "字段名",
    "诊断名称",
    "候选值",
    "理由",
    "置信",
    "来源已填取值",
    "来源比对",
    "出处文书",
    "出处定位",
    "原文句",
    "依据类型",
    "备注",
]


def run_admission_condition(
    case_path: Path,
    out_dir: Path,
    pending_path: Path,
    hint: str = "",
) -> int:
    """跑入院病情标志判定 → 逐条诊断候选 CSV + 待确认清单。

    这条命令**不置值**：模型给的是候选与理由，取值由编码员逐条确认（未确认
    不进提交体）。取值域固定四档（无 / 有 / 入院前已有 / 非本次入院），域外取值
    一律拒收并留痕。

    退出码：0 正常产出；4 = 降级（模型不可达 / 结构化校验失败 / 锚点漂移，
    该栏落 failed，原文片段与出处位置照落盘）；3 = 来源中确无从判定的依据。
    """
    package = load_case_pack(case_path)
    pending = PendingList.read(pending_path)
    tool = AdmissionConditionTool(pending=pending)
    result = tool.invoke({"hint": hint}, package)

    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "admission-condition-candidates.csv"
    json_path = out_dir / "admission-condition-details.json"
    status = result.analysis_status

    if status is FieldStatus.FAILED:
        degraded_path = out_dir / "admission-condition-degraded.json"
        degraded_path.write_text(
            json.dumps(
                {
                    "analysis_status": status.value,
                    "error_code": result.metadata.get("error_code", ""),
                    "reason": result.metadata.get("reason", ""),
                    "value_domain": result.metadata.get("value_domain", []),
                    "raw_excerpts": result.metadata.get("raw_excerpts", []),
                    "rejected_candidates": result.metadata.get("rejected_candidates", []),
                    "source_failures": result.metadata.get("source_failures", []),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"病例包：{case_path}")
        print(
            f"入院病情标志候选未产出（{result.metadata.get('error_code', '')}）："
            f"{result.metadata.get('reason', '')}"
        )
        print(f"来源原文片段与出处位置：{degraded_path}")
        print("未选值、未填字段、未提交 —— 等模型可达后重跑，或由编码员直接判断")
        return 4

    details = list(result.metadata.get("admission_conditions") or [])
    by_field = {item.get("field_name"): item for item in details}
    rows: list[dict[str, Any]] = []
    for candidate in result.payload:
        evidence = candidate.evidence
        detail = by_field.get(candidate.field_name) or {}
        rows.append(
            {
                "字段名": candidate.field_name,
                "诊断名称": detail.get("diagnosis", ""),
                "候选值": candidate.value or "",
                "理由": _reason_from_note(candidate.note),
                "置信": candidate.confidence,
                "来源已填取值": detail.get("baseline_flag", ""),
                "来源比对": detail.get("baseline_divergence", ""),
                "出处文书": evidence.doc_type if evidence else "",
                "出处定位": evidence.locator() if evidence else "",
                "原文句": evidence.quote if evidence else "",
                "依据类型": candidate.basis_kind,
                "备注": candidate.note,
            }
        )

    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=ADMISSION_CONDITION_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    json_path.write_text(
        json.dumps(
            {
                "analysis_status": status.value,
                "value_domain": result.metadata.get("value_domain", []),
                "basis": result.metadata.get("basis", ""),
                "admission_conditions": details,
                "missing_diagnoses": result.metadata.get("missing_diagnoses", []),
                "out_of_domain_baselines": result.metadata.get("out_of_domain_baselines", []),
                "rejected_candidates": result.metadata.get("rejected_candidates", []),
                "source_failures": result.metadata.get("source_failures", []),
                "auto_selected": result.metadata.get("auto_selected", False),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    pending.write(out_dir / "pending-confirmations.json")

    print(f"病例包：{case_path}")
    print(
        f"入院病情标志候选：{len(rows)} 条"
        f"（取值域：{' / '.join(result.metadata.get('value_domain', []))}；候选，不是结论）"
    )
    for row in rows:
        print(
            f"  · {row['诊断名称']} → {row['候选值']}"
            f"（置信 {row['置信']:.2f}，依据类型：{row['依据类型']}）"
        )
        print(f"    出处：{row['出处定位']}")
        if row["来源比对"] and row["来源比对"] != "未填":
            print(f"    来源已填取值「{row['来源已填取值']}」：{row['来源比对']}")
    violations = result.metadata.get("out_of_domain_baselines") or []
    for item in violations:
        print(f"  · 取值域违规：{item.get('diagnosis', '')} —— {item.get('reason', '')}")
    missing = result.metadata.get("missing_diagnoses") or []
    if missing:
        print(f"未给出候选的诊断：{'、'.join(str(item.get('name', '')) for item in missing)}")
    print(f"候选清单：{csv_path}")
    print(f"逐条判定明细：{json_path}")
    print("未自动置值 —— 请由编码员逐条确认")
    return 0


def run_anchor(
    case_path: Path | None,
    trace_path: Path | None,
    fields: list[str],
    out_dir: Path,
) -> int:
    """出处回放：字段 → 出处 → 原文句（2 步），并随当前原文校验锚点。

    两种入参：

    - ``--case``：跑一遍取材，再对候选逐条回放；
    - ``--trace``：直接用已有的取材轨迹 JSON 回放（事后复盘，不必重跑取材）。

    锚点校验不通过（原文被改写 / 区间越界 / 来源缺失）时**显式报错**，
    退出码 3，并把该区间的当前内容一并落盘供人工核对。
    """
    if trace_path is not None:
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        package = CasePackage.from_dict(trace.get("case") or {})
        candidates = [FieldCandidate.from_dict(item) for item in trace.get("candidates") or []]
        source = str(trace_path)
    else:
        package, state, _ = _extract_state(load_case_pack(case_path))
        candidates = state.candidates
        source = str(case_path)

    if fields:
        resolutions = [replay_field_anchor(name, candidates, package) for name in fields]
    else:
        resolutions = replay_all_anchors(candidates, package)

    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "anchor-replay.json"
    verified = sum(1 for item in resolutions if item.replayed)
    failed = sum(1 for item in resolutions if item.check is not None and item.check.failed)
    payload = {
        "source": source,
        "fields_requested": list(fields),
        "verified": verified,
        "failed": failed,
        "no_anchor": sum(1 for item in resolutions if item.status is AnchorStatus.NO_ANCHOR),
        "resolutions": [item.to_dict() for item in resolutions],
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"病例包：{source}")
    print(
        f"回放字段：{len(resolutions)}　锚点校验通过：{verified}　"
        f"校验失败：{failed}　无锚点：{payload['no_anchor']}"
    )
    for item in resolutions:
        steps = "；".join(f"第 {step.index} 步 {step.action}" for step in item.steps)
        print(f"  · {item.field_name}：{item.status.value}　{steps or '无从回放'}")
        if item.evidence is not None:
            print(f"    出处：{item.evidence.locator()}")
        if item.quote:
            print(f"    原文句：{item.quote}")
        else:
            print(f"    {item.reason}")
    print(f"回放记录：{json_path}")
    if verified != len(resolutions):
        return 3
    return 0


# —— 运维通道：run / replay / export / eval / doctor ——


def run_case(
    case_path: Optional[Path],
    out_dir: Path,
    *,
    operator: str = "",
    source: str = SOURCE_FILE,
    inpatient_no: str = "",
) -> int:
    """运维跑单：取材 + 守门 + 三态统计 → 候选 CSV、守门报告、轨迹。

    与 ``extract`` 的分工：``extract`` 只取材（竖切产物最小）；``run`` 多走
    一步**守门** —— 把这份首页按规则核一遍：硬违规当场报出来（会拦下提交），
    经验推断的结论进待确认清单（只提示不拦）。运维跑一单时先看守门结论，
    再决定要不要提交。

    ``source`` 选入站形态（文件投递 / HIS 只读视图 / 报告接口）：三种形态取回来
    的是同一个 ``CasePackage``，编排与守门这一层完全一样，换形态换的只是
    「从哪里取」。排障时能直接复现某一形态的现场故障，才不必靠猜。

    退出码：0 = 收敛且无硬违规；3 = 编排未收敛（缺口字段见输出）；
    7 = 守门有硬违规（按规则该拦下，先改字段再提交）。
    """
    package = load_inbound(
        source,
        case_path=case_path,
        inpatient_no=inpatient_no,
    )
    package, state, not_converged = _extract_state(package)

    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = _write_candidates_csv(_candidate_rows(state), out_dir / "frontpage-candidates.csv")

    guardrail = _caliber_guardrail(package)
    guard_report = GuardEngine().evaluate_candidates(state.candidates)
    guard_path = out_dir / "guard-report.json"
    guard_path.write_text(
        json.dumps(
            {
                "inpatient_no": package.inpatient_no,
                "case_no": package.case_no,
                "operator": operator,
                "caliber_guardrail": guardrail,
                **guard_report.to_dict(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    trace_document = _build_trace_document(package, state, guardrail)
    trace_path = out_dir / "frontpage-run.json"
    trace_path.write_text(json.dumps(trace_document, ensure_ascii=False, indent=2), encoding="utf-8")

    collector = TraceCollector(
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        label="run",
    )
    collector.begin_run("run")
    collector.ingest_tool_calls(state.tool_calls)
    batch_path = _save_trace_batch(collector, out_dir, package)

    counts = status_counts(state.field_outcomes())
    causes = failure_counts(state.field_outcomes())
    print(inbound_summary(package, source))
    print(
        f"取材轮次：{state.round_index}　工具调用：{len(state.tool_calls)}"
        f"　候选行：{len(state.candidates)}"
    )
    print(
        f"取到值字段：{counts['filled']}　来源中确无：{counts['absent']}"
        f"　失败字段：{counts['failed']}　收敛：{'是' if state.converged else '否'}"
    )
    if counts["failed"]:
        print(
            f"　其中取材失败：{causes['extraction']}（需重试取材）"
            f"　出处失效：{causes['provenance']}（原文被改写，需人工核对）"
        )
    if state.gap_fields:
        print(f"未收敛，缺口字段：{'、'.join(state.gap_fields)}")
    if state.blocked_fields:
        print(f"其中被取材失败卡住：{'、'.join(state.blocked_fields)}")
    print(f"口径核对：{_guardrail_text(guardrail)}")
    print(
        f"守门：硬违规 {len(guard_report.violations)} 条"
        f"　待确认 {len(guard_report.advisories)} 条"
        f"　判不了 {len(guard_report.indeterminate)} 条"
    )
    for violation in guard_report.violations:
        print(f"  · [{violation.rule_id}] {violation.title}：{violation.message}")
        print(f"    依据：{violation.basis_text()}")
    for advisory in guard_report.advisories[:5]:
        print(f"  · [待确认 {advisory.rule_id}] {advisory.title}：{advisory.message}")
    if len(guard_report.advisories) > 5:
        print(f"  · 其余待确认 {len(guard_report.advisories) - 5} 条见守门报告")
    print(f"候选值：{csv_path}")
    print(f"守门报告：{guard_path}")
    print(f"取材轨迹：{trace_path}")
    if batch_path is not None:
        print(f"可审计轨迹批次：{batch_path}")
    if not_converged is not None:
        return 3
    if guard_report.violations:
        # 守门硬违规：按规则这份首页该被拦下，先改字段再提交。
        return 7
    return 0


def run_replay(trace_path: Path, out_dir: Path) -> int:
    """从轨迹 JSON 重建字段候选与出处，输出可读复盘文本。

    复盘是**事后**动作：病历包已经不在手边，但轨迹还在。复盘从轨迹里把
    候选、出处、锚点校验与确认留痕重建出来 —— 不重跑取材，也能把
    「这一栏为什么填成这个」讲清楚。
    """
    source = load_replay_source(trace_path)
    text = render_replay(source)
    print(text)

    out_dir.mkdir(parents=True, exist_ok=True)
    report = source.to_dict()
    report["anchors"] = anchor_statuses(source)
    json_path = out_dir / "replay-report.json"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    text_path = out_dir / "replay-report.txt"
    text_path.write_text(text + "\n", encoding="utf-8")
    print(f"复盘记录：{json_path}")
    print(f"复盘文本：{text_path}")
    return 0


def run_export(
    *,
    trace_path: Optional[Path],
    case_path: Optional[Path],
    out_dir: Path,
    audit_path: Optional[Path],
    submit_version: int = 1,
) -> int:
    """导出三件套：病案首页填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON。

    素材两个来源二选一：``--trace``（用已有轨迹，不必重跑取材）或
    ``--case``（现跑一份再导）。审计行优先用 ``--audit`` 指定的台账 CSV；
    没有就导**候选态**行（动作列写「未确认（候选态）」，确认人留空）——
    没确认过的事不能写成确认过。

    退出码：0 = 导出成功；2 = 参数不合法（两个来源都没给）。
    """
    if trace_path is None and case_path is None:
        print("export 子命令需要 --trace 或 --case 之一", file=sys.stderr)
        return 2

    candidates: list[FieldCandidate] = []
    audit_rows = None
    trace_document: dict[str, Any] = {}
    inpatient_no = ""
    case_no = ""

    if trace_path is not None:
        source = load_replay_source(trace_path)
        candidates = list(source.candidates)
        inpatient_no = source.inpatient_no
        case_no = source.case_no
        submit_version = source.submit_version or submit_version
        trace_document = json.loads(trace_path.read_text(encoding="utf-8"))
        if audit_path is None and source.audit_rows:
            audit_rows = source.audit_rows
    else:
        package, state, _ = _extract_state(load_case_pack(case_path))
        candidates = list(state.candidates)
        inpatient_no = package.inpatient_no
        case_no = package.case_no
        guardrail = _caliber_guardrail(package)
        trace_document = _build_trace_document(package, state, guardrail)

    if audit_path is not None:
        audit_rows = audit_rows_from_csv(audit_path)

    if not inpatient_no:
        print(
            "导出缺住院号：没有住院号就没有幂等键，产物事后对不上是哪一单",
            file=sys.stderr,
        )
        return 2

    artifacts = export_bundle(
        candidates=candidates,
        trace_document=trace_document,
        out_dir=out_dir,
        inpatient_no=inpatient_no,
        case_no=case_no,
        submit_version=submit_version,
        audit_rows=audit_rows,
    )

    print(f"住院号：{inpatient_no}　病案号：{case_no or '（未取到）'}　提交版本 v{submit_version}")
    print(f"病案首页填报表：{artifacts.xlsx_path}（{artifacts.field_count} 栏）")
    print(f"逐字段审计行：{artifacts.audit_path}（{artifacts.audit_rows} 行）")
    print(f"取材轨迹：{artifacts.trace_path}")
    if artifacts.confirmed:
        print("审计行来源：人工确认台账（带确认人与确认时间）")
    else:
        print("审计行来源：候选态（尚未经人工确认，确认人与确认时间留空）")
    return 0


def run_submit(
    *,
    case_path: Optional[Path],
    out_dir: Path,
    operator: str = "",
    source: str = SOURCE_FILE,
    inpatient_no: str = "",
    adopt: Sequence[str] = (),
    rewrite: Sequence[str] = (),
    blank: Sequence[str] = (),
    submit_version: int = 1,
) -> int:
    """端到端跑一单：病历包 → 候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出。

    确认动作来自命令行（``--adopt`` / ``--rewrite`` / ``--blank``）—— **每一条
    都对应编码员在窗口里点的那一下**。运维通道不替人确认：没给的栏位就是没确认，
    链路会拒发（退出码 8），而不是替人拍板。

    出站对接面是院内病案平台接口，凭据从环境变量读（``CF_MPI_BASE_URL`` /
    ``CF_MPI_TOKEN`` / ``CF_MPI_APP_KEY``）。

    退出码：0 = 提交成功（accepted）；3 = 取材未收敛；4 = 提交过程出错；
    7 = 守门硬违规（提交前被拦下，**未出站**）；8 = 尚有未确认字段（未提交）；
    9 = 平台拒收；10 = 平台状态未知（pending_ack，可同键重投）。
    """
    instructions: list[ConfirmationInstruction] = []
    for raw in adopt:
        instructions.append(parse_instruction(raw, "adopt"))
    for raw in rewrite:
        instructions.append(parse_instruction(raw, "rewrite"))
    for raw in blank:
        instructions.append(parse_instruction(raw, "blank_with_reason"))

    result = run_submit_flow(
        case_path=case_path,
        out_dir=out_dir,
        operator=operator,
        source=source,
        inpatient_no=inpatient_no,
        instructions=instructions,
        submit_version=submit_version,
    )

    print(
        f"住院号：{result.inpatient_no}　病案号：{result.case_no or '（未取到）'}"
        f"　提交版本 v{result.submit_version}"
    )
    print(
        f"取材来源工具：{'、'.join(result.source_tools) or '（无）'}"
        f"　候选 {len(result.candidates)} 条"
    )
    if result.guard_report is not None:
        print(
            f"守门：硬违规 {len(result.guard_report.violations)} 条"
            f"　待确认 {len(result.guard_report.advisories)} 条"
            f"　判不了 {len(result.guard_report.indeterminate)} 条"
        )
        for violation in result.guard_report.violations:
            print(f"  · [{violation.rule_id}] {violation.title}：{violation.message}")
            print(f"    依据：{violation.basis_text()}")
    if result.confirmed_fields:
        print(f"已确认栏位：{'、'.join(result.confirmed_fields)}")
    if result.pending_fields:
        print(f"未确认栏位：{'、'.join(result.pending_fields)}")
    if result.failed_fields:
        print(f"取材失败栏位（不进提交体）：{'、'.join(result.failed_fields)}")

    if result.exit_code == EXIT_OK:
        receipt = result.submit_result
        print(
            f"提交成功：回执号 {receipt.receipt_no if receipt else ''}"
            f"　整单态 {result.order_state}"
        )
        if result.receipt_path is not None:
            print(f"回执：{result.receipt_path}")
    else:
        print(f"未提交：{result.blocked_reason}", file=sys.stderr)
        if result.exit_code == EXIT_GUARD_BLOCKED:
            print("守门硬违规已拦下，本次**未向平台出站**。", file=sys.stderr)
        elif result.exit_code == EXIT_PENDING_FIELDS:
            print("未确认栏位不进提交体，本次**未向平台出站**。", file=sys.stderr)
    if result.artifacts is not None:
        print(f"病案首页填报表：{result.artifacts.xlsx_path}（{result.artifacts.field_count} 栏）")
        print(f"逐字段审计行：{result.artifacts.audit_path}（{result.artifacts.audit_rows} 行）")
        print(f"取材轨迹：{result.artifacts.trace_path}")
    elif result.guard_report_path is not None:
        print(f"守门报告：{result.guard_report_path}")
    return int(result.exit_code)


def run_gold_regression(out_dir: Path) -> int:
    """跑金标准回归：混淆矩阵与三个指标，并判门槛。

    退出码：0 = 三项门槛全达标；6 = 跑通了但未达门槛（不掩盖，误判明细在
    ``reports/gold-matrix.md`` 里逐条列着）。
    """
    report = run_gold_eval(out_dir)
    summary = summarize(report)
    print(render_summary(summary, out_dir))
    return 0 if summary["passed"] else 6


def run_doctor(as_json: bool = False) -> int:
    """环境变量与端点连通性自检。

    **不打印密钥与令牌明文** —— 自检日志经常被贴进工单，贴出去就是泄露。

    退出码：0 = 必填项齐备；5 = 有必填项未配置（照着「缺失项」补即可）。
    """
    report = check_env()
    if as_json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.render())
    return 0 if report.ok else 5


def _guardrail_text(guardrail: dict[str, Any]) -> str:
    """口径核对结论（一行给编码员看）。"""
    state = str(guardrail.get("guardrail_state") or "")
    if state == "conflict":
        conflicts = guardrail.get("conflicts") or []
        first = conflicts[0] if conflicts else {}
        return (
            "冲突 —— 清单口径「"
            f"{first.get('settlement_value', '')}」与首页口径「{first.get('homepage_value', '')}」"
            "两份取值并列，待人工裁定（清单取值不得回填首页）"
        )
    if state == "blocked":
        return "清单取值已拦截（不得回填首页），首页侧无口径来源，待人工补齐"
    if state == "consistent":
        return "清单口径与首页口径取值相同（清单取值仍不作首页取值来源）"
    if guardrail.get("analysis_status") == "failed":
        return f"核对失败（{guardrail.get('error_code', '')}）：{guardrail.get('reason', '')}"
    return "本包不含医保结算清单来源，无口径混用风险"


def _consistency_text(state: str) -> str:
    """跨来源一致性结论（一行给编码员看）。"""
    if state == "consistent":
        return "一致（多处来源取值相同）"
    if state == "single_source":
        return "单源（只有一处来源有值，无旁证）"
    if state == "conflict":
        return "冲突（两份取值并列，待人工裁定）"
    return "无可比对来源"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="frontpage-fill", description="病案首页智能填报 · 运维通道")
    sub = parser.add_subparsers(dest="command", required=True)

    extract = sub.add_parser("extract", help="跑一份住院病历包，产出带出处的首页候选值")
    extract.add_argument("--case", required=True, help="病历包目录")
    extract.add_argument("--out", default="out/", help="产物目录（默认 out/）")

    run_cmd = sub.add_parser(
        "run",
        help="运维跑单：取材 + 守门 + 三态统计，产出候选 CSV、守门报告与轨迹",
    )
    run_cmd.add_argument(
        "--source",
        choices=list(SOURCES),
        default=SOURCE_FILE,
        help=(
            "入站形态：file=文件投递（默认）、his=HIS 只读视图、report=LIS/PACS 报告接口"
        ),
    )
    run_cmd.add_argument("--case", default="", help="病历包目录（--source file 时必填）")
    run_cmd.add_argument(
        "--inpatient-no",
        default="",
        help="住院号（--source his / report 时必填）",
    )
    run_cmd.add_argument("--out", default="out/", help="产物目录（默认 out/）")
    run_cmd.add_argument("--operator", default="", help="操作人姓名（记进守门报告）")

    replay_cmd = sub.add_parser(
        "replay",
        help="从轨迹 JSON 重建字段候选与出处，输出可读复盘文本",
    )
    replay_cmd.add_argument("--trace", required=True, help="轨迹 JSON 路径（取材轨迹或可审计轨迹批次）")
    replay_cmd.add_argument("--out", default="out/", help="产物目录（默认 out/）")

    export_cmd = sub.add_parser(
        "export",
        help="导出三件套：病案首页填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON",
    )
    export_cmd.add_argument("--trace", default="", help="轨迹 JSON 路径（与 --case 二选一）")
    export_cmd.add_argument("--case", default="", help="病历包目录（与 --trace 二选一）：现跑一份再导")
    export_cmd.add_argument("--audit", default="", help="逐字段审计行 CSV 路径（默认取轨迹同批的审计行）")
    export_cmd.add_argument("--out", default="out/", help="产物目录（默认 out/）")

    submit_cmd = sub.add_parser(
        "submit",
        help="端到端跑一单：候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出",
    )
    submit_cmd.add_argument(
        "--source",
        choices=list(SOURCES),
        default=SOURCE_FILE,
        help="入站形态：file=文件投递（默认）、his=HIS 只读视图、report=LIS/PACS 报告接口",
    )
    submit_cmd.add_argument("--case", default="", help="病历包目录（--source file 时必填）")
    submit_cmd.add_argument(
        "--inpatient-no",
        default="",
        help="住院号（--source his / report 时必填）",
    )
    submit_cmd.add_argument("--out", default="out/", help="产物目录（默认 out/）")
    submit_cmd.add_argument("--operator", default="", help="确认人姓名（记进审计行与回执）")
    submit_cmd.add_argument(
        "--adopt",
        action="append",
        default=[],
        metavar="字段名",
        help="采纳该栏候选值（可重复；每一条都对应窗口里的一次确认）",
    )
    submit_cmd.add_argument(
        "--rewrite",
        action="append",
        default=[],
        metavar="字段名=新值",
        help="改写该栏取值（可重复）",
    )
    submit_cmd.add_argument(
        "--blank",
        action="append",
        default=[],
        metavar="字段名=原因",
        help="留空并说明（可重复）",
    )
    submit_cmd.add_argument(
        "--submit-version",
        type=int,
        default=1,
        help="提交版本号（幂等键 = 住院号 + 提交版本；默认 1）",
    )

    eval_cmd = sub.add_parser(
        "eval",
        help="跑金标准回归：混淆矩阵与 precision / recall / 拒判率，并判门槛",
    )
    eval_cmd.add_argument("--out", default="reports/", help="报告输出目录（默认 reports/）")

    doctor_cmd = sub.add_parser(
        "doctor",
        help="环境变量与端点连通性自检（凭据位只报有没有配，不报明文）",
    )
    doctor_cmd.add_argument("--json", action="store_true", help="以 JSON 输出（便于脚本消费）")

    primary = sub.add_parser(
        "primary-diagnosis",
        help="跑主要诊断候选判定（模型给候选与理由，产出候选 CSV 与待确认清单）",
    )
    primary.add_argument("--case", required=True, help="病历包目录")
    primary.add_argument("--out", default="out/", help="产物目录（默认 out/）")
    primary.add_argument(
        "--pending",
        default="",
        help="待确认清单路径（默认 <out>/pending-confirmations.json）",
    )

    main_op = sub.add_parser(
        "main-operation",
        help="跑主要手术的选择与排序（第二十二条），产出候选 CSV 与规则判定 JSON",
    )
    main_op.add_argument("--case", required=True, help="病历包目录")
    main_op.add_argument("--out", default="out/", help="产物目录（默认 out/）")

    other_dx = sub.add_parser(
        "other-diagnosis",
        help="跑其他诊断的排序（第十九条：并发症先于合并症），产出排序清单 CSV 与规则判定 JSON",
    )
    other_dx.add_argument("--case", required=True, help="病历包目录")
    other_dx.add_argument("--out", default="out/", help="产物目录（默认 out/）")
    other_dx.add_argument(
        "--hint",
        default="",
        help="编码员指定归类的提示（如「肠梗阻=并发症」）；为空则只按入院病情标志与经验词表归类",
    )

    admission = sub.add_parser(
        "admission-condition",
        help="跑入院病情标志判定（四取值：无 / 有 / 入院前已有 / 非本次入院），"
        "产出逐条诊断候选 CSV 与待确认清单",
    )
    admission.add_argument("--case", required=True, help="病历包目录")
    admission.add_argument("--out", default="out/", help="产物目录（默认 out/）")
    admission.add_argument(
        "--pending",
        default="",
        help="待确认清单路径（默认 <out>/pending-confirmations.json）",
    )
    admission.add_argument(
        "--hint",
        default="",
        help="编码员给判定口径的提示（如「高血压按入院前已有」）；为空则只看原文叙述",
    )

    degrade = sub.add_parser(
        "degrade",
        help="跑模型相关的两栏取材；模型不可达时只交出原文片段与出处位置（不选值、不填字段、不提交）",
    )
    degrade.add_argument("--case", required=True, help="病历包目录")
    degrade.add_argument("--out", default="out/", help="产物目录（默认 out/）")
    degrade.add_argument(
        "--pending",
        default="",
        help="待确认清单路径（默认 <out>/pending-confirmations.json）",
    )
    degrade.add_argument(
        "--resume",
        action="store_true",
        help="模型恢复后续跑同一单：已解决的栏不再调模型（不重复计费）",
    )

    anchor = sub.add_parser(
        "anchor",
        help="出处回放：字段 → 出处 → 原文句（2 步），并随当前原文校验锚点",
    )
    anchor.add_argument("--case", default="", help="病历包目录（与 --trace 二选一）")
    anchor.add_argument(
        "--trace",
        default="",
        help="取材轨迹 JSON 路径（与 --case 二选一）：直接用已有轨迹回放",
    )
    anchor.add_argument(
        "--field",
        action="append",
        default=[],
        help="要回放的字段名（可重复）；为空则回放全部带锚点的字段",
    )
    anchor.add_argument("--out", default="out/", help="产物目录（默认 out/）")

    args = parser.parse_args(argv)

    try:
        if args.command == "extract":
            return run_extract(Path(args.case), Path(args.out))
        if args.command == "run":
            return run_case(
                Path(args.case) if args.case else None,
                Path(args.out),
                operator=args.operator,
                source=args.source,
                inpatient_no=args.inpatient_no,
            )
        if args.command == "replay":
            return run_replay(Path(args.trace), Path(args.out))
        if args.command == "export":
            return run_export(
                trace_path=Path(args.trace) if args.trace else None,
                case_path=Path(args.case) if args.case else None,
                out_dir=Path(args.out),
                audit_path=Path(args.audit) if args.audit else None,
            )
        if args.command == "eval":
            return run_gold_regression(Path(args.out))
        if args.command == "submit":
            return run_submit(
                case_path=Path(args.case) if args.case else None,
                out_dir=Path(args.out),
                operator=args.operator,
                source=args.source,
                inpatient_no=args.inpatient_no,
                adopt=list(args.adopt or []),
                rewrite=list(args.rewrite or []),
                blank=list(args.blank or []),
                submit_version=int(args.submit_version),
            )
        if args.command == "doctor":
            return run_doctor(bool(args.json))
        if args.command == "primary-diagnosis":
            out_dir = Path(args.out)
            pending_path = Path(args.pending) if args.pending else out_dir / "pending-confirmations.json"
            return run_primary_diagnosis(Path(args.case), out_dir, pending_path)
        if args.command == "main-operation":
            return run_main_operation(Path(args.case), Path(args.out))
        if args.command == "other-diagnosis":
            return run_other_diagnosis(Path(args.case), Path(args.out), args.hint)
        if args.command == "admission-condition":
            out_dir = Path(args.out)
            pending_path = Path(args.pending) if args.pending else out_dir / "pending-confirmations.json"
            return run_admission_condition(Path(args.case), out_dir, pending_path, args.hint)
        if args.command == "degrade":
            out_dir = Path(args.out)
            pending_path = Path(args.pending) if args.pending else out_dir / "pending-confirmations.json"
            return run_degrade(
                Path(args.case),
                out_dir,
                pending_path,
                resume=bool(args.resume),
            )
        if args.command == "anchor":
            if not args.case and not args.trace:
                print("anchor 子命令需要 --case 或 --trace 之一", file=sys.stderr)
                return 2
            return run_anchor(
                Path(args.case) if args.case else None,
                Path(args.trace) if args.trace else None,
                list(args.field or []),
                Path(args.out),
            )
    except ExtractionError as err:
        print(f"提取失败：{err}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
