"""取材工具⑥：主要诊断候选与理由（标「经验推断」+ MDC 影响提示）。

前面五类取材工具解决的是「取到了什么」：查表拿到结构化取值、从文书抽到要素、
查字典拿到编码、护栏挡住口径混用、一致性比对把打架的取值并列。本工具解决的是
另一件事 —— **「这一栏该填哪一条」**。

**为什么主要诊断要单独一个工具**：主要诊断不是「查到就填」的字段。
《住院病案首页数据填写质量规范（暂行）》（国卫办医发〔2016〕24号）第十九条只规范了
其他诊断的填写顺序（并发症先于合并症）、第二十二条只规范了主要手术的选择与排序，
**主要诊断的选取（病情最复杂 / 资源消耗最多）没有同等颗粒度的条文**（见
``spec.md``「判不了的判定」①）。因此本栏的判定只能是「经验推断」：

- 候选一律标 ``basis_kind="经验推断"``，并写清**依据缺在哪一条**；
- 候选进**待确认清单**（``state/pending.py``）落盘，等编码员人工确认；
- **工具不自动选定**：不产出「已选定的主要诊断」，不填字段，不提交。

**为什么候选变更要提示 MDC 归属**：CHS-DRG 分组第一步即「以病案首页主要诊断为依据，
以解剖和生理系统为主要分类特征，参照 ICD-10 分入 26 个 MDC」
（``domain/groupers/CHS-DRG分组逻辑.md`` §1，医保办发〔2019〕36号）。改主要诊断就是
改 MDC 归属，因此模型给出的候选与来源里原样写着的主要诊断不一致时，工具把这条影响
显式摆出来，提醒编码员一并核对 —— 提示只是提示，取值仍由人定。

**为什么高风险字段要置顶**：主要诊断一改，MDC、ADRG、DRG 三层都跟着动，返工代价
最高。因此本栏在界面上单独标记并置顶，但**置顶不等于替人确认**：确认动作仍然只在
编码员点「采纳 / 改写 / 留空并说明」时发生（``confirm.py``）。

**降级（模型不可达）**：模型不可达 / 超时 / 结构化校验失败时，本工具**不选值**，
只把来源里的原文候选片段与出处位置交出去（``raw_excerpts``），并把该栏落成
``failed`` —— 失败是阻塞项，整单因此停在 ``candidates_ready`` 之前，状态不被误推进。
降级时原文片段仍在元数据里可查，不是把一次故障写成「来源中确无」。

**工具契约**：入参 ``PrimaryDiagnosisQuery``（pydantic），出参统一
``(Payload, Metadata)``（``tools/base.py``）；本工具的元数据额外带候选理由、
被拒候选、MDC 影响、待确认清单落盘路径。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from ..errors import ErrorCode, ExtractionError
from ..models import (
    HIGH_RISK_FIELDS,
    RISK_LABEL,
    CasePackage,
    Evidence,
    FieldCandidate,
    FieldStatus,
)
from ..state.pending import PendingItem, PendingList, default_pending_path
from .base import BaseTool, ToolArgs, ToolResult
from .consistency import normalize_claim
from .evidence_anchor import verify_anchor_in_document

# —— 依据 ——

#: 2016 规范（其他诊断排序 / 主要手术选择有明文，主要诊断选取没有）。
SOURCE_SPEC_2016 = "《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号"
#: CHS-DRG 分组逻辑（MDC 以病案首页主要诊断为依据）。
SOURCE_CHS_DRG = "domain/groupers/CHS-DRG分组逻辑.md"
DOC_NUMBER_CHS_DRG = "医保办发〔2019〕36号"

#: 主要诊断这一栏的依据说明：明说**缺哪一条**，不拿别处的条文顶替。
BASIS_PRIMARY_DIAGNOSIS = (
    f"{SOURCE_SPEC_2016} 未对主要诊断的选取给出同等颗粒度条文"
    "（第十九条只规范其他诊断填写顺序「并发症先于合并症」、"
    "第二十二条只规范主要手术的选择与排序），"
    "「病情最复杂 / 资源消耗最多」的选取规则无明文可依 → 本栏判定标「经验推断」，"
    "候选由模型给出、理由与出处逐条留痕，须编码员人工确认"
)

#: MDC 影响提示的依据（分组三步法第一步）。
BASIS_MDC_IMPACT = f"{SOURCE_CHS_DRG} §1（分组三步法），{DOC_NUMBER_CHS_DRG}"

#: MDC 影响提示的正文（候选变更时出现在备注与清单条目里）。
MDC_IMPACT_HINT = (
    "该字段影响 MDC 归属：CHS-DRG 分组第一步即以病案首页主要诊断为依据，"
    "参照 ICD-10 分入 26 个 MDC（依据 "
    f"{SOURCE_CHS_DRG} §1，{DOC_NUMBER_CHS_DRG}）。"
    "改这一栏会改变 MDC 归属，请与 DRG 侧一并核对"
)

#: 依据类型：主要诊断这一栏永远是「经验推断」。
BASIS_KIND_INFERRED = "经验推断"

#: 高风险栏位与标记（真源在 ``models.py``：界面、审计行、清单共用同一处）。
#: 这里再导出一次，是为了让「读这一个文件就能知道高风险口径」的同事少跳一次。

#: 高风险理由（写进候选备注与待确认清单条目）。
HIGH_RISK_REASON = (
    "主要诊断影响 MDC 归属，返工代价最高，界面置顶提示、但不自动确认"
)

#: 目标栏位名。
FIELD_NAME = "主要诊断"


# —— 模型结构化输出 ——


class DiagnosisCandidateModel(BaseModel):
    """模型给出的一条主要诊断候选（结构化输出的一条）。

    字段全部**必填**：结构化输出的 JSON schema 严格模式要求每个属性都在
    ``required`` 里，缺一个就整次调用不合规。模型给不出出处句与字符区间，
    说明它没真读原文 —— 那条候选就不该进候选池。
    """

    model_config = ConfigDict(extra="forbid")

    value: str = Field(description="主要诊断取值（病历原文表述，不加临床限定语）")
    reason: str = Field(description="为什么这一条是主要诊断：依据哪份文书的哪句话、哪条规则")
    source_doc: str = Field(description="出处文书标识（文书文件名或文书类型，如「出院记录.txt」）")
    quote: str = Field(description="出处原文句（逐字摘自原文，不得改写）")
    line_no: int = Field(description="出处句所在行号（从 1 起）")
    char_start: int = Field(description="出处句在文书正文中的起始字符位（从 0 起）")
    char_end: int = Field(description="出处句在文书正文中的结束字符位（不含）")
    confidence: float = Field(description="置信（0~1）")


class PrimaryDiagnosisReply(BaseModel):
    """模型的结构化回包。"""

    model_config = ConfigDict(extra="forbid")

    candidates: list[DiagnosisCandidateModel] = Field(
        description="主要诊断候选（按可能性排序，最多 max_candidates 条；不得给出「已选定」标记）"
    )
    note: str = Field(description="给编码员的一句话说明（为什么这么排、可选）")


class PrimaryDiagnosisQuery(ToolArgs):
    """入参契约。"""

    max_candidates: int = Field(
        default=3,
        ge=1,
        le=5,
        description="最多给几条候选（默认 3 条；候选多了编码员反而挑不动）",
    )
    hint: str = Field(
        default="",
        description="编码员给的侧重提示（如「病理回报已明确恶性」）；为空则只看来源",
    )


# —— 来源片段 ——


@dataclass(frozen=True)
class SourceExcerpt:
    """一段可引用的来源原文 + 它的锚点。

    锚点与 ``models.Evidence`` 同一套口径：文书给字符区间，结构化表给单元格内区间。
    """

    index: int
    value: str
    source_class: str
    source_name: str
    doc_type: str
    doc_id: str
    line_no: int
    char_start: int
    char_end: int
    quote: str
    slot: str = "primary"

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "value": self.value,
            "source_class": self.source_class,
            "source_name": self.source_name,
            "doc_type": self.doc_type,
            "doc_id": self.doc_id,
            "line_no": self.line_no,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "quote": self.quote,
            "slot": self.slot,
        }

    def to_prompt_line(self) -> str:
        """给模型看的一行（带编号，便于模型回引）。"""
        return (
            f"[E{self.index}] {self.source_class}·{self.source_name}"
            f"（{self.doc_type} 第 {self.line_no} 行 字符 {self.char_start}-{self.char_end}）"
            f"「{self.quote}」"
        )


# —— MDC 影响 ——


def mdc_impact(previous_value: Optional[str], current_value: Optional[str]) -> dict[str, Any]:
    """比对主要诊断取值是否发生变化，给出 MDC 影响提示。

    比对的是**临床结论**，不是字符串：结构化来源写「急性化脓性阑尾炎（穿孔性）（K35.9）」，
    文书写「急性化脓性阑尾炎（穿孔性）」，两者是同一条结论（编码归「诊断代码」栏），
    因此比对前统一归一（``consistency.normalize_claim``：只剥编码形态的尾部括注，
    临床限定语如「（穿孔性）」保留）。

    ``previous_value`` 为空表示**首次取值**（此前没有可比对的取值），此时不算变更，
    但仍把依据摆出来，供界面随时引用。
    """
    previous = (previous_value or "").strip()
    current = (current_value or "").strip()
    changed = (
        bool(previous)
        and bool(current)
        and normalize_claim(previous) != normalize_claim(current)
    )
    return {
        "changed": changed,
        "previous": previous,
        "current": current,
        "hint": MDC_IMPACT_HINT if changed else "",
        "basis": BASIS_MDC_IMPACT,
    }


def mark_high_risk(candidates: list[FieldCandidate]) -> list[str]:
    """给高风险栏位的候选打上风险标记（返回值与标记后的候选）。

    标记只是提示：候选的取值、出处、置信一律不动，确认权仍在人手里。
    """
    marked: list[str] = []
    for candidate in candidates:
        if candidate.field_name not in HIGH_RISK_FIELDS:
            continue
        if RISK_LABEL in candidate.note:
            marked.append(candidate.field_name)
            continue
        note = f"【{RISK_LABEL}】{HIGH_RISK_REASON}"
        candidate.note = f"{candidate.note}；{note}" if candidate.note else note
        marked.append(candidate.field_name)
    return marked


# —— 工具 ——


class PrimaryDiagnosisTool(BaseTool):
    """主要诊断候选与理由（模型给候选，人来定）。"""

    name = "primary_diagnosis"
    description = (
        "主要诊断候选与理由：读出院诊断表、出院记录与病理/影像报告，给出主要诊断候选、"
        "各自的理由与出处。本栏选取规则无同等颗粒度明文条文，候选一律标「经验推断」并进"
        "待确认清单，工具不自动选定，须编码员人工确认。"
    )
    args_schema = PrimaryDiagnosisQuery

    def __init__(
        self,
        gateway: Any = None,
        pending: Optional[PendingList] = None,
    ) -> None:
        #: 模型网关（``gateway/model_gateway.py`` 的 ``ModelGateway``）。
        #: 允许注入替身；不注入时按环境变量自建（缺配置即降级，不静默）。
        self.gateway = gateway
        #: 待确认清单（``state/pending.py``）；不注入时按环境变量默认路径读写。
        self.pending = pending

    # —— 主流程 ——

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        query = PrimaryDiagnosisQuery.model_validate(
            args.model_dump() if isinstance(args, BaseModel) else args
        )
        excerpts = collect_source_excerpts(case)
        if not excerpts:
            return ToolResult.absent(
                reason="本包里没有可用于判定主要诊断的来源（出院诊断表 / 出院记录 / 病理影像报告）",
                field_name=FIELD_NAME,
                raw_excerpts=[],
            )

        gateway = self._resolve_gateway()
        if gateway is None:
            # 配置缺失：降级，字段落 failed（阻塞），不选值。
            return ToolResult.failed(
                error_code=ErrorCode.MODEL_CONFIG_INVALID.value,
                reason=(
                    "模型网关未配置，无法给出主要诊断候选与理由；"
                    "只保留来源原文片段与出处位置，待人工判断（不选值、不填字段）"
                ),
                field_name=FIELD_NAME,
                degraded=True,
                raw_excerpts=[item.to_dict() for item in excerpts],
            )

        try:
            reply = gateway.complete(
                build_messages(excerpts, query),
                response_schema=PrimaryDiagnosisReply,
            )
        except ExtractionError as err:
            return ToolResult.failed(
                error_code=err.code.value,
                reason=(
                    f"[{err.code.value}] {err.message}；"
                    "只保留来源原文片段与出处位置，待人工判断（不选值、不填字段）"
                ),
                field_name=FIELD_NAME,
                degraded=True,
                raw_excerpts=[item.to_dict() for item in excerpts],
            )

        return self._build_result(reply, excerpts, query, case)

    # —— 结果装配 ——

    def _build_result(
        self,
        reply: Any,
        excerpts: list[SourceExcerpt],
        query: PrimaryDiagnosisQuery,
        case: CasePackage,
    ) -> ToolResult:
        """把模型回包装配成候选 + 待确认清单条目。"""
        data = getattr(reply, "data", None) or {}
        raw_candidates = data.get("candidates") or []
        payload: list[FieldCandidate] = []
        rejected: list[dict[str, Any]] = []
        entries: list[PendingItem] = []

        baseline = _baseline_value(excerpts)
        previous = self._previous_value()
        top_value = ""

        for raw in list(raw_candidates)[: query.max_candidates]:
            item = _as_candidate_model(raw)
            if item is None:
                rejected.append({"value": str(raw), "reason": "候选结构不合规（缺字段或类型不对）"})
                continue
            value = item.value.strip()
            reason = item.reason.strip()
            if not value:
                rejected.append({"value": "", "reason": "候选没有取值"})
                continue
            if not reason:
                rejected.append({"value": value, "reason": "候选没有理由（无理由的候选不进候选池）"})
                continue

            evidence, refusal = resolve_evidence(item, case)
            if evidence is None:
                rejected.append({"value": value, "reason": refusal})
                continue

            impact = mdc_impact(previous or baseline, value)
            note_parts = [f"理由：{reason}"]
            note_parts.append(f"依据类型：{BASIS_KIND_INFERRED}（无同等颗粒度明文条文，须人工确认）")
            if impact["changed"]:
                note_parts.append(impact["hint"])
            payload.append(
                FieldCandidate(
                    field_name=FIELD_NAME,
                    value=value,
                    status=FieldStatus.FILLED,
                    evidence=evidence,
                    basis=BASIS_PRIMARY_DIAGNOSIS,
                    basis_kind=BASIS_KIND_INFERRED,
                    confidence=max(0.0, min(1.0, float(item.confidence))),
                    source_tool=self.name,
                    note="；".join(note_parts),
                )
            )
            entries.append(
                PendingItem(
                    field_name=FIELD_NAME,
                    value=value,
                    reason=reason,
                    basis=BASIS_PRIMARY_DIAGNOSIS,
                    basis_kind=BASIS_KIND_INFERRED,
                    source_doc=evidence.doc_type,
                    source_locator=evidence.locator(),
                    quote=evidence.quote,
                    confidence=max(0.0, min(1.0, float(item.confidence))),
                    risk=RISK_LABEL,
                    mdc_impact=impact["hint"],
                )
            )
            if not top_value:
                top_value = value

        if not payload:
            # 模型给不出可回放出处锚点的候选：这一栏判不了（不是「来源中确无」）。
            return ToolResult.failed(
                error_code=ErrorCode.PRIMARY_DIAGNOSIS_NO_CANDIDATE.value,
                reason=(
                    "模型未给出可回放出处锚点的主要诊断候选（"
                    + ("；".join(str(item.get("reason")) for item in rejected) or "无候选")
                    + "）；只保留来源原文片段与出处位置，待人工判断（不选值、不填字段）"
                ),
                field_name=FIELD_NAME,
                degraded=True,
                rejected_candidates=rejected,
                raw_excerpts=[item.to_dict() for item in excerpts],
            )

        high_risk = mark_high_risk(payload)
        impact = mdc_impact(previous or baseline, top_value)
        pending = self._write_pending(entries)

        return ToolResult.filled(
            payload,
            field_name=FIELD_NAME,
            basis=BASIS_PRIMARY_DIAGNOSIS,
            basis_kind=BASIS_KIND_INFERRED,
            candidates=[
                {
                    "value": candidate.value,
                    "reason": _reason_of(candidate),
                    "confidence": candidate.confidence,
                    "locator": candidate.evidence.locator() if candidate.evidence else "",
                    "quote": candidate.evidence.quote if candidate.evidence else "",
                }
                for candidate in payload
            ],
            rejected_candidates=rejected,
            mdc_impact=impact,
            high_risk_fields=high_risk,
            pending_path=str(pending),
            pending_items=[item.to_dict() for item in entries],
            auto_selected=False,
            degraded=False,
            raw_excerpts=[item.to_dict() for item in excerpts],
            note=str(data.get("note") or ""),
        )

    # —— 辅助 ——

    def _resolve_gateway(self) -> Any:
        """拿模型网关：注入的优先，否则按环境变量自建（配置缺失返回 ``None``）。"""
        if self.gateway is not None:
            return self.gateway
        try:
            from ..gateway.model_gateway import ModelGateway

            return ModelGateway()
        except ExtractionError:
            return None

    def _pending_list(self) -> PendingList:
        """待确认清单：注入的优先，否则读默认路径（读不动时显式报错）。"""
        if self.pending is not None:
            return self.pending
        return PendingList.read(default_pending_path())

    def _previous_value(self) -> str:
        """上一轮登记过的主要诊断取值（用于比对是否变更）。"""
        try:
            latest = self._pending_list().latest(FIELD_NAME)
        except ExtractionError:
            return ""
        return latest.value if latest is not None else ""

    def _write_pending(self, entries: list[PendingItem]) -> Any:
        """把候选登记进待确认清单并落盘。

        落盘失败**不静默**：清单是这一栏唯一的待办记录，写不进去就要让上层知道。
        """
        pending = self._pending_list()
        pending.extend(entries)
        return pending.write()


# —— 来源片段采集 ——


def collect_source_excerpts(case: CasePackage) -> list[SourceExcerpt]:
    """采集可引用的来源片段（结构化来源 / 文书 / 报告接口）。

    复用 ``tools/consistency.py`` 的跨来源采集口径：同一套工具、同一套锚点，
    不另起一条取材路径 —— 否则两处对「主要诊断在哪儿」的理解迟早分叉。
    """
    from .consistency import ConsistencyTool

    try:
        findings = ConsistencyTool().findings(case, FIELD_NAME)
    except ExtractionError:
        return []

    excerpts: list[SourceExcerpt] = []
    index = 0
    for claim in findings.claims + findings.sibling_claims:
        evidence = claim.evidence
        index += 1
        excerpts.append(
            SourceExcerpt(
                index=index,
                value=claim.value,
                source_class=claim.source_class,
                source_name=claim.source_name,
                doc_type=evidence.doc_type if evidence else "",
                doc_id=evidence.doc_id if evidence else "",
                line_no=evidence.line_no if evidence else 0,
                char_start=evidence.char_start if evidence else 0,
                char_end=evidence.char_end if evidence else 0,
                quote=evidence.quote if evidence else "",
                slot=claim.slot,
            )
        )
    return excerpts


def build_messages(excerpts: list[SourceExcerpt], query: PrimaryDiagnosisQuery) -> list[dict[str, str]]:
    """构造给模型的对话消息。

    提示词只做两件事：把原文摆给模型、把「不许改写原文、不许给诊断建议、
    没有明文依据所以要给出理由」的约束讲清楚。不在提示词里暗示哪个是正确答案 ——
    提示词一暗示，模型给的「理由」就成了替提示词背书，不是它自己读原文的结论。
    """
    system = (
        "你是病案编码员的助手，负责从住院病历原文里挑出主要诊断的候选。"
        "规则："
        "① 只做原文搬运与候选排序，不给诊断建议、不给治疗建议；"
        "② 每条候选必须给出原文句与它在原文中的行号、字符区间，字符区间必须与原文句逐字对应；"
        "③ 每条候选必须给出理由（依据哪份文书的哪句话）；"
        "④ 主要诊断的选取规则没有明文条文，你给的是候选不是结论，最终由编码员确认；"
        "⑤ 不要输出「已选定」之类的话。"
    )
    lines = [item.to_prompt_line() for item in excerpts]
    body = "来源片段：\n" + "\n".join(lines)
    if query.hint.strip():
        body += f"\n\n编码员提示：{query.hint.strip()}"
    body += (
        f"\n\n请给出不超过 {query.max_candidates} 条主要诊断候选，"
        "source_doc 填来源片段里标明的文书标识或文书类型，"
        "quote 逐字照抄原文句，line_no / char_start / char_end 与来源片段保持一致。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": body},
    ]


# —— 出处锚点核验 ——


def resolve_evidence(
    item: DiagnosisCandidateModel,
    case: CasePackage,
) -> tuple[Optional[Evidence], str]:
    """核验模型给的出处锚点，返回 ``(锚点, 拒收理由)``。

    核验口径与 ``tools/doc_extract.py`` 一致：**锚点漂移显式失败**，不静默把
    字符区间挪到别处。挪了之后切片仍然自洽，但它指向的是另一句话 —— 编码员
    回跳过去看到的是一句不相干的话，比没有出处更糟。

    区间与原文句是否对得上，走**统一入口** ``tools/evidence_anchor`` 的
    ``verify_anchor_in_document`` —— 与取材工具、界面「回跳原文」、CLI 回放
    共用同一处判定，锚点口径只有一处（任务 29 → 30 交接项）。

    拒收情形：

    - 出处不在本包来源内（文书 / 结构化表都找不到）；
    - 给了字符区间但区间切出来的文字与原文句不一致（锚点漂移）。
    """
    quote = item.quote.strip()
    if not quote:
        return None, "候选没有原文句（出处不可回放）"

    document = _find_document(item.source_doc.strip(), quote, case)
    if document is not None:
        offset = document.text.find(quote)
        if offset < 0:
            return None, "候选原文句在本包文书中定位不到"
        if item.char_start or item.char_end:
            check = verify_anchor_in_document(
                Evidence(
                    doc_type=document.doc_type,
                    doc_id=document.doc_id,
                    line_no=item.line_no or 0,
                    char_start=item.char_start,
                    char_end=item.char_end,
                    quote=quote,
                ),
                document,
            )
            if not check.ok:
                return None, (
                    "锚点漂移：模型给的字符区间切出来与原文句不一致，"
                    "不静默改写区间（原文句实际位于 "
                    f"{offset}-{offset + len(quote)}）"
                )
            char_start, char_end = item.char_start, item.char_end
        else:
            char_start, char_end = offset, offset + len(quote)
        return (
            Evidence(
                doc_type=document.doc_type,
                doc_id=document.doc_id,
                line_no=item.line_no or _line_of(document.text, char_start),
                char_start=char_start,
                char_end=char_end,
                quote=quote,
            ),
            "",
        )

    table_hit = _find_table(item.source_doc.strip(), quote, case)
    if table_hit is not None:
        table, row_no = table_hit
        return (
            Evidence(
                doc_type=table.name,
                doc_id=table.doc_id,
                line_no=row_no,
                char_start=0,
                char_end=len(quote),
                quote=quote,
            ),
            "",
        )
    return None, "出处不在本包来源内（文书与结构化表都找不到该句）"


def _find_document(
    source_doc: str,
    quote: str,
    case: CasePackage,
) -> Optional[Any]:
    """按标识找文书；标识对不上时按「原文句唯一出现」兜底。"""
    if source_doc:
        for document in case.documents:
            if document.doc_id == source_doc or document.doc_type == source_doc:
                return document
    hits = [document for document in case.documents if quote in document.text]
    if len(hits) == 1:
        return hits[0]
    return None


def _find_table(source_doc: str, quote: str, case: CasePackage) -> Optional[tuple[Any, int]]:
    """按标识找结构化表里的这一格（返回表与行号）。"""
    tables = [table for table in case.tables if not source_doc or table.doc_id == source_doc or table.name == source_doc]
    if not tables:
        tables = list(case.tables)
    for table in tables:
        for index, row in enumerate(table.rows):
            for cell in row.values():
                if str(cell or "").strip() == quote:
                    meta = row.get("__meta__") or {}
                    return table, int(meta.get("row_no") or (index + 1))
    return None


def _line_of(text: str, offset: int) -> int:
    """字符位所在行号（从 1 起）。"""
    return text.count("\n", 0, offset) + 1


def _baseline_value(excerpts: list[SourceExcerpt]) -> str:
    """来源里写着的主要诊断原样取值（作为比对基线）。"""
    for item in excerpts:
        if item.slot == "primary" and item.value:
            return item.value
    return excerpts[0].value if excerpts else ""


def _as_candidate_model(raw: Any) -> Optional[DiagnosisCandidateModel]:
    """把回包里的原始条目转成结构化模型（不合规返回 ``None``）。"""
    if isinstance(raw, DiagnosisCandidateModel):
        return raw
    if not isinstance(raw, dict):
        return None
    try:
        return DiagnosisCandidateModel.model_validate(raw)
    except Exception:  # noqa: BLE001 - 结构不合规一律拒收，不猜
        return None


def _reason_of(candidate: FieldCandidate) -> str:
    """从候选备注里取回理由（清单与元数据共用）。"""
    note = candidate.note or ""
    prefix = "理由："
    if note.startswith(prefix):
        rest = note[len(prefix) :]
        for separator in ("；依据类型：", "；该字段影响 MDC 归属"):
            if separator in rest:
                return rest.split(separator)[0]
        return rest
    return ""


__all__ = [
    "BASIS_KIND_INFERRED",
    "BASIS_MDC_IMPACT",
    "BASIS_PRIMARY_DIAGNOSIS",
    "DOC_NUMBER_CHS_DRG",
    "DiagnosisCandidateModel",
    "FIELD_NAME",
    "HIGH_RISK_FIELDS",
    "HIGH_RISK_REASON",
    "MDC_IMPACT_HINT",
    "PrimaryDiagnosisQuery",
    "PrimaryDiagnosisReply",
    "PrimaryDiagnosisTool",
    "RISK_LABEL",
    "SOURCE_CHS_DRG",
    "SOURCE_SPEC_2016",
    "SourceExcerpt",
    "build_messages",
    "collect_source_excerpts",
    "mark_high_risk",
    "mdc_impact",
    "resolve_evidence",
]
