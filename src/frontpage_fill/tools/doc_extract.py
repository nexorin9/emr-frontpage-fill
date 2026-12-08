"""取材工具②：文书要素抽取（出院记录 / 手术记录 / 病理报告 …）。

从自由文书抽要素并保留出处锚点：文书 + 行号 + 字符区间 + 原文句。
病历没有像素坐标系，锚点空间就是「句子 + 位置」，任一字段须能在两步内回放到原文句。

**三态语义**（与全产品一致，``models.FieldStatus``）：

- ``filled``：文书里取到了这个要素；
- ``absent``：这份文书里**确无**此要素（真没有，不是没抽）；
- ``failed``：取材失败（文书读不出来 / 解析异常），带错误码。

「**工具不支持这个要素**」是第四种情况，不落在 absent 一侧：它带 ``E2007``
显式报错。把「工具没抽」写成「来源中确无」，编码员就会把工具的能力缺口当成
病历里本来就没有 —— 金标准回归里 GOLD-A43 指出的正是这个缺陷。

「**这份文书没读出来**」同样不是 absent：取数适配层把读不动的文件记成失败来源
（``SourceResult``），本工具按同一套文件名→文书类型口径把它反查回来，落成字段级
failed 并带上原始错误码（如 ``E1002`` 编码不可解码）。取不出来不等于没有值。
"""

from __future__ import annotations

import re
from typing import Optional

from pydantic import BaseModel, Field

from ..doc_types import doc_type_for
from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Document, Evidence, SourceResult
from .base import BaseTool, ToolArgs, ToolResult

HEADING_RE = re.compile(r"^\s*[一二三四五六七八九十]+\s*、\s*(\S.*?)\s*$")
NUMBERED_RE = re.compile(r"^\s*(\d+)\s*[.．、]\s*(\S.*?)\s*$")
OPERATION_RE = re.compile(r"^\s*(\S.*?)\s+(\d{4}-\d{2}-\d{2})\s*$")
DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")

#: 「手术名称：xxx」这类标注行。
OPERATION_NAME_RE = re.compile(r"^\s*手术名称\s*[:：]\s*(\S.*?)\s*$")
#: 「病理诊断：xxx」这类标注行。
PATHOLOGY_RE = re.compile(r"^\s*病理诊断\s*[:：]\s*(\S.*?)\s*$")
#: 「影像诊断：xxx」这类标注行（影像报告的结论行）。
IMAGING_RE = re.compile(
    r"^\s*(?:影像诊断|诊断意见|最终诊断|影像学诊断|诊断)\s*[:：]\s*(\S.*?)\s*$"
)
#: 「离院方式：xxx」这类标注行。
DISCHARGE_LABEL_RE = re.compile(r"^\s*离院方式\s*[:：]\s*(\S.*?)\s*$")
#: 「手术日期：2026-03-03」这类标注行。
OPERATION_DATE_RE = re.compile(r"^\s*手术日期\s*[:：]\s*(\S.*?)\s*$")

#: 离院方式取值 → 原文表述（按匹配优先级排列）。
#:
#: 顺序有讲究：**去向 / 结局先于转归**。出院情况里常见「一般情况好转，予转院至
#: 上级医院」这种写法 —— 病人是转走的，离院方式就是「转院」；「好转」说的是
#: 转归，不是离院方式本身。先匹配去向，就不会把好转误当成离院方式。
#:
#: 取值域按出院情况原文表述（治愈 / 好转 / 未愈 / 转院 / 死亡），
#: 数值码（2/3 时须填拟接收机构名称与代码）由结构化来源归口，见
#: domain/dictionaries/医保结算清单字段规范.md §2、§3 填报硬规则第 4 条。
DISCHARGE_PATTERNS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("转入其他医疗机构", ("转入其他医疗机构", "转入其他医院", "转往其他医院", "转至其他医疗机构"), "去向"),
    ("转院", ("转院", "转至上级医院", "转往上级医院", "转上级医院"), "去向"),
    ("死亡", ("死亡",), "结局"),
    ("未愈", ("未愈",), "转归"),
    ("治愈", ("治愈",), "转归"),
    ("好转", ("好转",), "转归"),
)

