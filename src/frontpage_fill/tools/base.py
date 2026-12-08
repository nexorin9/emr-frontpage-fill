"""取材工具的公共契约。

三件事在这里定死，后面的取材工具都不必各自解释一遍：

1. **入参契约**：每个工具用 pydantic ``args_schema`` 声明自己吃什么参数。
   模型（或确定性规划器）只按契约给参；不符合契约的入参在**调用前**被拒，
   不进 ``run``，也不静默改参。
2. **统一出参**：``(Payload, Metadata)`` —— ``ToolResult`` 是具名元组，
   ``payload`` 是本工具产出的字段候选，``metadata`` 里带 ``analysis_status``。
3. **三态**：``filled``（取到值）/ ``absent``（来源中确无）/ ``failed``（取材失败）。
   三态定义在 ``models.FieldStatus``，``failed`` 与 ``absent`` 不可互换。

出参契约由 ``BaseTool.invoke`` 统一校验：形状或三态不合规就抛
``ExtractionError``（``E2005``），由编排层把该字段落 failed —— 而不是把一次
可见的故障改写成「来源中确无」。

对应参考实现里「工具统一出参 + 三态 analysis_status」的形状（源产品侧见
``github_ref/MedRAX/medrax/tools/classification.py:92-129``、``grounding.py:135-195``）；
本轮把三态从工具级下沉到字段级 —— 源词汇（``completed`` /
``completed_no_finding`` / ``failed``）到本轮词汇（``filled`` / ``absent`` /
``failed``）的映射表与差异说明落在 ``frontpage_fill.source_tristate`` 与
``docs/integration/tristate-mapping.md``，由 ``tests/test_tristate_equivalence.py``
逐项对照守住。
"""

from __future__ import annotations

import abc
from typing import Any, NamedTuple, Optional, Union

from pydantic import BaseModel, ConfigDict, ValidationError

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Evidence, FieldCandidate, FieldStatus
from ..source_tristate import translate_source_output


class ToolArgs(BaseModel):
    """取材工具入参契约的公共基类。

    ``extra="forbid"``：契约外的参数直接判不合规，不静默丢弃。模型多给一个
    参数通常意味着它理解错了这个工具的 schema，丢掉等于把错误藏起来。
    """

    model_config = ConfigDict(extra="forbid")


class ToolResult(NamedTuple):
    """工具统一出参：``(Payload, Metadata)``。

    具名元组，因此 ``payload, metadata = result`` 这种解包写法成立，
    同时保留 ``result.payload`` / ``result.metadata`` 的可读写法。
    """

    payload: list[FieldCandidate]
    metadata: dict[str, Any]

    @property
    def analysis_status(self) -> FieldStatus:
        """三态：取到值 / 来源中确无 / 取材失败。

        未声明或声明了非法值都算出参违约，由 ``BaseTool.check_result`` 拦住。
        """
        raw = self.metadata.get("analysis_status")
        if raw is None:
            raise ValueError("出参未声明 analysis_status（filled / absent / failed 三选一）")
        try:
            return FieldStatus(raw)
        except ValueError:
            raise ValueError(
                f"未知的 analysis_status：{raw!r}（只允许 filled / absent / failed）"
            ) from None

    @classmethod
    def filled(cls, payload: list[FieldCandidate], **metadata: Any) -> "ToolResult":
        """取到值。"""
        return cls(list(payload), {**metadata, "analysis_status": FieldStatus.FILLED.value})

    @classmethod
    def absent(cls, reason: str, **metadata: Any) -> "ToolResult":
        """来源中确无 —— 必须说明「确无」的理由，否则不许落这一态。"""
        return cls([], {**metadata, "analysis_status": FieldStatus.ABSENT.value, "reason": reason})

    @classmethod
    def failed(cls, error_code: str, reason: str, **metadata: Any) -> "ToolResult":
        """取材失败 —— 必须带错误码，失败永远看得见。"""
        return cls(
            [],
            {
                **metadata,
                "analysis_status": FieldStatus.FAILED.value,
                "error_code": error_code,
                "reason": reason,
            },
        )

    @classmethod
    def from_source_output(
        cls,
        payload: list[FieldCandidate],
        metadata: dict[str, Any],
        *,
        tool_name: str = "",
    ) -> "ToolResult":
        """把**源产品形态**的出参（``analysis_status`` 用源词汇）翻成本轮形态。

        这是「源产品三态 → 本轮字段三态」映射表的落地点（映射表与差异说明见
        ``frontpage_fill.source_tristate`` 与 ``docs/integration/tristate-mapping.md``）：
        源侧那套 ``completed`` / ``completed_no_finding`` / ``failed`` 词表到此为止，
        编排、界面、审计、提交体只认本轮三态。

        翻的时候补齐本轮的必备信息：源侧 ``failed`` 只带一句 ``error_details``，
        本轮必须带**错误码**；源侧 ``completed_no_finding`` 不带理由，本轮
        ``absent`` 必须带 ``reason``。源侧元数据整体留在 ``source_metadata`` 里，
        事后查得到「这一栏是按哪个源状态翻过来的」。
        """
        status, translated = translate_source_output(payload, metadata, tool_name=tool_name)
        if status is FieldStatus.FILLED:
            return cls.filled(list(payload), **translated)
        reason = str(translated.pop("reason", "") or "")
        if status is FieldStatus.ABSENT:
            return cls.absent(reason, **translated)
        error_code = str(translated.pop("error_code", "") or "")
        return cls.failed(error_code, reason, **translated)


