"""运维通道的入站形态选择器。

三种取数形态（文件投递 / HIS 只读视图 / LIS·PACS 报告接口）最终都收敛到同一个
内部结构 ``CasePackage``（见 ``adapters/``）。本模块只负责一件事：**按形态把
一份病历包取进来**。

形态是**入站选择**，不是三条并行的业务路径：取回来之后，编排、守门、导出走的
都是同一条主路径（同一份 ``CasePackage`` → 同一个编排器 → 同一套三态 → 同一
份导出物）。这条收敛关系由 ``tests/test_conformance.py`` 逐字段钉住。

为什么运维通道必须能选形态（而不是只跑文件投递）：现场要复现的问题分三类 ——
投递包缺列、HIS 视图列改名、报告接口超时。**三类故障的复现入口都得在运维
通道里有**，否则排障的人只能靠猜是哪一路坏了。

形态选择也决定**凭据从哪来**：文件投递不碰凭据；HIS 视图读 ``CF_HIS_*``；
报告接口读 ``CF_REPORT_*``。凭据一律只从环境变量读，代码内不出现连接串字面量。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

from ..adapters.file_drop import load_case_pack
from ..adapters.his_view import load_his_case_pack
from ..adapters.report_api import load_report_case_pack
from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage

#: 入站形态真源（与 ``CasePackage.source_kind``、``adapters`` 的口径一致）。
SOURCE_FILE = "file"
SOURCE_HIS = "his"
SOURCE_REPORT = "report"

#: 三种入站形态（运维通道可选项）。
SOURCES: tuple[str, ...] = (SOURCE_FILE, SOURCE_HIS, SOURCE_REPORT)

#: 形态 → 中文名（终端输出与报错都用它，不让使用者去猜代码名）。
SOURCE_LABELS: dict[str, str] = {
    SOURCE_FILE: "文件投递（EMR 病历包）",
    SOURCE_HIS: "HIS 只读视图",
    SOURCE_REPORT: "LIS/PACS 报告接口",
}

#: 形态 → 该形态的凭据位来自哪组环境变量（提示用，不打印值）。
SOURCE_CREDENTIAL_GROUPS: dict[str, str] = {
    SOURCE_FILE: "（不取凭据）",
    SOURCE_HIS: "CF_HIS_DSN / CF_HIS_USER / CF_HIS_PASSWORD",
    SOURCE_REPORT: "CF_REPORT_BASE_URL / CF_REPORT_TOKEN",
}


def source_label(source: str) -> str:
    """形态的中文名（未知形态给原样，避免报错时信息丢失）。"""
    return SOURCE_LABELS.get(source, source)


def load_inbound(
    source: str,
    *,
    case_path: Optional[Path] = None,
    inpatient_no: str = "",
    env: Optional[Mapping[str, str]] = None,
) -> CasePackage:
    """按入站形态取一份住院病历包。

    参数缺了就**显式报错**（带错误码与缺哪个参数），不静默拿空包继续跑 ——
    空包会让编排器报「未收敛」，把「参数没给」说成「来源里确无」，是两种
    完全不同的现场。

    返回的 ``CasePackage`` 与三种适配器自己产出的结构完全一致（同一内部结构，
    逐字段相等由 conformance 测试保证），因此下游编排、守门、导出与形态无关。
    """
    if source == SOURCE_FILE:
        if case_path is None:
            raise ExtractionError(
                ErrorCode.FILE_NOT_FOUND,
                "文件投递形态需要 --case <病历包目录>",
                source=source,
                missing=["--case"],
            )
        return load_case_pack(case_path, env=env)

    if source == SOURCE_HIS:
        if not inpatient_no.strip():
            raise ExtractionError(
                ErrorCode.DB_CONFIG_INVALID,
                "HIS 只读视图形态需要 --inpatient-no <住院号>",
                source=source,
                missing=["--inpatient-no"],
            )
        return load_his_case_pack(inpatient_no.strip(), env=env)

    if source == SOURCE_REPORT:
        if not inpatient_no.strip():
            raise ExtractionError(
                ErrorCode.REPORT_CONFIG_INVALID,
                "报告接口形态需要 --inpatient-no <住院号>",
                source=source,
                missing=["--inpatient-no"],
            )
        return load_report_case_pack(inpatient_no.strip(), env=env)

    raise ExtractionError(
        ErrorCode.DB_CONFIG_INVALID,
        "未知的入站形态",
        source=source,
        supported=list(SOURCES),
    )


def inbound_summary(package: CasePackage, source: str) -> str:
    """入站形态 + 关键标识的一行摘要（终端输出用）。"""
    parts: list[str] = [f"入站形态：{source_label(source)}（{package.source_kind}）"]
    parts.append(f"住院号：{package.inpatient_no or '（未取到）'}")
    parts.append(f"病案号：{package.case_no or '（未取到）'}")
    return "　".join(parts)


__all__ = [
    "SOURCES",
    "SOURCE_CREDENTIAL_GROUPS",
    "SOURCE_FILE",
    "SOURCE_HIS",
    "SOURCE_LABELS",
    "SOURCE_REPORT",
    "inbound_summary",
    "load_inbound",
    "source_label",
]