PRIMARY_DIAGNOSIS_BASIS = (
    "经验推断：首页主要诊断依据病情最复杂 / 资源消耗最多，"
    "无同等颗粒度条文（domain/dictionaries/医保结算清单字段规范.md §4）"
)
DIAGNOSIS_BASIS = (
    "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 3 条"
    "（有则必填，无则空项）"
)
DISCHARGE_BASIS = (
    "domain/dictionaries/医保结算清单字段规范.md §2 住院诊疗信息关键字段（离院方式）"
    " + §3 填报硬规则第 4 条（离院方式为 2/3 时拟接收机构名称、代码必有值）"
)
OPERATION_BASIS = "国卫办医发〔2016〕24号 第二十二条（主要手术选择与排序）"
PATHOLOGY_BASIS = (
    "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 3 条"
    "（有则必填，无则空项）+ §4（首页主要诊断口径）"
)
IMAGING_BASIS = (
    "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 3 条"
    "（有则必填，无则空项）+ §4（首页主要诊断口径）"
)


class DocQuery(ToolArgs):
    """文书抽取入参契约。"""

    doc_type: str = Field(..., description="要抽的文书类型，如 出院记录 / 手术记录 / 病理报告")
    field_name: str = Field(..., description="要抽的字段名，如 主要诊断 / 其他诊断 / 离院方式 / 主要手术")