class BaseTool(abc.ABC):
    """取材工具基类。

    子类必须给出 ``name`` / ``description`` / ``args_schema`` 并实现 ``run``。
    调用方走 ``invoke``（校验入参 → 执行 → 校验出参三态），不直接调 ``run``。
    """

    name: str = ""
    description: str = ""
    args_schema: type[BaseModel] = BaseModel

    @abc.abstractmethod
    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        """执行一次取材，返回 ``(Payload, Metadata)``。"""

    # —— 契约校验 ——

    def invoke(
        self,
        args: Union[dict[str, Any], BaseModel],
        case: CasePackage,
    ) -> ToolResult:
        """按契约校验入参 → 执行 → 校验出参三态。

        入参不合规抛 ``E2004``，出参违约抛 ``E2005``，两者都在工具真正跑之前
        或跑完之后立刻显式暴露，不靠调用方自觉。
        """
        validated = self.validate_args(args)
        result = self.run(validated, case)
        return self.check_result(result)

    def validate_args(self, args: Union[dict[str, Any], BaseModel]) -> BaseModel:
        """按 ``args_schema`` 校验入参。"""
        schema = self.args_schema
        payload = args.model_dump() if isinstance(args, BaseModel) else dict(args or {})
        try:
            return schema.model_validate(payload)
        except ValidationError as err:
            raise ExtractionError(
                ErrorCode.TOOL_ARGS_INVALID,
                "入参不符合工具契约",
                tool=self.name,
                schema=getattr(schema, "__name__", str(schema)),
                errors=_format_validation_error(err),
            ) from None

    def check_result(self, result: Any) -> ToolResult:
        """校验出参形状与三态语义。"""
        if not isinstance(result, ToolResult):
            raise ExtractionError(
                ErrorCode.TOOL_CONTRACT_VIOLATION,
                "工具出参不是统一形状 (Payload, Metadata)",
                tool=self.name,
                got=type(result).__name__,
            )
        try:
            status = result.analysis_status
        except ValueError as err:
            raise ExtractionError(
                ErrorCode.TOOL_CONTRACT_VIOLATION,
                str(err),
                tool=self.name,
            ) from None

        if status is FieldStatus.FAILED and not str(result.metadata.get("error_code") or "").strip():
            raise ExtractionError(
                ErrorCode.TOOL_CONTRACT_VIOLATION,
                "failed 出参必须带 error_code",
                tool=self.name,
            )
        if status is FieldStatus.ABSENT and not str(result.metadata.get("reason") or "").strip():
            raise ExtractionError(
                ErrorCode.TOOL_CONTRACT_VIOLATION,
                "absent 出参必须带 reason（来源中确无的理由）",
                tool=self.name,
            )
        return result

    # —— 构造辅助 ——

    def build_candidate(
        self,
        field_name: str,
        value: Optional[str],
        *,
        status: FieldStatus = FieldStatus.FILLED,
        evidence: Optional[Evidence] = None,
        basis: str = "",
        basis_kind: str = "明文",
        confidence: float = 0.0,
        note: str = "",
    ) -> FieldCandidate:
        """构造字段候选，统一带上来源工具名。"""
        return FieldCandidate(
            field_name=field_name,
            value=value,
            status=status,
            evidence=evidence,
            basis=basis,
            basis_kind=basis_kind,
            confidence=confidence,
            source_tool=self.name,
            note=note,
        )

    def declaration(self) -> dict[str, Any]:
        """工具的对外契约声明（名字键 + 描述 + 入参 JSON Schema）。"""
        schema = self.args_schema
        return {
            "name": self.name,
            "description": self.description,
            "parameters": schema.model_json_schema() if schema is not None else None,
        }


def _format_validation_error(err: ValidationError) -> list[str]:
    """把 pydantic 校验错误压成紧凑的一行行说明，便于写进错误上下文。"""
    lines = []
    for item in err.errors():
        loc = ".".join(str(part) for part in item.get("loc", ())) or "(根)"
        lines.append(f"{loc}: {item.get('msg', '')}")
    return lines
