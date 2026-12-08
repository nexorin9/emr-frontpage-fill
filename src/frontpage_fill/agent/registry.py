"""工具注册表：名字键 → 零参惰性工厂 + 白名单裁剪。

沿用参考实现里「all_tools 名字键字典 + tools_to_use 白名单」的形状
（源产品侧见 ``github_ref/MedRAX/main.py:50-70``）：注册只登记工厂，不实例化；
真正取用时才构造并缓存；白名单之外的工具既不可见也不可调用。

与源实现的差别有两处，都是往「不静默」的方向走的：

- 源实现的白名单循环对未登记的名字直接跳过；本注册表**显式报错**，
  免得配置写错时工具凭空少一个、编排却在后面报「未收敛」。
- 源实现的字典是模块级常量；本注册表把「登记」与「裁剪」拆成两个动作，
  编排层可以在同一进程里按单次任务的取材需要换白名单。

三态与入参契约不在这里管：那是 ``tools/base.py`` 的 ``BaseTool.invoke`` 的事。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

from ..errors import ErrorCode, ExtractionError
from ..tools.base import BaseTool


class ToolRegistry:
    """名字键工具注册表。"""

    def __init__(self, whitelist: Optional[Iterable[str]] = None) -> None:
        self._factories: dict[str, Callable[[], BaseTool]] = {}
        self._contracts: dict[str, dict[str, Any]] = {}
        self._instances: dict[str, BaseTool] = {}
        self._whitelist: Optional[set[str]] = None
        if whitelist is not None:
            self.restrict(whitelist)

    # —— 登记 ——

    def register(
        self,
        name: str,
        factory: Callable[[], BaseTool],
        *,
        args_schema: Optional[type] = None,
        description: Optional[str] = None,
    ) -> None:
        """登记工具工厂（**不实例化**）。

        ``args_schema`` / ``description`` 可显式给出；不给时从工厂的类属性上取
        （工具多以类本身作零参工厂），因此**声明契约不需要构造工具**。
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("工具名字键不能为空")
        if not callable(factory):
            raise TypeError(f"工具 {name} 的工厂不可调用：{factory!r}")

        schema = args_schema if args_schema is not None else getattr(factory, "args_schema", None)
        desc = description if description is not None else getattr(factory, "description", "")
        self._factories[name] = factory
        self._contracts[name] = {
            "description": desc or "",
            "args_schema": schema,
        }
        self._instances.pop(name, None)  # 换了工厂就丢掉旧实例

    def unregister(self, name: str) -> None:
        """注销工具（连同已缓存实例）。"""
        self._factories.pop(name, None)
        self._contracts.pop(name, None)
        self._instances.pop(name, None)
        if self._whitelist is not None:
            self._whitelist.discard(name)

    # —— 白名单裁剪 ——

    def restrict(self, names: Iterable[str]) -> None:
        """白名单裁剪：裁掉的工具既不可见也不可调用。

        白名单里出现未登记的名字会显式报错，不静默跳过 —— 否则拼错一个名字，
        少掉的那个工具要到编排阶段才以「未收敛」的形式暴露，排查成本高得多。
        因此 ``restrict`` 须在相关工具登记之后调用。
        """
        wanted = list(names)
        unknown = [name for name in wanted if name not in self._factories]
        if unknown:
            raise ExtractionError(
                ErrorCode.TOOL_UNKNOWN,
                "白名单含未登记的工具名",
                unknown=unknown,
                known=list(self._factories),
            )
        self._whitelist = set(wanted)

    def clear_restriction(self) -> None:
        """取消白名单，全部工具重新可见可调用。"""
        self._whitelist = None

    def visible_names(self) -> list[str]:
        """当前可见的工具名（已应用白名单）。"""
        if self._whitelist is None:
            return list(self._factories)
        return [name for name in self._factories if name in self._whitelist]

    def is_visible(self, name: str) -> bool:
        return name in self.visible_names()

    def is_whitelisted(self, name: str) -> bool:
        """是否在白名单里（未设白名单时视为全在）。"""
        return self._whitelist is None or name in self._whitelist

    # —— 取用 ——

    def get(self, name: str) -> BaseTool:
        """按名取工具：惰性实例化并缓存。"""
        if self._whitelist is not None and name not in self._whitelist:
            raise ExtractionError(
                ErrorCode.TOOL_NOT_WHITELISTED,
                "工具已被白名单裁剪，不可调用",
                tool=name,
                visible=self.visible_names(),
            )
        if name not in self._factories:
            raise ExtractionError(
                ErrorCode.TOOL_UNKNOWN,
                "未知工具名",
                tool=name,
                known=self.visible_names(),
            )
        if name not in self._instances:
            self._instances[name] = self._factories[name]()
        return self._instances[name]

    def declarations(self) -> list[dict[str, Any]]:
        """可见工具的契约声明（名字键 + 描述 + 入参 JSON Schema）。

        取自登记时记下的契约，**不实例化任何工具**。
        """
        declarations = []
        for name in self.visible_names():
            contract = self._contracts.get(name, {})
            schema = contract.get("args_schema")
            declarations.append(
                {
                    "name": name,
                    "description": contract.get("description", ""),
                    "parameters": schema.model_json_schema() if schema is not None else None,
                }
            )
        return declarations

    # —— 计数与判定 ——

    @property
    def instantiated_count(self) -> int:
        """已实例化工具数（惰性断言用）。"""
        return len(self._instances)

    @property
    def factory_count(self) -> int:
        """已登记工具数（登记不等于实例化）。"""
        return len(self._factories)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._factories and self.is_visible(name)

    def __len__(self) -> int:
        return len(self.visible_names())