class DocExtractTool(BaseTool):
    """从自由文书抽要素，保留出处锚点。"""

    name = "doc_extract"
    description = (
        "从出院记录 / 手术记录 / 病理报告等自由文书抽首页要素，"
        "每条候选带文书名 + 行号 + 字符区间，可回跳原文。"
    )
    args_schema = DocQuery

    #: (文书类型, 要素名) → 抽取方法名。
    #:
    #: 表里没有的组合一律显式报 ``E2007``（工具能力缺口），不落 absent ——
    #: 「工具没抽」与「文书里确无」是两件事，混起来编码员就会去翻病历。
    HANDLERS: dict[tuple[str, str], str] = {
        ("出院记录", "主要诊断"): "_primary_diagnosis",
        ("出院记录", "其他诊断"): "_other_diagnoses",
        ("出院记录", "出院诊断"): "_all_diagnoses",
        ("出院记录", "离院方式"): "_discharge_method",
        ("出院记录", "主要手术"): "_main_operation",
        ("出院记录", "手术操作"): "_all_operations",
        ("手术记录", "主要手术"): "_surgery_note_operation",
        ("手术记录", "手术日期"): "_surgery_note_operation_date",
        ("手术记录", "手术操作"): "_all_operations",
        ("病理报告", "病理诊断"): "_pathology_diagnosis",
        ("影像报告", "影像诊断"): "_imaging_diagnosis",
    }

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        query = DocQuery.model_validate(args.model_dump() if isinstance(args, BaseModel) else args)

        handler_name = self.HANDLERS.get((query.doc_type, query.field_name))
        if handler_name is None:
            raise ExtractionError(
                ErrorCode.TOOL_ELEMENT_UNSUPPORTED,
                "本工具不支持该文书要素（工具能力缺口，不是「来源中确无」）",
                tool=self.name,
                doc_type=query.doc_type,
                field_name=query.field_name,
                supported=sorted(f"{doc_type}/{field}" for doc_type, field in self.HANDLERS),
            )

        doc = case.document_by_type(query.doc_type)
        if doc is None:
            # 文书不在包里：先分清「压根没有这份文书」与「这份文书读不出来」。
            failed = self._failed_source_for(case, query.doc_type)
            if failed is not None:
                return ToolResult.failed(
                    error_code=failed.error_code or ErrorCode.TOOL_FAILED.value,
                    reason=(
                        f"{query.doc_type} 取材失败（来源 {failed.source_name}）：{failed.message}"
                        "——取不出来不等于没有值，请让信息科处理该来源后重投"
                    ),
                    doc_type=query.doc_type,
                    field_name=query.field_name,
                    source_name=failed.source_name,
                )
            return ToolResult.absent(
                reason=f"来源中确无 {query.doc_type}",
                doc_type=query.doc_type,
                field_name=query.field_name,
            )

        if not isinstance(doc.text, str):
            return ToolResult.failed(
                error_code=ErrorCode.DOC_PARSE_FAILED.value,
                reason=f"{query.doc_type} 正文不是文本（类型 {type(doc.text).__name__}），文书读不动",
                doc_type=query.doc_type,
                field_name=query.field_name,
            )
        if not doc.text.strip():
            return ToolResult.absent(
                reason=f"{query.doc_type} 文本为空，来源中确无「{query.field_name}」",
                doc_type=query.doc_type,
                field_name=query.field_name,
            )

        try:
            candidates = getattr(self, handler_name)(doc)
        except ExtractionError:
            raise
        except Exception as err:  # 解析异常 → 失败，不是「确无」
            return ToolResult.failed(
                error_code=ErrorCode.DOC_PARSE_FAILED.value,
                reason=(
                    f"解析 {query.doc_type} 的「{query.field_name}」出错："
                    f"{type(err).__name__}: {err}"
                ),
                doc_type=query.doc_type,
                field_name=query.field_name,
            )

        if not candidates:
            return ToolResult.absent(
                reason=f"{query.doc_type} 中确无「{query.field_name}」",
                doc_type=query.doc_type,
                field_name=query.field_name,
            )
        return ToolResult.filled(
            candidates,
            doc_type=query.doc_type,
            field_name=query.field_name,
        )

    # —— 来源失败透传 ——

    def _failed_source_for(self, case: CasePackage, doc_type: str) -> Optional[SourceResult]:
        """找出「这一类文书取材失败」的来源记录。

        取数适配层把读不动的文件记成失败来源（``source_name`` = 文件名）。
        这里按**同一套**文件名→文书类型口径反查，保证「文件在、但读不出来」
        与「这份文书压根不在包里」两种情况不混：前者是 failed，后者是 absent。
        """
        for result in case.failed_sources():
            if doc_type_for(result.source_name) == doc_type:
                return result
        return None

    # —— 出院记录 ——

    def _primary_diagnosis(self, doc: Document) -> list:
        entries = self._numbered_entries(doc, "出院诊断")
        if not entries:
            return []
        line_no, offset, content, value = entries[0]
        return [
            self.build_candidate(
                "主要诊断",
                value,
                evidence=self._evidence(doc, line_no, offset, content, value),
                basis=PRIMARY_DIAGNOSIS_BASIS,
                basis_kind="经验推断",
                confidence=0.85,
                note="取自出院记录「出院诊断」第 1 条",
            )
        ]

    def _other_diagnoses(self, doc: Document) -> list:
        entries = self._numbered_entries(doc, "出院诊断")
        candidates = []
        for line_no, offset, content, value in entries[1:]:
            candidates.append(
                self.build_candidate(
                    "其他诊断",
                    value,
                    evidence=self._evidence(doc, line_no, offset, content, value),
                    basis="国卫办医发〔2016〕24号 第十九条（并发症先于合并症排序）",
                    confidence=0.8,
                    note="取自出院记录「出院诊断」非首条",
                )
            )
        return candidates

    def _all_diagnoses(self, doc: Document) -> list:
        """出院诊断全量条目（首页「出院诊断」栏本身）。"""
        candidates = []
        for index, (line_no, offset, content, value) in enumerate(
            self._numbered_entries(doc, "出院诊断")
        ):
            candidates.append(
                self.build_candidate(
                    "出院诊断",
                    value,
                    evidence=self._evidence(doc, line_no, offset, content, value),
                    basis=DIAGNOSIS_BASIS,
                    confidence=0.85 if index == 0 else 0.8,
                    note=f"取自出院记录「出院诊断」第 {index + 1} 条",
                )
            )
        return candidates

    def _discharge_method(self, doc: Document) -> list:
        """离院方式：显式小节 → 标注行 → 出院情况小节。

        院内出院记录把离院方式写在哪儿并不统一：常见「四、离院方式」独立小节，
        也常见写在「三、出院情况」里（如「按治愈出院」「予转院至上级医院」）。
        只认一种就会漏掉另一种，把本来能判的字段判成「来源中确无」。
        """
        lines = list(_iter_lines(doc.text))

        # 1) 显式「离院方式」小节：整节内容就是离院方式，命中即可。
        for title, body in self._sections(doc, ("离院方式",)):
            hit = self._match_discharge(body, require_context=False)
            if hit:
                return [self._discharge_candidate(doc, title, hit)]

        # 2) 标注行「离院方式：治愈」（无小节时也常见）。
        for line_no, offset, content in lines:
            match = DISCHARGE_LABEL_RE.match(content)
            if match:
                value = _clean_value(match.group(1))
                if value:
                    index = content.find(value)
                    return [
                        self.build_candidate(
                            "离院方式",
                            value,
                            evidence=self._evidence(doc, line_no, offset, content, value, index),
                            basis=DISCHARGE_BASIS,
                            confidence=0.85,
                            note=f"取自{doc.doc_type}「离院方式」标注行：{content.strip()}",
                        )
                    ]

        # 3) 「出院情况」小节：转归类（治愈 / 好转 / 未愈）须同行出现「出院 / 离院」，
        #    否则「一般情况好转」这种转归描述会被误当成离院方式。
        for title, body in self._sections(doc, ("出院情况",)):
            hit = self._match_discharge(body, require_context=True)
            if hit:
                return [self._discharge_candidate(doc, title, hit)]
        return []

    def _main_operation(self, doc: Document) -> list:
        """出院记录里的手术操作节（形如「腹腔镜下阑尾切除术   2026-03-03」）。"""
        for title, body in self._sections(doc, ("手术操作", "手术")):
            for line_no, offset, content in body:
                match = OPERATION_RE.match(content)
                if not match:
                    continue
                name, date = match.group(1), match.group(2)
                index = content.index(name)
                return [
                    self.build_candidate(
                        "主要手术",
                        name,
                        evidence=self._evidence(doc, line_no, offset, content, name, index),
                        basis=OPERATION_BASIS,
                        confidence=0.85,
                        note=f"手术日期={date}",
                    )
                ]
        return []

    def _all_operations(self, doc: Document) -> list:
        """手术操作全量条目（首页「手术操作」栏本身）。

        主要手术只是这张单子里的**一条** —— 排序（第二十二条：手术及操作按时间先后
        排序、主要手术填在首位）看的是整张单子，所以这里返回**全部**条目。

        出院记录：读「手术操作 / 手术及操作」小节，每行一条（「名称   日期」或
        「1. 名称  日期」两种写法都认）；手术记录：读每条「手术名称：xxx」标注行。
        """
        candidates: list = []
        if doc.doc_type == "手术记录":
            lines = list(_iter_lines(doc.text))
            for index, (line_no, offset, content) in enumerate(lines):
                match = OPERATION_NAME_RE.match(content)
                if not match:
                    continue
                name = _clean_value(match.group(1))
                if not name or _is_not_operation_line(name) or content.find(name) < 0:
                    continue
                date = self._operation_date(lines, index)
                candidates.append(
                    self.build_candidate(
                        "手术操作",
                        name,
                        evidence=self._evidence(
                            doc, line_no, offset, content, name, content.find(name)
                        ),
                        basis=OPERATION_BASIS,
                        confidence=0.9,
                        note=f"取自{doc.doc_type}「手术名称」：{name}"
                        + (f"；手术日期={date}" if date else "；手术日期未在文书中写明"),
                    )
                )
            return candidates

        for title, body in self._sections(doc, ("手术操作", "手术及操作")):
            for line_no, offset, content in body:
                entry = _clean_value(content)
                numbered = NUMBERED_RE.match(content)
                if numbered:
                    entry = numbered.group(2).strip()
                date = ""
                match = OPERATION_RE.match(entry)
                if match:
                    entry = match.group(1).strip()
                    date = match.group(2)
                if not entry or _is_not_operation_line(entry) or content.find(entry) < 0:
                    continue
                candidates.append(
                    self.build_candidate(
                        "手术操作",
                        entry,
                        evidence=self._evidence(
                            doc, line_no, offset, content, entry, content.find(entry)
                        ),
                        basis=OPERATION_BASIS,
                        confidence=0.85,
                        note=f"取自{doc.doc_type}「{title}」节"
                        + (f"；手术日期={date}" if date else "；手术日期未在文书中写明"),
                    )
                )
        return candidates

    # —— 手术记录 ——

    def _surgery_note_operation(self, doc: Document) -> list:
        """手术记录里的手术名称（附手术日期）。"""
        lines = list(_iter_lines(doc.text))

        for index, (line_no, offset, content) in enumerate(lines):
            match = OPERATION_NAME_RE.match(content)
            if match:
                name = _clean_value(match.group(1))
                if not name:
                    continue
                date = self._operation_date(lines, index)
                return [
                    self.build_candidate(
                        "主要手术",
                        name,
                        evidence=self._evidence(doc, line_no, offset, content, name, content.find(name)),
                        basis=OPERATION_BASIS,
                        confidence=0.9,
                        note=f"取自{doc.doc_type}「手术名称」：{name}"
                        + (f"；手术日期={date}" if date else "；手术日期未在文书中写明"),
                    )
                ]

        # 「手术名称」小节下的首行
        for title, body in self._sections(doc, ("手术名称", "术式")):
            for line_no, offset, content in body:
                name = _clean_value(content)
                if name:
                    return [
                        self.build_candidate(
                            "主要手术",
                            name,
                            evidence=self._evidence(doc, line_no, offset, content, name, content.find(name)),
                            basis=OPERATION_BASIS,
                            confidence=0.85,
                            note=f"取自{doc.doc_type}「{title}」节",
                        )
                    ]

        # 带日期的整行「名称   日期」
        for line_no, offset, content in lines:
            match = OPERATION_RE.match(content)
            if match:
                name = _clean_value(match.group(1))
                if not name:
                    continue
                return [
                    self.build_candidate(
                        "主要手术",
                        name,
                        evidence=self._evidence(doc, line_no, offset, content, name, content.find(name)),
                        basis=OPERATION_BASIS,
                        confidence=0.85,
                        note=f"手术日期={match.group(2)}",
                    )
                ]
        return []

    def _surgery_note_operation_date(self, doc: Document) -> list:
        """手术记录里的手术日期（单独成一个要素，供首页「手术日期」栏取用）。"""
        lines = list(_iter_lines(doc.text))
        for line_no, offset, content in lines:
            match = OPERATION_DATE_RE.match(content)
            if match:
                value = _clean_value(match.group(1))
                if value:
                    return [
                        self.build_candidate(
                            "手术日期",
                            value,
                            evidence=self._evidence(doc, line_no, offset, content, value, content.find(value)),
                            basis=OPERATION_BASIS,
                            confidence=0.9,
                            note=f"取自{doc.doc_type}「手术日期」标注行",
                        )
                    ]
        for line_no, offset, content in lines:
            match = OPERATION_RE.match(content)
            if match:
                date = match.group(2)
                index = content.find(date)
                return [
                    self.build_candidate(
                        "手术日期",
                        date,
                        evidence=self._evidence(doc, line_no, offset, content, date, index),
                        basis=OPERATION_BASIS,
                        confidence=0.85,
                        note=f"取自{doc.doc_type}手术操作行",
                    )
                ]
        return []

    def _operation_date(self, lines: list[tuple[int, int, str]], around: int) -> str:
        """手术名称所在行附近找手术日期（自身行 → 往后 3 行 → 往前 3 行）。"""
        for offset in range(0, 4):
            for index in (around + offset, around - offset):
                if index < 0 or index >= len(lines):
                    continue
                content = lines[index][2]
                match = OPERATION_DATE_RE.match(content)
                if match:
                    return _clean_value(match.group(1))
                if offset:
                    found = DATE_RE.search(content)
                    if found and index != around:
                        return found.group(0)
        return ""

    # —— 病理报告 ——

    def _pathology_diagnosis(self, doc: Document) -> list:
        """病理报告里的病理诊断（「病理诊断：xxx」标注行，或同名小节下的正文）。"""
        lines = list(_iter_lines(doc.text))
        for line_no, offset, content in lines:
            match = PATHOLOGY_RE.match(content)
            if not match:
                continue
            value = _clean_value(match.group(1))
            if not value:
                continue
            return [
                self.build_candidate(
                    "病理诊断",
                    value,
                    evidence=self._evidence(doc, line_no, offset, content, value, content.find(value)),
                    basis=PATHOLOGY_BASIS,
                    confidence=0.9,
                    note=f"取自{doc.doc_type}：{content.strip()}",
                )
            ]

        for title, body in self._sections(doc, ("病理诊断",)):
            for line_no, offset, content in body:
                value = _clean_value(content)
                if not value:
                    continue
                return [
                    self.build_candidate(
                        "病理诊断",
                        value,
                        evidence=self._evidence(doc, line_no, offset, content, value, content.find(value)),
                        basis=PATHOLOGY_BASIS,
                        confidence=0.85,
                        note=f"取自{doc.doc_type}「{title}」节",
                    )
                ]
        return []

    # —— 影像报告 ——

    def _imaging_diagnosis(self, doc: Document) -> list:
        """影像报告的结论行（「影像诊断：xxx」/「诊断意见：xxx」）。

        影像报告是本次住院的**最终诊断依据之一**（与病理报告同类），
        跨来源一致性比对要用它跟出院诊断对账，因此这里按报告接口的正文取结论。

        只认结论行（``影像诊断`` / ``诊断意见`` / ``最终诊断`` / ``诊断``），
        不把「影像所见」当结论 —— 所见是描述，不是诊断结论。
        """
        lines = list(_iter_lines(doc.text))
        for line_no, offset, content in lines:
            match = IMAGING_RE.match(content)
            if not match:
                continue
            value = _clean_value(match.group(1))
            if not value:
                continue
            return [
                self.build_candidate(
                    "影像诊断",
                    value,
                    evidence=self._evidence(doc, line_no, offset, content, value, content.find(value)),
                    basis=IMAGING_BASIS,
                    confidence=0.9,
                    note=f"取自{doc.doc_type}：{content.strip()}",
                )
            ]
        return []

    # —— 内部工具 ——

    def _discharge_candidate(self, doc: Document, title: str, hit: tuple) -> object:
        value, line_no, offset, content, phrase, index = hit
        return self.build_candidate(
            "离院方式",
            value,
            evidence=self._evidence(doc, line_no, offset, content, phrase, index),
            basis=DISCHARGE_BASIS,
            confidence=0.85,
            note=(
                f"取自{doc.doc_type}「{title}」节：{content.strip()}"
                "（离院方式按原文表述取值；去向 / 结局优先于转归，取值匹配顺序为经验推断）"
            ),
        )

    def _match_discharge(self, lines: list[tuple[int, int, str]], *, require_context: bool):
        """在一组行里找离院方式表述，按「去向 / 结局先于转归」的优先级返回。

        返回 (取值, 行号, 行偏移, 行内容, 命中的原文短语, 短语在行内的位置)；
        找不到返回 ``None``。

        ``require_context=True``（用于「出院情况」小节）时，转归类取值
        （治愈 / 好转 / 未愈）须**同行出现「出院 / 离院」**才算数 —— 否则
        「患者一般情况好转」会被误判成离院方式=好转。
        """
        for value, phrases, kind in DISCHARGE_PATTERNS:
            if require_context and kind == "转归":
                candidates = [
                    (line_no, offset, content, phrase, content.find(phrase))
                    for line_no, offset, content in lines
                    for phrase in phrases
                    if content.find(phrase) >= 0 and ("出院" in content or "离院" in content)
                ]
            else:
                candidates = [
                    (line_no, offset, content, phrase, content.find(phrase))
                    for line_no, offset, content in lines
                    for phrase in phrases
                    if content.find(phrase) >= 0
                ]
            if candidates:
                line_no, offset, content, phrase, index = candidates[0]
                return value, line_no, offset, content, phrase, index
        return None

    def _sections(self, doc: Document, keywords: tuple[str, ...]) -> list[tuple[str, list[tuple[int, int, str]]]]:
        """按中文序号标题切节，返回 [(节标题, [(行号, 行偏移, 行内容)])]。

        只返回标题里含给定关键词的节；标题之前的内容（文书抬头等）不算一节。
        """
        sections: list[tuple[str, list[tuple[int, int, str]]]] = []
        title = ""
        body: list[tuple[int, int, str]] = []
        for line_no, offset, content in _iter_lines(doc.text):
            heading = HEADING_RE.match(content)
            if heading:
                if title or body:
                    sections.append((title, body))
                title = heading.group(1)
                body = []
                continue
            if content.strip():
                body.append((line_no, offset, content))
        if title or body:
            sections.append((title, body))
        return [(name, lines) for name, lines in sections if any(key in name for key in keywords)]

    def _section_lines(self, doc: Document, section_keyword: str) -> list[tuple[int, int, str]]:
        """取某节（按中文序号标题）下的正文行，返回 (行号, 起始偏移, 行内容)。"""
        for _title, body in self._sections(doc, (section_keyword,)):
            return body
        return []

    def _numbered_entries(self, doc: Document, section_keyword: str) -> list[tuple[int, int, str, str]]:
        """取某节下的编号条目，返回 (行号, 行起始偏移, 行内容, 条目内容)。"""
        entries = []
        for line_no, offset, content in self._section_lines(doc, section_keyword):
            match = NUMBERED_RE.match(content)
            if match:
                entries.append((line_no, offset, content, match.group(2)))
        return entries

    def _evidence(
        self,
        doc: Document,
        line_no: int,
        line_offset: int,
        content: str,
        quote: str,
        index: Optional[int] = None,
    ) -> Evidence:
        """构造锚点：doc.text[char_start:char_end] 必须等于 quote。

        锚点漂移（原文句在该行内找不到）**显式报错**，不静默把区间挪到行首 ——
        挪了之后锚点还能自洽（切片等于行首那几个字），但它指向的是别的内容，
        编码员回跳过去看到的是一句不相干的话。
        """
        if index is None:
            index = content.find(quote)
        if index < 0:
            raise ExtractionError(
                ErrorCode.DOC_PARSE_FAILED,
                "锚点漂移：原文句在该行内定位不到，不静默改写字符区间",
                doc_type=doc.doc_type,
                doc_id=doc.doc_id,
                line_no=line_no,
                quote=quote,
            )
        char_start = line_offset + index
        char_end = char_start + len(quote)
        return Evidence(
            doc_type=doc.doc_type,
            doc_id=doc.doc_id,
            line_no=line_no,
            char_start=char_start,
            char_end=char_end,
            quote=quote,
        )


def _clean_value(text: str) -> str:
    """去掉首尾空白与句末标点（取值本身，不改写原文）。"""
    return text.strip().strip("。；;，,、").strip()


#: 手术节里**不是手术条目**的行（说明行 / 计数行 / 「本次未行手术」）。
#:
#: 这些行混在「手术操作」小节里很常见（「本次住院共行手术 1 次」「未行手术」），
#: 当成手术名收进去，首页就会凭空多出一台手术。
NON_OPERATION_MARKERS: tuple[str, ...] = (
    "手术共",
    "共行手术",
    "手术名称",
    "手术方式",
    "术式",
    "如下",
    "以下",
    "备注",
    "说明",
    "无手术",
    "未行手术",
    "未手术",
)


def _is_not_operation_line(text: str) -> bool:
    """这一行是不是「不是手术条目」的说明性文字。"""
    return any(marker in text for marker in NON_OPERATION_MARKERS)


def _iter_lines(text: str):
    """逐行产出 (行号, 行起始字符偏移, 行内容)。"""
    offset = 0
    for line_no, raw in enumerate(text.splitlines(keepends=True), start=1):
        content = raw.rstrip("\r\n")
        yield line_no, offset, content
        offset += len(raw)
