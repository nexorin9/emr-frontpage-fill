"""取材工具⑨：入院病情标志（四取值 + 「经验推断」）。

**这一栏难在哪**：入院病情标志是首页「出院诊断」每一行后面的一个取值格，
取值域固定四档 —— **无 / 有 / 入院前已有 / 非本次入院**。

取值域是**确定的**（这一栏只有这四个选项），但**判定是不确定的**：
「什么情形算哪一档」要看病程叙述里的时间关系 ——

- 本次入院的病（急性化脓性阑尾炎是这次的主诉）→ **有**；
- 入院前就有的基础病（既往高血压病史 3 年）→ **入院前已有**；
- 住院期间新出现、且不是本次入院原因的病（术后并发症）→ **非本次入院**。

规范给了取值域，**没给判定算子**（见 ``spec.md``「判不了的判定」③）。
所以本工具的规矩是：

1. **取值域受约束**：模型给出的取值必须落进四取值域；域外取值一律拒收、
   逐条留痕（``rejected_candidates``），不静默塞进候选池，也不做模糊匹配去猜；
2. **判定标「经验推断」**：每条候选写明「规范缺哪一条」，进待确认清单等人确认；
3. **不自动置值**：工具不填字段、不提交 —— 未确认就不进提交体。

**为什么逐条诊断判**：首页的入院病情标志挂在**每个出院诊断条目**上，同一次住院
里不同诊断取值不同 —— 「急性化脓性阑尾炎（穿孔性）」是「有」，
「高血压 3 级（极高危）」是「入院前已有」。一个全局取值填不回首页。
因此本工具**按诊断条目逐条**给候选，字段名带上诊断名
（``入院病情标志·<诊断名>``），待确认清单条目因此互不覆盖
（清单条目标识按「字段名|取值」算，同名会互相顶掉）。

**来源里已填的取值怎么用**：结构化来源可能已经填了入院病情（有的行填了、
有的行空着）。本工具把它当**基线**比对：一致就提示一致；不一致就标
``needs_adjudication`` 并把两个取值并列 —— 工具不替人裁定。基线取值本身落在
四取值域外时（有的医院写「是」「否」或 1/2），显式记为取值域违规，
不当成合法取值往下传。

**降级（模型不可达）**：模型不可达 / 超时 / 结构化校验失败时，本工具不选值，
只把入院情况叙述的原文片段与出处位置交出去（``raw_excerpts``），该栏落
``failed`` —— 失败是阻塞项，整单停在 ``candidates_ready`` 之前，状态不被误推进。
降级时原文片段仍在元数据里可查，不是把一次故障写成「来源中确无」。

**工具契约**：入参 ``AdmissionConditionQuery``（pydantic），出参统一
``(Payload, Metadata)``（``tools/base.py``）；本工具的元数据额外带取值域、
逐条诊断的判定明细、被拒候选、取值域违规的来源基线与待确认清单落盘路径。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Evidence, FieldCandidate, FieldStatus, cell_text
from ..state.pending import PendingItem, PendingList, default_pending_path
from .base import BaseTool, ToolArgs, ToolResult
from .consistency import normalize_claim
from .primary_diagnosis import resolve_evidence

# —— 依据（文件 + 文号 + 条款）——

#: 2016 规范（入院病情标志的取值域在这一栏的填写要求里）。
SOURCE_SPEC_2016 = "《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号"
#: 结算清单字段规范（出院诊断各带入院病情标志）。
SOURCE_SETTLEMENT = "domain/dictionaries/医保结算清单字段规范.md"

#: 取值域的依据 —— **明文**：这一栏只有四个合法取值。
BASIS_VALUE_DOMAIN = (
    f"{SOURCE_SPEC_2016}（入院病情标志为四取值栏位：无 / 有 / 入院前已有 / 非本次入院）"
    f" + {SOURCE_SETTLEMENT} §2（出院诊断：主要诊断（唯一）+ 其他诊断，"
    "各带入院病情标志与诊断代码）"
)

#: 判定算子缺失的依据 —— **经验推断**：规范只给取值域，没给「何者取何值」。
BASIS_INFERRED = (
    f"{SOURCE_SPEC_2016} 只给出入院病情标志的取值域，未给出「何种情形取何值」的判定算子"
    "（该栏语义取决于病程叙述里的时间关系：本次入院的病 / 入院前已有的基础病 / "
    "住院期间新出现且非本次入院原因的病）→ 本栏判定标「经验推断」，"
    "候选由模型给出、理由与出处逐条留痕，须编码员人工确认"
)

#: 依据类型：这一栏的**判定**永远是「经验推断」。
BASIS_KIND_INFERRED = "经验推断"

# —— 取值域 ——

#: 无。
ADMISSION_NONE = "无"
#: 有（本次入院的病）。
ADMISSION_PRESENT = "有"
#: 入院前已有（入院前就有的基础疾病）。
ADMISSION_PRE_EXISTING = "入院前已有"
#: 非本次入院（住院期间新出现、且不是本次入院原因的病）。
ADMISSION_NOT_CAUSE = "非本次入院"

#: 入院病情标志的**取值域**（有序，写进工具描述与模型提示词）。
ADMISSION_CONDITION_VALUES: tuple[str, ...] = (
    ADMISSION_NONE,
    ADMISSION_PRESENT,
    ADMISSION_PRE_EXISTING,
    ADMISSION_NOT_CAUSE,
)

#: 取值归一表：只收**语义完全等价**的写法，不做模糊匹配、不做同义猜测。
#:
#: 归一只解决书写差异（「入院前已存在」vs「入院前已有」），**不解决语义差异** ——
#: 「有（本院）」这种写法不会被猜成「有」，它进不了候选池，由编码员自己判断。
VALUE_ALIASES: dict[str, str] = {
    "入院前已存在": ADMISSION_PRE_EXISTING,
    "入院前即有": ADMISSION_PRE_EXISTING,
    "非本次入院原因": ADMISSION_NOT_CAUSE,
    "本次入院": ADMISSION_PRESENT,
}

#: 取值两端可以剥掉的标点与空白（模型爱在取值后面跟一个句号）。
_TRIM_CHARS = "。．.，,；;、：:　 \t\r\n"

#: 目标栏位名（列名）。
FIELD_NAME = "入院病情标志"


def field_name_for(diagnosis: str) -> str:
    """逐条诊断的字段名：``入院病情标志·<诊断名>``。

    带诊断名是必须的：首页的入院病情标志是**每个出院诊断一行**，
    同名字段会让待确认清单的条目互相顶掉（同栏同值恒等），也会让提交体
    只能留一条 —— 一个全局取值填不回首页。
    """
    return f"{FIELD_NAME}·{diagnosis.strip()}"


def normalize_admission_condition(raw: Any) -> Optional[str]:
    """把一个取值归一到四取值域；域外返回 ``None``（不猜、不硬塞）。

    归一顺序：去两端空白与标点 → 精确命中取值域 → 查等价写法表。
    两步都不中就是域外取值，由调用方拒收并留痕。
    """
    if raw is None:
        return None
    text = str(raw).strip().strip(_TRIM_CHARS).strip()
    if not text:
        return None
    if text in ADMISSION_CONDITION_VALUES:
        return text
    return VALUE_ALIASES.get(text)


# —— 入参契约 ——


class AdmissionConditionQuery(ToolArgs):
    """入参契约。"""

    max_diagnoses: int = Field(
        default=8,
        ge=1,
        le=20,
        description="最多判定几条诊断的入院病情标志（默认 8 条；超出部分不判，留待人工）",
    )
    hint: str = Field(
        default="",
        description="编码员给的判定提示（如「高血压按入院前已有」）；为空则只看原文叙述",
    )


# —— 模型结构化输出 ——


class AdmissionFlagModel(BaseModel):
    """模型给出的一条入院病情标志候选（结构化输出的一条）。

    字段全部**必填**：结构化输出的 JSON schema 严格模式要求每个属性都在
    ``required`` 里，缺一个就整次调用不合规。模型给不出依据句与字符区间，
    说明它没真读原文 —— 那条候选就不该进候选池。
    """

    model_config = ConfigDict(extra="forbid")

    diagnosis: str = Field(description="所判定的出院诊断名称（须与诊断清单里的名称一致）")
    value: str = Field(
        description=(
            "入院病情标志取值，只能是四档之一："
            "无 / 有 / 入院前已有 / 非本次入院（不得给出域外取值）"
        )
    )
    reason: str = Field(description="为什么这一条是这一档：依据哪份文书的哪句话")
    source_doc: str = Field(description="出处文书标识（文书文件名或文书类型，如「出院记录.txt」）")
    quote: str = Field(description="出处原文句（逐字摘自原文，不得改写）")
    line_no: int = Field(description="出处句所在行号（从 1 起）")
    char_start: int = Field(description="出处句在文书正文中的起始字符位（从 0 起）")
    char_end: int = Field(description="出处句在文书正文中的结束字符位（不含）")
    confidence: float = Field(description="置信（0~1）")


class AdmissionConditionReply(BaseModel):
    """模型的结构化回包。"""

    model_config = ConfigDict(extra="forbid")

    flags: list[AdmissionFlagModel] = Field(
        description=(
            "逐条诊断的入院病情标志候选（每条诊断至多一条；"
            "不得给出「已选定」标记；判不出就不给这一条）"
        )
    )
    note: str = Field(description="给编码员的一句话说明（为什么这么判、可选）")


# —— 诊断条目 ——


@dataclass
class DiagnosisRow:
    """一条出院诊断：名称 + 代码 + 主要/其他 + 来源已填的入院病情 + 出处。"""

    name: str
    code: str = ""
    kind: str = "other"  # primary | other
    baseline_flag: str = ""  # 来源里已填的入院病情（原样，不归一）
    source_name: str = ""
    evidence: Optional[Evidence] = None
    source_order: int = 0
    corroborating: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """归一后的名称（合并结构化来源与文书里的同一条诊断）。"""
        return normalize_claim(self.name)

    @property
    def field_name(self) -> str:
        return field_name_for(self.name)

    @property
    def baseline_in_domain(self) -> Optional[bool]:
        """来源已填的取值是否落在四取值域内。

        ``None`` 表示来源没填这一格（空着不等于填错）。
        """
        if not self.baseline_flag.strip():
            return None
        return normalize_admission_condition(self.baseline_flag) is not None

    @property
    def baseline_normalized(self) -> str:
        """来源已填取值的归一结果（域外返回空串）。"""
        return normalize_admission_condition(self.baseline_flag) or ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "code": self.code,
            "kind": self.kind,
            "field_name": self.field_name,
            "baseline_flag": self.baseline_flag,
            "baseline_normalized": self.baseline_normalized,
            "baseline_in_domain": self.baseline_in_domain,
            "source_name": self.source_name,
            "locator": self.evidence.locator() if self.evidence else "",
            "quote": self.evidence.quote if self.evidence else "",
            "corroborating": list(self.corroborating),
        }


# —— 叙述片段 ——


@dataclass(frozen=True)
class NarrativeExcerpt:
    """一段可引用的入院情况叙述 + 它的锚点。

    锚点与 ``models.Evidence`` 同一套口径：文书给字符区间。
    """

    index: int
    text: str
    doc_type: str
    doc_id: str
    line_no: int
    char_start: int
    char_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "text": self.text,
            "doc_type": self.doc_type,
            "doc_id": self.doc_id,
            "line_no": self.line_no,
            "char_start": self.char_start,
            "char_end": self.char_end,
        }

    def to_prompt_line(self) -> str:
        """给模型看的一行（带编号，便于模型回引）。"""
        return (
            f"[E{self.index}] {self.doc_id}（{self.doc_type} 第 {self.line_no} 行 "
            f"字符 {self.char_start}-{self.char_end}）{self.text}"
        )


# —— 采集 ——

#: 出院诊断的「诊断类型」取值。
DIAGNOSIS_KIND_PRIMARY = "主要诊断"
DIAGNOSIS_KIND_OTHER = "其他诊断"

#: 来源里的占位垃圾值（编码列或入院病情列为空时常见）。
GARBAGE_VALUES = {"", "NULL", "null", "None", "NONE", "-", "—", "N/A", "NA", "#N/A", "#REF!"}

#: 值得读「入院情况」的文书类型。
NARRATIVE_DOC_TYPES: tuple[str, ...] = ("出院记录", "入院记录", "首次病程记录")

#: 小节标题（中文序号 + 顿号）。
_HEADING_RE = re.compile(r"^\s*[一二三四五六七八九十]+\s*[、.．]\s*")

#: 「入院情况」小节名（小节标题里可能带编号，也可能是光杆标题）。
_ADMISSION_SECTION = "入院情况"

#: 叙述句子的最小长度（短于此的碎片不进模型上下文）。
_MIN_SENTENCE_CHARS = 6


def collect_diagnoses(case: CasePackage) -> tuple[list[DiagnosisRow], list[dict[str, Any]]]:
    """采集本次住院的全部出院诊断条目（主要诊断 + 其他诊断）。

    返回 ``(条目, 来源失败清单)``。来源失败清单非空而一条都没取到时，那一栏要落
    ``failed`` —— **读不动的来源不是「没有出院诊断」**。
    """
    from .doc_extract import DocExtractTool
    from .structured_source import StructuredSourceTool, row_evidence

    rows: list[DiagnosisRow] = []
    failures: list[dict[str, Any]] = []
    by_key: dict[str, DiagnosisRow] = {}

    # ① 结构化来源：出院诊断表（有「诊断类型」列，可分主要/其他，还带已填的入院病情）。
    try:
        table = StructuredSourceTool().select_table(case, "diagnosis")
    except ExtractionError as err:
        failures.append(
            {
                "source_class": "结构化来源",
                "source_name": "出院诊断",
                "error_code": err.code.value,
                "reason": err.message,
            }
        )
        table = None
    if table is not None:
        for index, row in enumerate(table.rows):
            kind = cell_text(row.get("诊断类型"))
            if kind not in (DIAGNOSIS_KIND_PRIMARY, DIAGNOSIS_KIND_OTHER):
                continue
            name = cell_text(row.get("诊断名称"))
            if not name or name in GARBAGE_VALUES:
                continue
            item = DiagnosisRow(
                name=name,
                code=cell_text(row.get("诊断代码")),
                kind="primary" if kind == DIAGNOSIS_KIND_PRIMARY else "other",
                baseline_flag=cell_text(row.get("入院病情")),
                source_name=table.name,
                evidence=row_evidence(table, index, row, "诊断名称"),
                source_order=index + 1,
            )
            existing = by_key.get(item.key)
            if existing is None:
                by_key[item.key] = item
                rows.append(item)
            else:
                existing.code = existing.code or item.code
                existing.baseline_flag = existing.baseline_flag or item.baseline_flag
                if item.source_name not in existing.corroborating:
                    existing.corroborating.append(item.source_name)

    # ② 文书：出院记录「出院诊断」小节（带原文句，回跳原文时能落到那一句）。
    result = DocExtractTool().invoke({"doc_type": "出院记录", "field_name": "出院诊断"}, case)
    if result.analysis_status is FieldStatus.FAILED:
        failures.append(
            {
                "source_class": "文书",
                "source_name": "出院记录",
                "error_code": str(result.metadata.get("error_code") or ""),
                "reason": str(result.metadata.get("reason") or ""),
            }
        )
    elif result.analysis_status is FieldStatus.FILLED:
        for index, candidate in enumerate(result.payload):
            name = (candidate.value or "").strip()
            if not name or name in GARBAGE_VALUES:
                continue
            evidence = candidate.evidence
            existing = by_key.get(normalize_claim(name))
            if existing is None:
                item = DiagnosisRow(
                    name=name,
                    kind="primary" if index == 0 else "other",
                    source_name=evidence.doc_id if evidence else "出院记录",
                    evidence=evidence,
                    source_order=index + 1,
                )
                by_key[item.key] = item
                rows.append(item)
            else:
                # 文书锚点优先：它带原文句与字符区间，回跳原文时能落到那一句。
                if evidence is not None:
                    existing.evidence = evidence
                    existing.source_name = evidence.doc_id
                if existing.source_name not in existing.corroborating:
                    existing.corroborating.append(existing.source_name)

    return rows, failures


def collect_admission_narrative(case: CasePackage) -> list[NarrativeExcerpt]:
    """采集「入院情况」小节的叙述片段（逐句，带字符区间）。

    入院病情标志的判定依据就在这段叙述里 —— 「既往高血压病史 3 年」这一句
    决定了高血压是「入院前已有」，「患者因急性化脓性阑尾炎急腹症入院」这一句
    决定了阑尾炎是「有」。因此片段切到**句**一级，模型才能引到具体那一句，
    编码员回跳时也能落到那一句。

    小节定位：认「一、入院情况」这类带中文序号的标题，也认光杆的「入院情况」；
    小节结束于下一个中文序号标题。找不到小节时返回空列表（由上层判 absent）。
    """
    excerpts: list[NarrativeExcerpt] = []
    index = 0
    for document in case.documents:
        if document.doc_type not in NARRATIVE_DOC_TYPES:
            continue
        for sentence, line_no, start, end in _section_sentences(document.text):
            index += 1
            excerpts.append(
                NarrativeExcerpt(
                    index=index,
                    text=sentence,
                    doc_type=document.doc_type,
                    doc_id=document.doc_id,
                    line_no=line_no,
                    char_start=start,
                    char_end=end,
                )
            )
    return excerpts


def _section_sentences(text: str) -> list[tuple[str, int, int, int]]:
    """切出「入院情况」小节的句子（原文 + 行号 + 起止字符位）。

    返回 ``[(句子, 行号, 起始字符位, 结束字符位)]``。字符位是**原文正文**里的
    绝对位置 —— 出处锚点要在原文上切片校验，位置必须是绝对的。
    """
    lines = text.split("\n")
    # 每行的起始字符位（行首在原文里的偏移）。
    line_offsets: list[int] = []
    offset = 0
    for line in lines:
        line_offsets.append(offset)
        offset += len(line) + 1

    start_line = -1
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if _HEADING_RE.match(line) and _ADMISSION_SECTION in stripped:
            start_line = index
            break
        if stripped == _ADMISSION_SECTION:
            start_line = index
            break
    if start_line < 0:
        return []

    end_line = len(lines)
    for index in range(start_line + 1, len(lines)):
        if _HEADING_RE.match(lines[index]) and lines[index].strip():
            end_line = index
            break

    results: list[tuple[str, int, int, int]] = []
    for index in range(start_line, end_line):
        line = lines[index]
        for sentence, start, end in _split_sentences(line):
            if len(sentence.strip()) < _MIN_SENTENCE_CHARS:
                continue
            results.append((sentence.strip(), index + 1, line_offsets[index] + start, line_offsets[index] + end))
    return results


def _split_sentences(line: str) -> list[tuple[str, int, int]]:
    """把一行切成句子（保留每句在行内的起止位置）。

    断句符：句号、分号、感叹号、问号。断句符留在句尾。
    """
    results: list[tuple[str, int, int]] = []
    start = 0
    for index, char in enumerate(line):
        if char in "。；！？":
            results.append((line[start : index + 1], start, index + 1))
            start = index + 1
    if start < len(line):
        results.append((line[start:], start, len(line)))
    return results


# —— 工具 ——


class AdmissionConditionTool(BaseTool):
    """入院病情标志候选（取值域受约束，判定标「经验推断」，不自动置值）。"""

    name = "admission_condition"
    description = (
        "入院病情标志候选：按出院诊断条目逐条给「无 / 有 / 入院前已有 / 非本次入院」"
        "四取值域内的候选、理由与出处。规范只给取值域未给判定算子，候选一律标"
        "「经验推断」并进待确认清单，工具不自动置值，须编码员人工确认。"
    )
    args_schema = AdmissionConditionQuery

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
        query = AdmissionConditionQuery.model_validate(
            args.model_dump() if isinstance(args, BaseModel) else args
        )
        rows, failures = collect_diagnoses(case)
        if not rows:
            if failures:
                # 来源读不动：不是「没有出院诊断」，是取材失败。
                return ToolResult.failed(
                    error_code=str(failures[0].get("error_code") or ErrorCode.TOOL_FAILED.value),
                    reason=(
                        "出院诊断来源读不动，无法逐条判定入院病情标志："
                        + "；".join(str(item.get("reason")) for item in failures)
                    ),
                    field_name=FIELD_NAME,
                    source_failures=failures,
                )
            return ToolResult.absent(
                reason="本包里没有出院诊断条目，无从逐条判定入院病情标志",
                field_name=FIELD_NAME,
                value_domain=list(ADMISSION_CONDITION_VALUES),
            )

        excerpts = collect_admission_narrative(case)
        baselines = [row for row in rows if row.baseline_flag.strip()]
        if not excerpts and not baselines:
            return ToolResult.absent(
                reason=(
                    "来源里既没有「入院情况」叙述，也没有已填的入院病情标志 —— "
                    "来源中确无从判定该栏的依据"
                ),
                field_name=FIELD_NAME,
                value_domain=list(ADMISSION_CONDITION_VALUES),
                diagnoses=[row.to_dict() for row in rows],
            )

        gateway = self._resolve_gateway()
        if gateway is None:
            return ToolResult.failed(
                error_code=ErrorCode.MODEL_CONFIG_INVALID.value,
                reason=(
                    "模型网关未配置，无法给出入院病情标志候选与理由；"
                    "只保留来源原文片段与出处位置，待人工判断（不选值、不填字段）"
                ),
                field_name=FIELD_NAME,
                degraded=True,
                value_domain=list(ADMISSION_CONDITION_VALUES),
                raw_excerpts=[item.to_dict() for item in excerpts],
            )

        try:
            reply = gateway.complete(
                build_messages(rows, excerpts, query),
                response_schema=AdmissionConditionReply,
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
                value_domain=list(ADMISSION_CONDITION_VALUES),
                raw_excerpts=[item.to_dict() for item in excerpts],
            )

        return self._build_result(reply, rows, excerpts, query, case, failures)

    # —— 结果装配 ——

    def _build_result(
        self,
        reply: Any,
        rows: list[DiagnosisRow],
        excerpts: list[NarrativeExcerpt],
        query: AdmissionConditionQuery,
        case: CasePackage,
        failures: list[dict[str, Any]],
    ) -> ToolResult:
        """把模型回包装配成逐条候选 + 待确认清单条目。"""
        data = getattr(reply, "data", None) or {}
        raw_flags = data.get("flags") or []
        by_key = {row.key: row for row in rows}

        payload: list[FieldCandidate] = []
        rejected: list[dict[str, Any]] = []
        entries: list[PendingItem] = []
        details: list[dict[str, Any]] = []
        judged_keys: set[str] = set()

        for raw in list(raw_flags)[: query.max_diagnoses]:
            item = _as_flag_model(raw)
            if item is None:
                rejected.append({"diagnosis": str(raw), "reason": "候选结构不合规（缺字段或类型不对）"})
                continue

            row = by_key.get(normalize_claim(item.diagnosis))
            if row is None:
                rejected.append(
                    {
                        "diagnosis": item.diagnosis,
                        "value": item.value,
                        "reason": "候选指向的诊断不在本包的出院诊断清单里（不凭空收诊断）",
                    }
                )
                continue

            value = normalize_admission_condition(item.value)
            if value is None:
                rejected.append(
                    {
                        "diagnosis": row.name,
                        "value": item.value,
                        "reason": (
                            f"取值不在四取值域内（只允许 {' / '.join(ADMISSION_CONDITION_VALUES)}）："
                            f"{item.value!r} —— 域外取值不静默通过"
                        ),
                    }
                )
                continue

            reason = item.reason.strip()
            if not reason:
                rejected.append(
                    {
                        "diagnosis": row.name,
                        "value": value,
                        "reason": "候选没有理由（无理由的候选不进候选池）",
                    }
                )
                continue

            evidence, refusal = resolve_evidence(item, case)
            if evidence is None:
                rejected.append({"diagnosis": row.name, "value": value, "reason": refusal})
                continue

            note_parts = [f"理由：{reason}"]
            note_parts.append(f"依据类型：{BASIS_KIND_INFERRED}（无同等颗粒度明文条文，须人工确认）")
            divergence = _baseline_divergence(row, value)
            if divergence["note"]:
                note_parts.append(divergence["note"])

            payload.append(
                FieldCandidate(
                    field_name=row.field_name,
                    value=value,
                    status=FieldStatus.FILLED,
                    evidence=evidence,
                    basis=BASIS_INFERRED,
                    basis_kind=BASIS_KIND_INFERRED,
                    confidence=max(0.0, min(1.0, float(item.confidence))),
                    source_tool=self.name,
                    note="；".join(note_parts),
                    needs_adjudication=bool(divergence["needs_adjudication"]),
                )
            )
            entries.append(
                PendingItem(
                    field_name=row.field_name,
                    value=value,
                    reason=reason,
                    basis=BASIS_INFERRED,
                    basis_kind=BASIS_KIND_INFERRED,
                    source_doc=evidence.doc_type,
                    source_locator=evidence.locator(),
                    quote=evidence.quote,
                    confidence=max(0.0, min(1.0, float(item.confidence))),
                    risk=divergence["risk"],
                    mdc_impact="",
                )
            )
            details.append(
                {
                    "diagnosis": row.name,
                    "code": row.code,
                    "kind": row.kind,
                    "field_name": row.field_name,
                    "value": value,
                    "reason": reason,
                    "source_doc": evidence.doc_type,
                    "locator": evidence.locator(),
                    "quote": evidence.quote,
                    "confidence": max(0.0, min(1.0, float(item.confidence))),
                    "baseline_flag": row.baseline_flag,
                    "baseline_normalized": row.baseline_normalized,
                    "baseline_in_domain": row.baseline_in_domain,
                    "baseline_divergence": divergence["kind"],
                    "needs_adjudication": bool(divergence["needs_adjudication"]),
                }
            )
            judged_keys.add(row.key)

        if not payload:
            return ToolResult.failed(
                error_code=ErrorCode.ADMISSION_CONDITION_NO_CANDIDATE.value,
                reason=(
                    "模型未给出可回放出处锚点的入院病情标志候选（"
                    + ("；".join(str(item.get("reason")) for item in rejected) or "无候选")
                    + "）；只保留来源原文片段与出处位置，待人工判断（不选值、不填字段）"
                ),
                field_name=FIELD_NAME,
                degraded=True,
                value_domain=list(ADMISSION_CONDITION_VALUES),
                rejected_candidates=rejected,
                raw_excerpts=[item.to_dict() for item in excerpts],
            )

        missing = [row.to_dict() for row in rows if row.key not in judged_keys]
        out_of_domain = [
            {
                "diagnosis": row.name,
                "field_name": row.field_name,
                "baseline_flag": row.baseline_flag,
                "reason": (
                    f"来源已填的入院病情取值 {row.baseline_flag!r} 不在四取值域内"
                    f"（只允许 {' / '.join(ADMISSION_CONDITION_VALUES)}）—— 取值域违规，须人工订正"
                ),
            }
            for row in rows
            if row.baseline_in_domain is False
        ]
        pending = self._write_pending(entries)

        return ToolResult.filled(
            payload,
            field_name=FIELD_NAME,
            basis=BASIS_INFERRED,
            basis_kind=BASIS_KIND_INFERRED,
            value_domain=list(ADMISSION_CONDITION_VALUES),
            admission_conditions=details,
            missing_diagnoses=missing,
            out_of_domain_baselines=out_of_domain,
            rejected_candidates=rejected,
            source_failures=failures,
            pending_path=str(pending),
            pending_items=[entry.to_dict() for entry in entries],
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

    def _write_pending(self, entries: list[PendingItem]) -> Any:
        """把候选登记进待确认清单并落盘。

        落盘失败**不静默**：清单是这一栏唯一的待办记录，写不进去就要让上层知道。
        """
        pending = self._pending_list()
        pending.extend(entries)
        return pending.write()


# —— 基线比对 ——


def _baseline_divergence(row: DiagnosisRow, value: str) -> dict[str, Any]:
    """比对候选取值与来源已填取值，给出提示（不替人裁定）。

    三种情形：

    - 来源没填这一格 → 无提示（空着不等于填错）；
    - 来源填了且与候选一致 → 提示一致；
    - 来源填了但与候选不一致（或来源取值本身在四取值域外）→ 标
      ``needs_adjudication``，两个取值并列，工具不择一。
    """
    if row.baseline_in_domain is None:
        return {"kind": "未填", "note": "", "needs_adjudication": False, "risk": ""}
    if row.baseline_in_domain is False:
        return {
            "kind": "来源取值域违规",
            "note": (
                f"来源已填的入院病情取值 {row.baseline_flag!r} 不在四取值域内"
                f"（只允许 {' / '.join(ADMISSION_CONDITION_VALUES)}），须人工订正"
            ),
            "needs_adjudication": True,
            "risk": "取值域违规",
        }
    if row.baseline_normalized == value:
        return {
            "kind": "一致",
            "note": f"与来源已填取值「{row.baseline_flag}」一致",
            "needs_adjudication": False,
            "risk": "",
        }
    return {
        "kind": "不一致",
        "note": (
            f"与来源已填取值「{row.baseline_flag}」不一致（候选为「{value}」），"
            "两个取值并列，须人工裁定"
        ),
        "needs_adjudication": True,
        "risk": "取值不一致",
    }


# —— 提示词 ——


def build_messages(
    rows: list[DiagnosisRow],
    excerpts: list[NarrativeExcerpt],
    query: AdmissionConditionQuery,
) -> list[dict[str, str]]:
    """构造给模型的对话消息。

    提示词只做三件事：把取值域摆清楚、把原文摆给模型、把「不许改写原文、
    不许给诊断建议、没明文依据所以要给出理由」的约束讲清楚。不在提示词里暗示
    哪条诊断该取哪一档 —— 提示词一暗示，模型给的「理由」就成了替提示词背书，
    不是它自己读原文的结论。
    """
    system = (
        "你是病案编码员的助手，负责为出院诊断逐条判定「入院病情标志」。"
        "规则："
        "① 入院病情标志的取值域只有四档：无 / 有 / 入院前已有 / 非本次入院，"
        "不得给出域外取值；"
        "② 只做原文搬运与时间关系判断，不给诊断建议、不给治疗建议；"
        "③ 每条判定必须给出依据句（逐字摘自原文）与它的行号、字符区间，"
        "字符区间必须与原文句逐字对应；"
        "④ 每条判定必须给出理由（这条诊断属于哪一档，依据原文里的哪句话）；"
        "⑤ 规范只给了取值域、没给判定算子，你给的是候选不是结论，最终由编码员确认；"
        "⑥ 不要输出「已选定」之类的话。"
    )
    diagnosis_lines = [
        f"[D{index}] {row.name}"
        + (f"（{row.code}）" if row.code else "")
        + (f"｜{row.kind}" if row.kind else "")
        for index, row in enumerate(rows[: query.max_diagnoses])
    ]
    excerpt_lines = [item.to_prompt_line() for item in excerpts]
    body = "出院诊断清单：\n" + "\n".join(diagnosis_lines)
    if excerpt_lines:
        body += "\n\n入院情况叙述片段：\n" + "\n".join(excerpt_lines)
    else:
        body += "\n\n（本次病历包没有可引用的入院情况叙述，判定依据只能来自已填的入院病情标志。）"
    if query.hint.strip():
        body += f"\n\n编码员提示：{query.hint.strip()}"
    body += (
        "\n\n请逐条给出入院病情标志候选（判不出的诊断就不给这一条），"
        "diagnosis 填诊断清单里的名称，value 只能是四档之一，"
        "source_doc 填来源片段里标明的文书标识或文书类型，"
        "quote 逐字照抄原文句，line_no / char_start / char_end 与来源片段保持一致。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": body},
    ]


def _as_flag_model(raw: Any) -> Optional[AdmissionFlagModel]:
    """把回包里的原始条目转成结构化模型（不合规返回 ``None``）。"""
    if isinstance(raw, AdmissionFlagModel):
        return raw
    if not isinstance(raw, dict):
        return None
    try:
        return AdmissionFlagModel.model_validate(raw)
    except Exception:  # noqa: BLE001 - 结构不合规一律拒收，不猜
        return None


__all__ = [
    "ADMISSION_CONDITION_VALUES",
    "ADMISSION_NOT_CAUSE",
    "ADMISSION_NONE",
    "ADMISSION_PRE_EXISTING",
    "ADMISSION_PRESENT",
    "BASIS_INFERRED",
    "BASIS_KIND_INFERRED",
    "BASIS_VALUE_DOMAIN",
    "DiagnosisRow",
    "FIELD_NAME",
    "NarrativeExcerpt",
    "SOURCE_SETTLEMENT",
    "SOURCE_SPEC_2016",
    "VALUE_ALIASES",
    "AdmissionConditionQuery",
    "AdmissionConditionReply",
    "AdmissionConditionTool",
    "AdmissionFlagModel",
    "build_messages",
    "collect_admission_narrative",
    "collect_diagnoses",
    "field_name_for",
    "normalize_admission_condition",
]
