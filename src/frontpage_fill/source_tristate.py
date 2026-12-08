"""源产品三态词汇 → 本轮字段三态：**映射表与对照口径**。

源产品的工具统一出参是 ``(Payload, Metadata)``，``Metadata`` 里带一个
``analysis_status``，取值**恰为三个**（``grep -rn analysis_status github_ref/``
覆盖 9 个工具，词表没有第四个值）：

=========================== =================================================
源产品 ``analysis_status``  代码证据
=========================== =================================================
``completed``               ``classification.py:120`` / ``grounding.py:182`` /
                            ``report_generation.py:198``
``completed_no_finding``    ``grounding.py:190``（模型没找到短语）/
                            ``grounding.py:226``（定位到短语但没有框）
``failed``                  ``classification.py:127`` / ``grounding.py:239`` /
                            ``report_generation.py:207``
=========================== =================================================

本轮把这套三态**下沉到字段级**（``models.FieldStatus``）：``filled``（取到值）/
``absent``（来源中确无）/ ``failed``（取材失败）。本模块是这次「领养」的
**唯一登记处**：映射表（``SOURCE_STATUS_TO_FIELD_STATUS``）在这里定死，
对照测试（``tests/test_tristate_equivalence.py``）在这里守。

**为什么值得单独立一张表**：源产品是**工具级**三态 —— 一次调用一个状态，
描述的是「这次调用怎么样」；本轮是**字段级**三态 —— 一栏一个终态，描述的是
「这一栏现在是什么状态」。两者的作用域、必备信息与合并规则都不同，详见
``docs/integration/tristate-mapping.md``。映射一旦错位，症状是隐蔽的：

- 把 ``completed_no_finding`` 映成 ``failed`` → 「本来就没有」的栏位变成
  阻塞项，编码员被迫重试一个根本没坏的来源；
- 把 ``failed`` 映成 ``absent`` → 一次可见的故障被改写成「来源中确无」，
  故障就此消失，没人知道该找信息科还是该回原文核对。

这两条正是本轮三态纪律（``tristate.py``）反复强调的红线，因此映射表由
对照测试逐项钉死，**映射表与实现不一致时测试必须失败**。
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from .errors import ErrorCode, ExtractionError
from .models import FieldStatus

# —— 源产品三态词汇 ——

#: 源产品 ``analysis_status`` 的三个取值（词表封闭，第四个值不存在）。
SOURCE_STATUS_COMPLETED = "completed"
SOURCE_STATUS_COMPLETED_NO_FINDING = "completed_no_finding"
SOURCE_STATUS_FAILED = "failed"

#: 源产品三态词汇表（本轮领养的全部词汇）。
SOURCE_STATUS_VALUES: tuple[str, ...] = (
    SOURCE_STATUS_COMPLETED,
    SOURCE_STATUS_COMPLETED_NO_FINDING,
    SOURCE_STATUS_FAILED,
)

#: 每个源词汇的代码证据（源产品主路径上的落点）。
SOURCE_STATUS_EVIDENCE: dict[str, tuple[str, ...]] = {
    SOURCE_STATUS_COMPLETED: (
        "github_ref/MedRAX/medrax/tools/classification.py:120",
        "github_ref/MedRAX/medrax/tools/grounding.py:182",
        "github_ref/MedRAX/medrax/tools/report_generation.py:198",
    ),
    SOURCE_STATUS_COMPLETED_NO_FINDING: (
        "github_ref/MedRAX/medrax/tools/grounding.py:190",
        "github_ref/MedRAX/medrax/tools/grounding.py:226",
    ),
    SOURCE_STATUS_FAILED: (
        "github_ref/MedRAX/medrax/tools/classification.py:127",
        "github_ref/MedRAX/medrax/tools/grounding.py:239",
        "github_ref/MedRAX/medrax/tools/report_generation.py:207",
    ),
}

#: **映射表**：源产品三态 → 本轮字段三态。
#:
#: - ``completed`` → ``filled``：源侧「调用成功并给出了结论」＝ 本轮「取到值」；
#: - ``completed_no_finding`` → ``absent``：源侧「调用成功但这个要素没有」＝
#:   本轮「来源中确无」（可按 ``-`` 提交并附说明，不是阻塞项）；
#: - ``failed`` → ``failed``：源侧「调用失败」＝ 本轮「取材失败」（阻塞项）。
SOURCE_STATUS_TO_FIELD_STATUS: dict[str, FieldStatus] = {
    SOURCE_STATUS_COMPLETED: FieldStatus.FILLED,
    SOURCE_STATUS_COMPLETED_NO_FINDING: FieldStatus.ABSENT,
    SOURCE_STATUS_FAILED: FieldStatus.FAILED,
}

#: 源侧「没有找到」默认写成什么理由（本轮 ``absent`` 必须带 ``reason``）。
_DEFAULT_ABSENT_REASON = "源工具未找到该要素（completed_no_finding）"

#: 源侧失败默认落哪个错误码（本轮 ``failed`` 必须带 ``error_code``）。
_DEFAULT_FAILED_ERROR_CODE = ErrorCode.TOOL_FAILED.value

#: 源侧失败原因可能出现在哪几个键上（不同工具写法不一）。
_FAILED_REASON_KEYS = ("error_details", "error", "reason")


def map_source_status(raw: Optional[str]) -> FieldStatus:
    """把源产品的 ``analysis_status`` 翻成本轮字段三态。

    词表不认识就**显式报错**（``E3101``），不静默按 ``failed`` 处理 ——
    静默兜底会把「不认识一种状态」变成「一次取材失败」，故障现场就丢了。
    """
    if raw is None or not str(raw).strip():
        raise ExtractionError(
            ErrorCode.SOURCE_STATUS_UNKNOWN,
            "源产品出参未声明 analysis_status",
            source_status=raw,
            known=list(SOURCE_STATUS_VALUES),
        )
    key = str(raw).strip()
    try:
        return SOURCE_STATUS_TO_FIELD_STATUS[key]
    except KeyError:
        raise ExtractionError(
            ErrorCode.SOURCE_STATUS_UNKNOWN,
            f"源产品 analysis_status 词汇不认识：{key!r}",
            source_status=key,
            known=list(SOURCE_STATUS_VALUES),
        ) from None


def translate_source_metadata(
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """把源产品形态的 ``Metadata`` 翻成本轮形态的元数据。

    翻的不只是状态词：源侧 ``failed`` 只带一句 ``error_details``，本轮
    ``failed`` 必须带**错误码**；源侧 ``completed_no_finding`` 不带理由，
    本轮 ``absent`` 必须带 ``reason``。缺的那部分在这里补齐 —— 补的是
    **本轮的口径**，不是把源侧原话丢掉（源侧元数据整体留在
    ``source_metadata`` 里可查）。
    """
    raw = dict(metadata or {})
    status = map_source_status(raw.get("analysis_status"))
    rest = {k: v for k, v in raw.items() if k != "analysis_status"}
    translated: dict[str, Any] = {
        # 源词汇原样留痕：事后要能说清「这一栏是按哪个源状态翻过来的」。
        "source_analysis_status": str(raw.get("analysis_status") or ""),
        "source_metadata": rest,
    }
    if status is FieldStatus.FAILED:
        translated["error_code"] = str(rest.get("error_code") or _DEFAULT_FAILED_ERROR_CODE)
        translated["reason"] = _failed_reason(rest)
    elif status is FieldStatus.ABSENT:
        translated["reason"] = str(rest.get("reason") or _DEFAULT_ABSENT_REASON)
    return translated


def translate_source_output(
    payload: list[Any],
    metadata: Mapping[str, Any],
    *,
    tool_name: str = "",
) -> tuple[FieldStatus, dict[str, Any]]:
    """把**源产品形态**的一次工具出参翻成本轮形态的出参。

    返回 ``(字段三态, 本轮形态的元数据)``：状态词已是本轮词汇，且 ``absent`` /
    ``failed`` 各自补齐了必备的 ``reason`` / ``error_code``。出参成型的活交给
    ``tools/base.py::ToolResult.from_source_output`` —— 本模块不依赖工具层，
    免得两张表互相 import 成环。

    出参自相矛盾时显式报错（``E3101``）：源侧 ``completed_no_finding`` 却带着
    payload（说没找到却带着结论），或 ``failed`` 却带着 payload —— 这种出参
    不该被悄悄择一个信。
    """
    raw = dict(metadata or {})
    source_status = str(raw.get("analysis_status") or "")
    status = map_source_status(source_status)

    if status is not FieldStatus.FILLED and payload:
        raise ExtractionError(
            ErrorCode.SOURCE_STATUS_UNKNOWN,
            "源产品出参自相矛盾：非 completed 却带着 payload",
            source_status=source_status,
            payload_size=len(payload),
            tool=tool_name,
        )
    return status, translate_source_metadata(raw)


def _failed_reason(rest: Mapping[str, Any]) -> str:
    """源侧失败原因：不同工具把原因写在不同键上，逐个找。"""
    for key in _FAILED_REASON_KEYS:
        value = str(rest.get(key) or "").strip()
        if value:
            return value
    return "源工具调用失败（源侧未给出原因）"


__all__ = [
    "SOURCE_STATUS_COMPLETED",
    "SOURCE_STATUS_COMPLETED_NO_FINDING",
    "SOURCE_STATUS_EVIDENCE",
    "SOURCE_STATUS_FAILED",
    "SOURCE_STATUS_TO_FIELD_STATUS",
    "SOURCE_STATUS_VALUES",
    "map_source_status",
    "translate_source_metadata",
    "translate_source_output",
]
