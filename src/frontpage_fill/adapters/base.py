"""取数适配层统一契约。

三种真实取数形态（EMR 病历包文件投递 / HIS 只读视图 / LIS·PACS 报告接口）共用同一份契约：

1. **同一产出**：``fetch()`` → 统一内部结构 ``CasePackage``。
   三路产出必须逐字段相等（一致性由 conformance 测试守住）。
2. **失败契约**：缺列 → 该来源**整源 failed** 并带缺失列名；**不从残缺来源推断任何值**。
   残缺来源不产出半截行，避免把「缺列」误读成「来源中确无」。
3. **失败不静默**：每个来源的成败记进 ``CasePackage.source_results``，
   失败来源在轨迹与台账里可查，且与 ``absent``（来源中确无）严格分开。
4. **单源失败不中断整单**：某一来源失败，其余来源继续取材。

``absent`` 只属于「查过了、来源中确无」，与「查挂了」的 ``failed`` 互不通用；
两者混用会直接毁掉提交体裁剪与失败率统计。
"""

from __future__ import annotations

import abc
from typing import Any, Iterable, Optional

from ..errors import ErrorCode
from ..models import CasePackage, SourceOutcome, SourceResult


def missing_columns(columns: Iterable[str], required: Iterable[str]) -> list[str]:
    """列名缺失清单（保序、去重）。"""
    present = {str(column).strip() for column in columns}
    missing: list[str] = []
    for column in required:
        name = str(column).strip()
        if name not in present and name not in missing:
            missing.append(name)
    return missing


def missing_columns_result(
    source_name: str,
    missing: Iterable[str],
    message: str = "",
) -> SourceResult:
    """缺列 → 整源 failed 的标准结果对象（带缺失列名与错误码）。"""
    names = [str(column) for column in missing]
    return SourceResult(
        source_name=source_name,
        status=SourceOutcome.FAILED,
        missing_columns=names,
        error_code=ErrorCode.COLUMN_MISSING.value,
        message=message
        or f"缺列：{'、'.join(names)}；该来源整源 failed，不从残缺来源推断任何值",
    )


def failure_result(
    source_name: str,
    error_code: str,
    message: str,
    remote_error_code: str = "",
) -> SourceResult:
    """非缺列类失败（连不上 / 权限不足 / 超时 / 编码错 …）的标准结果对象。

    ``remote_error_code`` 透出对端回执里的原始错误码（原样，不改写）。
    """
    return SourceResult(
        source_name=source_name,
        status=SourceOutcome.FAILED,
        error_code=str(error_code),
        message=str(message),
        remote_error_code=str(remote_error_code),
    )


def filled_result(source_name: str, row_count: int = 0, message: str = "") -> SourceResult:
    """来源取材成功的结果对象。"""
    return SourceResult(
        source_name=source_name,
        status=SourceOutcome.FILLED,
        row_count=int(row_count),
        message=str(message),
    )


class BaseAdapter(abc.ABC):
    """取数适配器基类。

    子类实现 ``fetch()``，并复用本类的失败契约工具方法，
    使三种形态的失败语义完全一致。
    """

    name: str = ""
    source_kind: str = ""
    required_columns: tuple[str, ...] = ()

    @abc.abstractmethod
    def fetch(self, **params: Any) -> CasePackage:
        """取一份住院病历包，产出统一内部结构 ``CasePackage``。"""

    # —— 共享失败契约 ——

    @staticmethod
    def missing_columns(columns: Iterable[str], required: Iterable[str]) -> list[str]:
        return missing_columns(columns, required)

    @staticmethod
    def missing_columns_result(
        source_name: str,
        missing: Iterable[str],
        message: str = "",
    ) -> SourceResult:
        return missing_columns_result(source_name, missing, message)

    @staticmethod
    def failure_result(
        source_name: str,
        error_code: str,
        message: str,
        remote_error_code: str = "",
    ) -> SourceResult:
        return failure_result(source_name, error_code, message, remote_error_code)

    def check_required_columns(
        self,
        columns: Iterable[str],
        source_name: str,
        required: Optional[Iterable[str]] = None,
    ) -> Optional[SourceResult]:
        """校验必备列；缺列返回 failed 结果对象（不抛错，调用方决定登记或中止）。"""
        needed = tuple(required if required is not None else self.required_columns)
        missing = self.missing_columns(columns, needed)
        if missing:
            return self.missing_columns_result(source_name, missing)
        return None

    def record(self, package: CasePackage, result: SourceResult) -> SourceResult:
        """把来源结果登记进病历包；失败来源同时写进 warnings（失败可查、不静默）。"""
        package.source_results.append(result)
        if result.failed:
            package.warnings.append(f"[{result.error_code}] {result.source_name}：{result.message}")
        return result