def build_default_registry(whitelist: Optional[Iterable[str]] = None) -> ToolRegistry:
    """默认工具集：结构化来源 + 文书抽取 + ICD 字典映射 + 口径护栏 + 跨来源一致性比对
    + 主要诊断候选（模型给候选，人来定）+ 主要手术的选择与排序 + 其他诊断排序
    + 入院病情标志 + 出处锚定（随原文校验）。

    与参考实现里「模块级 all_tools 字典」同一形状，只是挪进了函数里 ——
    登记仍不实例化，真正取用时才构造。

    **主要诊断候选工具不进确定性规划器的默认取材计划**：它要调模型，而确定性
    规划器正是「模型不可达时」的取材来源。把它放进默认计划，等于让模型不可达
    时多跑一次注定失败的调用。模型接入后由规划器替换（节点与边不变），
    或由 ``cli.py primary-diagnosis`` 单独触发。

    **主要手术工具同理不进默认计划**，但理由略有不同：它只在来源定不了主手术时
    才需要模型（来源已标「主要标识」时是纯确定性判定），因此由
    ``cli.py main-operation`` 单独触发 —— 模型不可达时仍能给出确定性的候选与规则判定。

    **其他诊断排序工具（第十九条）不进默认计划**：它是给已取到的其他诊断**重排
    顺序**的工具，与取材（取到值）是两件事 —— 编排层取到的其他诊断是「一堆条目」，
    排序由 ``cli.py other-diagnosis`` 或界面单独触发，条目本身仍在默认计划里取。

    **入院病情标志工具不进默认计划**：它要逐条读入院情况叙述并调模型，
    与主要诊断候选同一理由 —— 确定性规划器正是「模型不可达时」的取材来源，
    把它放进默认计划等于让模型不可达时多跑一次注定失败的调用。

    **出处锚定工具不进默认计划**：它不是取材，是**核验** —— 给已取到的候选值
    建锚点并随原文校验。取材阶段每栏都会带上出处锚点，核验是取材之后的动作，
    放在默认计划里等于把同一个字段跑两遍。因此它注册在案（可按名派发、
    可进模型工具契约），但由界面「回跳原文」与 ``cli.py anchor`` 单独触发。
    """
    from ..tools.admission_condition import AdmissionConditionTool
    from ..tools.consistency import ConsistencyTool
    from ..tools.doc_extract import DocExtractTool
    from ..tools.evidence_anchor import EvidenceAnchorTool
    from ..tools.guardrail import GuardrailTool
    from ..tools.icd_mapping import IcdMappingTool
    from ..tools.main_operation import MainOperationTool
    from ..tools.other_diagnosis_order import OtherDiagnosisOrderTool
    from ..tools.primary_diagnosis import PrimaryDiagnosisTool
    from ..tools.structured_source import StructuredSourceTool

    registry = ToolRegistry()
    registry.register("structured_source", StructuredSourceTool)
    registry.register("doc_extract", DocExtractTool)
    registry.register("icd_mapping", IcdMappingTool)
    registry.register("guardrail", GuardrailTool)
    registry.register("consistency", ConsistencyTool)
    registry.register("primary_diagnosis", PrimaryDiagnosisTool)
    registry.register("main_operation", MainOperationTool)
    registry.register("other_diagnosis_order", OtherDiagnosisOrderTool)
    registry.register("admission_condition", AdmissionConditionTool)
    registry.register("evidence_anchor", EvidenceAnchorTool)
    if whitelist is not None:
        registry.restrict(whitelist)
    return registry
