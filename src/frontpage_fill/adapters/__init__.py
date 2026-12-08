"""取数适配层：三种真实取数形态统一产出 CasePackage。"""

from .file_drop import FileDropAdapter, load_case_pack
from .his_view import HisViewAdapter, HisViewConfig, load_his_case_pack
from .report_api import (
    ReportApiAdapter,
    ReportApiConfig,
    failed_report_fields,
    load_report_case_pack,
    report_field_statuses,
)

__all__ = [
    "load_case_pack",
    "FileDropAdapter",
    "HisViewAdapter",
    "HisViewConfig",
    "load_his_case_pack",
    "ReportApiAdapter",
    "ReportApiConfig",
    "load_report_case_pack",
    "report_field_statuses",
    "failed_report_fields",
]
