"""注册表与工具契约的用例。

锁住四条不变量：

1. **登记不实例化**：注册 100 个工具，一个都不构造（惰性）。
2. **按名派发**：名字键命中正确的工具，实例缓存复用。
3. **白名单裁剪**：裁掉的工具既不可见也不可调用，且**显式报错**。
4. **三态出参契约**：入参不合规 → ``E2004`` 且不进 ``run``；
   出参形状或三态违约 → ``E2005``。
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, Field

from frontpage_fill.agent.registry import ToolRegistry, build_default_registry
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import CasePackage, FieldStatus
from frontpage_fill.tools.base import BaseTool, ToolArgs, ToolResult


class SampleArgs(ToolArgs):
    """测试用入参契约。"""

    keyword: str = Field(..., description="要查的关键词")
    limit: int = Field(10, description="最多取几条")


class SampleTool(BaseTool):
    """测试用工具：记录自己被调用过几次。"""

    name = "sample"
    description = "样例取材工具"
    args_schema = SampleArgs

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        self.calls.append(args.model_dump())
        return ToolResult.filled([], keyword=args.keyword)


class OtherTool(SampleTool):
    name = "other"
    description = "另一个样例取材工具"


class BrokenShapeTool(BaseTool):
    """出参形状不是 (Payload, Metadata) 的工具。"""

    name = "broken_shape"
    description = "出参形状违约的工具"
    args_schema = SampleArgs

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        return {"payload": [], "metadata": {}}  # type: ignore[return-value]


class MissingStatusTool(BaseTool):
    """出参不声明三态的工具。"""

    name = "missing_status"
    description = "出参未声明 analysis_status"
    args_schema = SampleArgs

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        return ToolResult([], {"reason": "忘了声明三态"})


class FailedWithoutCodeTool(BaseTool):
    """failed 出参不带错误码的工具。"""

    name = "failed_without_code"
    description = "failed 出参缺 error_code"
    args_schema = SampleArgs

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        return ToolResult([], {"analysis_status": FieldStatus.FAILED.value, "reason": "查询超时"})


class AbsentWithoutReasonTool(BaseTool):
    """absent 出参不带理由的工具。"""

    name = "absent_without_reason"
    description = "absent 出参缺 reason"
    args_schema = SampleArgs

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        return ToolResult([], {"analysis_status": FieldStatus.ABSENT.value})


# —— 惰性 ——


def test_register_does_not_instantiate_any_tool():
    """登记 100 次不实例化任何工具（惰性断言）。"""
    registry = ToolRegistry()
    built: list[str] = []

    def make_factory(index: int):
        def factory() -> SampleTool:
            built.append(f"tool-{index}")
            return SampleTool()

        return factory

    for index in range(100):
        registry.register(f"tool-{index}", make_factory(index))

    assert registry.factory_count == 100
    assert registry.instantiated_count == 0
    assert built == [], "登记阶段不得构造工具"


def test_get_instantiates_lazily_and_caches_instance():
    """第一次取用才构造；之后复用同一实例。"""
    registry = ToolRegistry()
    registry.register("sample", SampleTool)

    assert registry.instantiated_count == 0
    tool = registry.get("sample")
    assert isinstance(tool, SampleTool)
    assert registry.instantiated_count == 1
    assert registry.get("sample") is tool
    assert registry.instantiated_count == 1


# —— 按名派发 ——


def test_dispatch_by_name_hits_the_right_tool():
    """名字键命中正确的工具，两个工具互不串台。"""
    registry = ToolRegistry()
    registry.register("sample", SampleTool)
    registry.register("other", OtherTool)

    assert registry.get("sample").name == "sample"
    assert registry.get("other").name == "other"
    assert registry.get("sample") is not registry.get("other")


def test_unknown_tool_name_raises_explicit_error():
    """未知工具名显式报错，不静默吞掉。"""
    registry = ToolRegistry()
    registry.register("sample", SampleTool)

    with pytest.raises(ExtractionError) as excinfo:
        registry.get("nonexistent")
    err = excinfo.value
    assert err.code is ErrorCode.TOOL_UNKNOWN
    assert err.context["tool"] == "nonexistent"
    assert "sample" in err.context["known"]


# —— 白名单裁剪 ——


def test_whitelist_hides_trimmed_tool_and_blocks_call():
    """白名单裁掉的工具既不可见也不可调用，且调用时显式报错。"""
    registry = ToolRegistry()
    registry.register("sample", SampleTool)
    registry.register("other", OtherTool)
    registry.restrict(["sample"])

    assert registry.visible_names() == ["sample"]
    assert registry.is_visible("sample") is True
    assert registry.is_visible("other") is False
    assert "other" not in registry
    assert len(registry) == 1

    with pytest.raises(ExtractionError) as excinfo:
        registry.get("other")
    err = excinfo.value
    assert err.code is ErrorCode.TOOL_NOT_WHITELISTED
    assert err.context["tool"] == "other"
    assert err.context["visible"] == ["sample"]


def test_restrict_with_unregistered_name_raises_instead_of_skipping():
    """白名单含未登记的名字时显式报错，不静默跳过。"""
    registry = ToolRegistry()
    registry.register("sample", SampleTool)

    with pytest.raises(ExtractionError) as excinfo:
        registry.restrict(["sample", "typo_tool"])
    assert excinfo.value.code is ErrorCode.TOOL_UNKNOWN
    assert excinfo.value.context["unknown"] == ["typo_tool"]


def test_clear_restriction_makes_all_tools_visible_again():
    """取消白名单后全部工具重新可见可调用。"""
    registry = ToolRegistry()
    registry.register("sample", SampleTool)
    registry.register("other", OtherTool)
    registry.restrict(["sample"])
    registry.clear_restriction()

    assert sorted(registry.visible_names()) == ["other", "sample"]
    assert isinstance(registry.get("other"), OtherTool)


# —— 契约声明 ——


def test_declarations_list_visible_tools_without_instantiating():
    """契约声明不实例化工具，且只含可见工具。"""
    registry = ToolRegistry()
    registry.register("sample", SampleTool)
    registry.register("other", OtherTool)
    registry.restrict(["sample"])

    declarations = registry.declarations()
    assert [d["name"] for d in declarations] == ["sample"]
    assert declarations[0]["description"] == "样例取材工具"
    assert declarations[0]["parameters"]["properties"]["keyword"]["type"] == "string"
    assert registry.instantiated_count == 0


def test_default_registry_registers_ten_tools_lazily():
    """默认注册表登记结构化来源、文书抽取、ICD 字典映射、口径护栏、跨来源一致性、
    主要诊断候选、主要手术排序、其他诊断排序、入院病情标志与出处锚定十个工具，仍是惰性的。"""
    registry = build_default_registry()
    assert registry.factory_count == 10
    assert registry.instantiated_count == 0
    assert sorted(registry.visible_names()) == [
        "admission_condition",
        "consistency",
        "doc_extract",
        "evidence_anchor",
        "guardrail",
        "icd_mapping",
        "main_operation",
        "other_diagnosis_order",
        "primary_diagnosis",
        "structured_source",
    ]


# —— 入参契约 ——


def test_invalid_args_are_rejected_before_run_is_called():
    """入参不合规 → E2004，且工具的 run 根本没被调用。"""
    tool = SampleTool()
    case = CasePackage()

    with pytest.raises(ExtractionError) as excinfo:
        tool.invoke({"wrong_param": "值"}, case)

    err = excinfo.value
    assert err.code is ErrorCode.TOOL_ARGS_INVALID
    assert err.context["tool"] == "sample"
    assert tool.calls == [], "入参不合规时不得进入 run"


def test_extra_args_are_rejected_rather_than_silently_dropped():
    """契约外的参数判不合规，不静默丢弃。"""
    tool = SampleTool()
    with pytest.raises(ExtractionError) as excinfo:
        tool.invoke({"keyword": "急性阑尾炎", "unexpected": 1}, CasePackage())
    assert excinfo.value.code is ErrorCode.TOOL_ARGS_INVALID


def test_valid_args_pass_through_invoke():
    """合法入参走 invoke 后拿到工具声明的三态。"""
    tool = SampleTool()
    result = tool.invoke({"keyword": "急性阑尾炎"}, CasePackage())

    assert isinstance(result, ToolResult)
    assert result.analysis_status is FieldStatus.FILLED
    assert tool.calls == [{"keyword": "急性阑尾炎", "limit": 10}]


# —— 出参三态契约 ——


def test_tool_result_is_a_tuple_of_payload_and_metadata():
    """统一出参就是 (Payload, Metadata)，可解包。"""
    payload, metadata = ToolResult.filled([], kind="sample")
    assert payload == []
    assert metadata["analysis_status"] == FieldStatus.FILLED.value
    assert metadata["kind"] == "sample"


def test_absent_result_must_carry_reason():
    """absent 出参缺 reason → E2005。"""
    with pytest.raises(ExtractionError) as excinfo:
        AbsentWithoutReasonTool().invoke({"keyword": "x"}, CasePackage())
    assert excinfo.value.code is ErrorCode.TOOL_CONTRACT_VIOLATION


def test_failed_result_must_carry_error_code():
    """failed 出参缺 error_code → E2005（失败必须看得见）。"""
    with pytest.raises(ExtractionError) as excinfo:
        FailedWithoutCodeTool().invoke({"keyword": "x"}, CasePackage())
    assert excinfo.value.code is ErrorCode.TOOL_CONTRACT_VIOLATION


def test_missing_analysis_status_is_a_contract_violation():
    """出参未声明三态 → E2005，不默默按 payload 猜。"""
    with pytest.raises(ExtractionError) as excinfo:
        MissingStatusTool().invoke({"keyword": "x"}, CasePackage())
    assert excinfo.value.code is ErrorCode.TOOL_CONTRACT_VIOLATION


def test_broken_result_shape_is_a_contract_violation():
    """出参不是 (Payload, Metadata) → E2005。"""
    with pytest.raises(ExtractionError) as excinfo:
        BrokenShapeTool().invoke({"keyword": "x"}, CasePackage())
    assert excinfo.value.code is ErrorCode.TOOL_CONTRACT_VIOLATION


def test_failed_and_absent_constructors_keep_their_semantics():
    """failed 与 absent 在出参构造处就分开，带各自的必备信息。"""
    failed = ToolResult.failed("E2002", "报告接口超时")
    absent = ToolResult.absent("来源中确无该文书")

    assert failed.analysis_status is FieldStatus.FAILED
    assert failed.metadata["error_code"] == "E2002"
    assert absent.analysis_status is FieldStatus.ABSENT
    assert absent.metadata["reason"] == "来源中确无该文书"
    assert failed.payload == [] and absent.payload == []
