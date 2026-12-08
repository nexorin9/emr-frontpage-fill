"""取材工具①：结构化来源（住院登记 / 出院诊断 / 手术操作 / 医嘱执行）。

四类结构化来源共用同一条「三态阶梯」：

    选表 ── 专属表缺必备列（字段改名）──▶ failed（E1003，带缺失列名）
         ── 该来源整源已失败 ──────────▶ failed（沿用适配层原错误码，不换成别的码）
         ── 表在但没有记录 ────────────▶ absent（来源中确无）
         ── 包里根本没有这类来源 ─────▶ absent（来源中确无）
         ── 正常取到 ─────────────────▶ filled

「失败」与「确无」的分界只有一条：**这个来源在包里存不存在、读不读得动**。
存在但读不动（字段改名、编码错、超时、权限不足）→ failed；不存在、或确实没有
这条记录 → absent。两者在编排层分别记账：failed 是收敛阻塞项，absent 不是。
判错一次，要么整单卡住，要么把一次可见的故障写成「来源里本来就没有」。

选表口径按三档认（见 ``SourceSpec``）：

1. **专属表** —— 表名带业务名（住院登记 / 出院诊断 / 手术操作 / 医嘱执行）；
2. **承载表** —— 表里有本类数据的识别列（如「诊断名称」）；
3. **共享表** —— 住院病案首页导出表：它本身就分栏承载住院登记 / 出院诊断 /
   手术操作三块（这正是首页的栏目结构），因此缺列 = 导出格式变了 = failed；
   但它**不**承载医嘱执行明细，医嘱执行明细只在专属医嘱表里。

本轮起，四类来源的查询、失败语义与出处锚点都落在这里；编排层只按名字键派发，
不重复实现三态判定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Evidence, FieldStatus, StructuredTable, cell_text
from .base import BaseTool, ToolArgs, ToolResult
from .guardrail import is_settlement_list_source

# —— 依据（文件 + 文号 + 条款）——
#
# 主要诊断选择无同等颗粒度条文：依据「domain/dictionaries/医保结算清单字段规范.md §4」，
# 结算清单主诊断依据住院诊疗过程、首页主诊断依据病情最复杂 / 资源消耗最多，两者可以不同。
# 因此首页主诊断的「选哪一个」在本轮标为经验推断，由编码员人工确认。
PRIMARY_DIAGNOSIS_BASIS = (
    "经验推断：首页主要诊断依据病情最复杂 / 资源消耗最多，"
    "无同等颗粒度条文（domain/dictionaries/医保结算清单字段规范.md §4）"
)
DIAGNOSIS_BASIS = "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 4 条（主诊断有且只有一个）"
OPERATION_BASIS = "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 4 条（手术操作不为空时主手术有且只有一个）"
REGISTRATION_BASIS = "domain/dictionaries/医保结算清单字段规范.md §2 住院诊疗信息关键字段（入院/出院时间、科别）"
REGISTRATION_IDENTITY_BASIS = "domain/dictionaries/医保结算清单字段规范.md §1 基本信息（患者身份识别）"
ORDER_OPERATION_BASIS = "domain/dictionaries/医保结算清单字段规范.md §2 住院诊疗信息关键字段（手术及操作：名称 + 代码 + 日期 + 麻醉方式，含主要标识）"
ORDER_DISCHARGE_BASIS = "domain/dictionaries/医保结算清单字段规范.md §2 住院诊疗信息关键字段（离院方式）"

# 医嘱执行里能唯一确定离院方式的三个词。「出院」「自动出院」等词不能唯一确定
# 离院方式（治愈 / 好转 / 未愈），因此不作为候选值。
ORDER_DISCHARGE_KEYWORDS = ("转院", "转入其他医疗机构", "死亡")

# 医嘱执行状态：未执行 / 已作废的医嘱不构成已发生的诊疗行为，不进首页候选。
ORDER_EXECUTION_DEAD_STATES = ("未执行", "未开始", "作废", "已作废", "已撤销", "已停")

# 住院登记来源的字段映射：首页字段 ← 来源列
REGISTRATION_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("住院号", "住院号", REGISTRATION_IDENTITY_BASIS),
    ("病案号", "病案号", REGISTRATION_IDENTITY_BASIS),
    ("入院时间", "入院时间", REGISTRATION_BASIS),
    ("出院时间", "出院时间", REGISTRATION_BASIS),
    ("科别", "科室", REGISTRATION_BASIS),
    ("性别", "性别", REGISTRATION_IDENTITY_BASIS),
    ("年龄", "年龄", REGISTRATION_IDENTITY_BASIS),
)

# 住院病案首页导出表：共享表，承载住院登记 / 出院诊断 / 手术操作三块。
SHARED_EXPORT_NAMES = ("住院病案首页", "病案首页", "首页导出", "结构化导出")


@dataclass(frozen=True)
class SourceSpec:
    """一类结构化来源的识别口径与必备列。

    - ``preferred_names``：**专属表**表名特征。专属表缺必备列 = 字段改名 → 整源 failed。
    - ``identity_columns``：**承载表**列特征（表里有本类数据的识别列即命中）。
    - ``shared_names``：**共享表**表名特征（首页导出表）。共享表缺必备列同样按
      字段改名处理；但共享表不承载的来源（如医嘱执行明细）不算候选。
    - ``required_columns``：缺任一列 → 整源 failed（字段改名），不从残缺来源推断。
    - ``optional_columns``：缺则该字段不产出，不算整源失败。
    """

    kind: str
    title: str
    preferred_names: tuple[str, ...]
    identity_columns: tuple[str, ...]
    shared_names: tuple[str, ...]
    required_columns: tuple[str, ...]
    optional_columns: tuple[str, ...]


SOURCE_SPECS: dict[str, SourceSpec] = {
    "registration": SourceSpec(
        kind="registration",
        title="住院登记",
        preferred_names=("住院登记", "入院登记", "住院登记信息"),
        identity_columns=("住院号",),
        shared_names=SHARED_EXPORT_NAMES,
        required_columns=("住院号", "入院时间", "出院时间"),
        optional_columns=("病案号", "性别", "年龄", "科室"),
    ),
    "diagnosis": SourceSpec(
        kind="diagnosis",
        title="出院诊断",
        preferred_names=("出院诊断", "入院诊断", "诊断明细"),
        identity_columns=("诊断名称", "诊断类型"),
        shared_names=SHARED_EXPORT_NAMES,
        required_columns=("诊断类型", "诊断名称"),
        optional_columns=("诊断代码", "入院病情"),
    ),
    "operation": SourceSpec(
        kind="operation",
        title="手术操作",
        preferred_names=("手术操作", "手术明细", "手术记录"),
        identity_columns=("手术名称",),
        shared_names=SHARED_EXPORT_NAMES,
        required_columns=("手术名称",),
        optional_columns=("手术代码", "手术日期", "主要标识", "麻醉方式"),
    ),
    "order_execution": SourceSpec(
        kind="order_execution",
        title="医嘱执行",
        preferred_names=("医嘱执行", "医嘱明细", "医嘱记录"),
        identity_columns=("医嘱内容", "医嘱类别"),
        shared_names=(),  # 首页导出表不承载医嘱执行明细
        required_columns=("医嘱内容",),
        optional_columns=("医嘱类别", "执行时间", "执行状态", "主要标识", "麻醉方式", "手术名称", "手术代码", "手术日期"),
    ),
}

SOURCE_ROLES = ("primary", "other", "any")
ORDER_ROLES = ("operation", "discharge")


class StructuredQuery(ToolArgs):
    """结构化来源查询入参契约。"""

    kind: Literal["registration", "diagnosis", "operation", "order_execution"] = Field(
        ...,
        description=(
            "查哪一类结构化来源：registration 住院登记 / diagnosis 出院诊断 / "
            "operation 手术操作 / order_execution 医嘱执行"
        ),
    )
    role: Literal["primary", "other", "any", "operation", "discharge"] = Field(
        "any",
        description=(
            "取哪一档：primary 主要项 / other 其他项 / any 全部（登记、诊断、手术）；"
            "operation 手术类医嘱 / discharge 出院类医嘱（仅 order_execution）"
        ),
    )

    @model_validator(mode="after")
    def _check_role_matches_kind(self) -> "StructuredQuery":
        """入参契约内的组合校验：kind 与 role 不搭配直接判不合规。

        不搭配的入参说明调用方（或模型）理解错了这个工具的用法，放行等于把错误
        藏进一次「查不到」，所以在进入 run 之前就拒掉。
        """
        allowed = ORDER_ROLES if self.kind == "order_execution" else SOURCE_ROLES
        if self.role not in allowed:
            raise ValueError(
                f"kind={self.kind} 不接受 role={self.role}；可选 role：{'、'.join(allowed)}"
            )
        return self


@dataclass
class _Selection:
    """选表结果。"""

    table: Optional[StructuredTable] = None
    notes: list[str] = field(default_factory=list)
    #: 因口径不同被排除的来源（首页口径护栏：清单不是首页导出表）。
    excluded: list[StructuredTable] = field(default_factory=list)


class StructuredSourceTool(BaseTool):
    """查结构化来源，产出带行号的字段候选。"""

    name = "structured_source"
    description = (
        "查结构化来源（住院登记 / 出院诊断 / 手术操作 / 医嘱执行），产出首页字段候选值；"
        "查不到落 absent，查询出错落 failed。"
    )
    args_schema = StructuredQuery

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        query = StructuredQuery.model_validate(args.model_dump() if isinstance(args, BaseModel) else args)
        spec = SOURCE_SPECS[query.kind]

        selection = self._select(case, spec)
        table = selection.table
        if table is None:
            # 本包里没有这类来源：来源中确无，不是失败。
            reason = f"本次病历包不含{spec.title}来源"
            if selection.excluded:
                # 只剩被护栏排除的清单来源：说清「不是没有，是口径不同不采用」。
                names = "、".join(excluded.name for excluded in selection.excluded)
                reason = (
                    f"本次病历包不含{spec.title}来源"
                    f"（已排除医保结算清单来源「{names}」："
                    "清单口径与病案首页口径不同，不得用于回填首页字段）"
                )
            return ToolResult.absent(
                reason=reason,
                kind=spec.kind,
                source=spec.title,
                notes=list(selection.notes),
            )

        if not table.rows:
            # 「列存在但整列为空」与「压根没有这类来源」是两回事，前者是查过了确无，
            # 后者也是确无但路径不同；理由写清楚，编码员才知道下一步做什么。
            empty_columns = [
                column
                for column in spec.identity_columns
                if column in (table.empty_columns or [])
            ]
            if empty_columns:
                reason = (
                    f"{spec.title}来源中{'、'.join(empty_columns)}栏存在但整列为空（来源中确无）"
                )
            else:
                reason = f"{spec.title}来源查不到记录"
            return ToolResult.absent(
                reason=reason,
                kind=spec.kind,
                source=spec.title,
                table=table.name,
            )

        try:
            if spec.kind == "registration":
                candidates = self._registration(table, query.role)
            elif spec.kind == "diagnosis":
                candidates = self._diagnosis(table, query.role)
            elif spec.kind == "operation":
                candidates = self._operation(table, query.role)
            else:
                candidates = self._order_execution(table, query.role)
        except ExtractionError:
            raise
        except Exception as err:  # 查询异常 → failed，不静默当成「查不到」
            raise ExtractionError(
                ErrorCode.TOOL_FAILED,
                f"{spec.title}来源查询异常",
                tool=self.name,
                kind=spec.kind,
                table=table.name,
                exception=type(err).__name__,
                detail=str(err),
            ) from err

        status = FieldStatus.FILLED if candidates else FieldStatus.ABSENT
        metadata: dict[str, Any] = {
            "analysis_status": status.value,
            "kind": spec.kind,
            "source": spec.title,
            "table": table.name,
            "row_count": len(table.rows),
        }
        if selection.notes:
            metadata["notes"] = list(selection.notes)
        if status is FieldStatus.ABSENT:
            # 「列存在但整列为空」与「压根没有这类来源」是两回事，前者是查过了确无，
            # 后者也是确无但路径不同；理由写清楚，编码员才知道下一步做什么。
            empty_columns = [
                column
                for column in spec.identity_columns
                if column in (table.empty_columns or [])
            ]
            if empty_columns:
                metadata["reason"] = (
                    f"{spec.title}来源中{'、'.join(empty_columns)}栏存在但整列为空（来源中确无）"
                )
            else:
                metadata["reason"] = f"{spec.title}来源中无 role={query.role} 的可用记录"
        return ToolResult(candidates, metadata)

    # —— 选表 ——

    def select_table(self, case: CasePackage, kind: str) -> Optional[StructuredTable]:
        """公开选表入口：跨字段工具复用**同一套**选表口径。

        返回值三态：

        - 拿到表 → 返回该表（调用方自己读行、自己算字段）；
        - 本包里没有这类来源 → 返回 ``None``（来源中确无，不是失败）；
        - 来源在但读不动（整源失败 / 字段改名）→ 抛 ``ExtractionError``，
          **原错误码原样透出**（调用方据此把该栏落 failed）。

        为什么开放这个入口：跨字段工具（如主要手术的选择与排序）既要读表里的
        「手术日期 / 主要标识」这类列，又要与取材工具走同一套认表口径。
        另起一条认表路径，两处对「哪张表是手术操作表」的理解迟早分叉。
        """
        spec = SOURCE_SPECS[kind]
        selection = self._select(case, spec)
        return selection.table

    def _select(self, case: CasePackage, spec: SourceSpec) -> _Selection:
        """选出承载本类来源的表。

        认表三档（专属表 → 承载表 → 共享表）；表已整源失败或缺必备列时**抛错**，
        由编排层把该字段落 failed —— 失败永远看得见，不被「查不到」盖住。

        **医保结算清单不是首页来源**（口径护栏）：清单的主诊断依据住院诊疗过程，
        首页主诊断依据病情最复杂/资源消耗最多，两者可以不同（依据
        ``domain/dictionaries/医保结算清单字段规范.md §4``）。因此认表时先把
        结算清单来源剔出去 —— 否则清单里的主诊断会被当成首页主诊断填进去，
        这一栏在首页上看不出异常，要到 DRG 入组或质控复核才炸。
        """
        named: list[StructuredTable] = []
        carried: list[StructuredTable] = []
        shared: list[StructuredTable] = []
        excluded: list[StructuredTable] = []
        for table in case.tables:
            if is_settlement_list_source(table.name):
                excluded.append(table)
                continue
            if any(preferred in table.name for preferred in spec.preferred_names):
                named.append(table)
            elif any(column in table.columns for column in spec.identity_columns):
                carried.append(table)
            elif any(marker in table.name for marker in spec.shared_names):
                shared.append(table)

        matched = named + carried + shared
        notes: list[str] = []
        for excluded_table in excluded:
            # 被护栏排除的来源照样留痕：编码员要看得见「包里有清单，但清单没进首页」。
            notes.append(
                f"已排除医保结算清单来源「{excluded_table.name}」："
                "清单口径与病案首页口径不同（清单依据住院诊疗过程，首页依据病情最复杂/资源消耗最多）"
            )
        if not matched:
            return _Selection(notes=notes, excluded=excluded)

        failed_tables = [table for table in matched if table.status != "filled"]
        usable = [table for table in matched if table.status == "filled" and not self._missing(table, spec)]

        if usable:
            table = usable[0]
            for other in failed_tables:
                # 同一来源还有一张失败的表：能出值就出值，但失败照样留痕。
                notes.append(f"同源表「{other.name}」整源失败：{self._source_failure_text(case, other)}")
            return _Selection(table=table, notes=notes, excluded=excluded)

        if failed_tables:
            broken = failed_tables[0]
            raise ExtractionError(
                self._source_error_code(case, broken),
                f"{spec.title}来源整源失败：{self._source_failure_text(case, broken)}",
                tool=self.name,
                kind=spec.kind,
                table=broken.name,
                missing=list(broken.missing_columns),
            )

        # 表在、列缺：字段改名。整源 failed，不从残缺来源推断任何值。
        broken = matched[0]
        missing = self._missing(broken, spec)
        raise ExtractionError(
            ErrorCode.COLUMN_MISSING,
            f"{spec.title}来源缺列：{'、'.join(missing)}；不从残缺来源推断任何值",
            tool=self.name,
            kind=spec.kind,
            table=broken.name,
            missing=missing,
        )

    @staticmethod
    def _missing(table: StructuredTable, spec: SourceSpec) -> list[str]:
        """表缺哪些必备列（保序、去重）。"""
        present = {str(column).strip() for column in table.columns}
        missing: list[str] = []
        for column in spec.required_columns:
            name = str(column).strip()
            if name not in present and name not in missing:
                missing.append(name)
        return missing

    def _source_failure_text(self, case: CasePackage, table: StructuredTable) -> str:
        """取该来源失败的原因（优先用适配层登记的结果）。"""
        for result in case.source_results:
            if result.source_name == table.name and result.failed:
                return f"[{result.error_code}] {result.message}"
        if table.notes:
            return "；".join(table.notes)
        return "适配层未登记失败原因"

    @staticmethod
    def _source_error_code(case: CasePackage, table: StructuredTable) -> ErrorCode:
        """沿用适配层登记的原错误码，不把编码错 / 超时之类统一改成缺列。"""
        for result in case.source_results:
            if result.source_name == table.name and result.failed and result.error_code:
                try:
                    return ErrorCode(result.error_code)
                except ValueError:
                    return ErrorCode.TOOL_FAILED
        return ErrorCode.COLUMN_MISSING

    # —— 各子查询 ——

    def _registration(self, table: StructuredTable, role: str) -> list:
        """住院登记：一行住院登记 → 住院号 / 病案号 / 入出院时间 / 科别 / 性别 / 年龄。"""
        candidates = []
        for index, row in enumerate(table.rows):
            for field_name, column, basis in REGISTRATION_FIELDS:
                if column not in table.columns:
                    continue
                value = _cell_text(row.get(column))
                if not value:
                    continue
                candidates.append(
                    self.build_candidate(
                        field_name,
                        value,
                        evidence=self._row_evidence(table, index, row, column),
                        basis=basis,
                        confidence=0.95,
                        note=f"取自{spec_title(table)}「{column}」列",
                    )
                )
            break  # 住院登记取第一行即可，多行视为重复登记
        return candidates

    def _diagnosis(self, table: StructuredTable, role: str) -> list:
        """出院诊断：按诊断类型分主要诊断 / 其他诊断。"""
        candidates = []
        for index, row in enumerate(table.rows):
            diag_type = _cell_text(row.get("诊断类型"))
            name = _cell_text(row.get("诊断名称"))
            if not name:
                continue
            if role == "primary" and diag_type != "主要诊断":
                continue
            if role == "other" and diag_type != "其他诊断":
                continue
            field_name = "主要诊断" if diag_type == "主要诊断" else "其他诊断"
            code = _cell_text(row.get("诊断代码"))
            value = f"{name}（{code}）" if code else name
            basis = PRIMARY_DIAGNOSIS_BASIS if field_name == "主要诊断" else DIAGNOSIS_BASIS
            basis_kind = "经验推断" if field_name == "主要诊断" else "明文"
            admission = _cell_text(row.get("入院病情"))
            note_parts = [f"诊断类型={diag_type}"] if diag_type else []
            if admission:
                note_parts.append(f"入院病情={admission}")
            candidates.append(
                self.build_candidate(
                    field_name,
                    value,
                    evidence=self._row_evidence(table, index, row, "诊断名称"),
                    basis=basis,
                    basis_kind=basis_kind,
                    confidence=0.9,
                    note="；".join(note_parts),
                )
            )
        return candidates

    def _operation(self, table: StructuredTable, role: str) -> list:
        """手术操作：按主要标识分主要手术 / 其他手术。"""
        candidates = []
        for index, row in enumerate(table.rows):
            name = _cell_text(row.get("手术名称"))
            if not name:
                continue
            is_primary = _is_primary_flag(row.get("主要标识"))
            if role == "primary" and not is_primary:
                continue
            if role == "other" and is_primary:
                continue
            code = _cell_text(row.get("手术代码"))
            value = f"{name}（{code}）" if code else name
            note_parts = []
            for column in ("手术日期", "麻醉方式"):
                text = _cell_text(row.get(column))
                if text:
                    note_parts.append(f"{column}={text}")
            candidates.append(
                self.build_candidate(
                    "主要手术" if is_primary else "其他手术",
                    value,
                    evidence=self._row_evidence(table, index, row, "手术名称"),
                    basis=OPERATION_BASIS,
                    confidence=0.9,
                    note="；".join(note_parts),
                )
            )
        return candidates

    def _order_execution(self, table: StructuredTable, role: str) -> list:
        """医嘱执行：手术类医嘱 → 手术及操作；出院类医嘱 → 离院方式。"""
        candidates = []
        for index, row in enumerate(table.rows):
            status = _cell_text(row.get("执行状态"))
            if status and status in ORDER_EXECUTION_DEAD_STATES:
                continue  # 未执行 / 已作废的医嘱不是已发生的诊疗行为
            if role == "operation":
                candidate = self._order_operation_candidate(table, index, row, status)
            else:
                candidate = self._order_discharge_candidate(table, index, row, status)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _order_operation_candidate(
        self,
        table: StructuredTable,
        index: int,
        row: dict,
        status: str,
    ):
        """手术类医嘱执行记录 → 主要手术 / 其他手术候选。"""
        name = _cell_text(row.get("手术名称"))
        order_text = _cell_text(row.get("医嘱内容"))
        category = _cell_text(row.get("医嘱类别"))
        source_column = "手术名称"
        if not name:
            if not (("手术" in category) or ("手术" in order_text)):
                return None
            name = order_text
            source_column = "医嘱内容"
        if not name:
            return None
        code = _cell_text(row.get("手术代码"))
        value = f"{name}（{code}）" if code else name
        note_parts = [f"医嘱类别={category}"] if category else []
        for column in ("手术日期", "执行时间", "麻醉方式"):
            text = _cell_text(row.get(column))
            if text:
                note_parts.append(f"{column}={text}")
        if status:
            note_parts.append(f"执行状态={status}")
        return self.build_candidate(
            "主要手术" if _is_primary_flag(row.get("主要标识")) else "其他手术",
            value,
            evidence=self._row_evidence(table, index, row, source_column),
            basis=ORDER_OPERATION_BASIS,
            confidence=0.9,
            note="；".join(note_parts),
        )

    def _order_discharge_candidate(
        self,
        table: StructuredTable,
        index: int,
        row: dict,
        status: str,
    ):
        """出院类医嘱执行记录 → 离院方式候选（文本值）。"""
        order_text = _cell_text(row.get("医嘱内容"))
        if not order_text:
            return None
        for keyword in ORDER_DISCHARGE_KEYWORDS:
            if keyword not in order_text:
                continue
            note_parts = [f"取自出院类医嘱执行记录：{order_text}"]
            if status:
                note_parts.append(f"执行状态={status}")
            return self.build_candidate(
                "离院方式",
                keyword,
                evidence=self._row_evidence(table, index, row, "医嘱内容"),
                basis=ORDER_DISCHARGE_BASIS,
                basis_kind="经验推断",
                confidence=0.8,
                note="；".join(note_parts),
            )
        return None

    # —— 内部工具 ——

    def _row_evidence(
        self,
        table: StructuredTable,
        index: int,
        row: dict,
        column: str,
    ) -> Optional[Evidence]:
        """结构化行的出处锚点：表名 + 行号 + 单元格内的字符区间。"""
        return row_evidence(table, index, row, column)


def _cell_text(value: Any) -> str:
    """单元格取值转文本（统一口径见 ``models.cell_text``）。"""
    return cell_text(value)


def row_evidence(
    table: StructuredTable,
    index: int,
    row: dict,
    column: str,
) -> Optional[Evidence]:
    """结构化行的出处锚点：表名 + 行号 + 单元格内的字符区间。

    公开给跨字段工具复用（同一行、同一格的锚点只认这一处口径）。
    """
    meta = row.get("__meta__") or {}
    value = _cell_text(row.get(column))
    return Evidence(
        doc_type=str(meta.get("table_name") or table.name),
        doc_id=str(meta.get("doc_id") or table.doc_id),
        line_no=int(meta.get("row_no") or (index + 1)),
        char_start=0,
        char_end=len(value),
        quote=value,
    )


def _is_primary_flag(value: Any) -> bool:
    """主要标识：1 / 是 / 主 / Y 视为主要项。"""
    return _cell_text(value) in {"1", "是", "主", "Y", "y", "True", "true"}


def spec_title(table: StructuredTable) -> str:
    """来源表名（用于候选值备注）。"""
    return table.name
