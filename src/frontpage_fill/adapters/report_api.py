"""取数适配层③：LIS·PACS 报告接口（HTTP 只读 + 四类失败语义）。

第三种取数形态：病理、检验、影像报告**正文**。产出与另两种形态同一个
``CasePackage``，失败语义共用一套口径（见 ``adapters/base.py``）。

**为什么报告接口要单列一路**：出院诊断写在结构化表里，但「切了没切、良恶性、浸润深度、
有无淋巴结转移」这些真正决定首页主要诊断与主要手术的信息，往往只写在病理报告正文里 ——
编码员翻的就是这几份报告。报告接口取回来的是**正文**，不是结构化字段，因此它是独立
一路取数，不是结构化来源的附属品。

**接口形态**（正式对接规范见 ``docs/integration/report-api-spec.md``）::

    GET {CF_REPORT_BASE_URL}/api/v1/reports
        ?inpatient_no=住院号
        &report_type=病理|检验|影像
        [&exam_no=检查号]
    Authorization: Bearer {CF_REPORT_TOKEN}

回包::

    {
      "code": "0",                       # 回执码；非成功码原样透出，不改写
      "message": "success",
      "data": {"reports": [
        {"exam_no": "EX001", "report_type": "病理",
         "report_time": "2026-03-05 10:20", "report_text": "……", "status": "reported"},
        {"exam_no": "EX002", "report_type": "影像",
         "status": "error", "error_code": "PACS-2043", "error_message": "报告未审核"}
      ]}
    }

**四类失败语义**（码表见 ``docs/integration/error-codes.md``）：

===================  ========  ======================================================
现场                 错误码    处置
===================  ========  ======================================================
查询超时             ``E1203`` 该报告类型整源 failed，其余类型继续取材
主机不可达 / 连接被拒 ``E1202`` 同上；先查院内网络与前置机
HTTP 4xx            ``E1204`` 不重试；回执错误码原样透出，交给信息科按码定位
HTTP 5xx            ``E1205`` 同上；可稍后重取（重取幂等，不重复入库）
401 / 403           ``E1207`` 令牌过期或无权限，重新申请令牌
回包结构不合规      ``E1206`` 不猜、不兜底，判失败
===================  ========  ======================================================

**部分成功**：病理 / 检验 / 影像各查各的。一类查挂了不影响另外两类 —— 查到的进包并记
``filled``，查挂的记 ``failed`` 并把对应首页字段标失败。报告接口这一路**不中断整单**。

**幂等重取**：同一 ``exam_no`` 重取**不重复入库** —— 就地更新（医院可能改过报告正文），
报告列表长度不变。重复入库会让「这份报告算了几次」这类统计全错，也会让同一段正文
在文书抽取时被抽两遍。

**凭据位**全部来自环境变量（``CF_REPORT_BASE_URL`` / ``CF_REPORT_TOKEN``），
代码内不出现任何主机地址或令牌字面量。

**不走系统代理**（``httpx.Client(trust_env=False)``）：报告正文含患者病理诊断，
经个人机器上的系统代理出网等于把住院数据从院内科网隧道出去。前置机本来就该直连。
"""

from __future__ import annotations

import os
from typing import Any, Iterable, Mapping, Optional

import httpx
from pydantic import BaseModel, ConfigDict

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Document, SourceResult, cell_text
from .base import BaseAdapter, failure_result, filled_result
from .field_map import FieldMap, field_map_from_env

# —— 凭据位（真源在此，配置面与文档都从这里长出来）——
ENV_BASE_URL = "CF_REPORT_BASE_URL"
ENV_TOKEN = "CF_REPORT_TOKEN"
ENV_TIMEOUT = "CF_REPORT_TIMEOUT"
ENV_REPORTS_PATH = "CF_REPORT_REPORTS_PATH"

#: 报告查询路径（相对 ``base_url``）。可由 ``CF_REPORT_REPORTS_PATH`` 覆盖 ——
#: 各院前置机的路径前缀不一样，但**主机地址永远来自环境变量**。
REPORTS_PATH = "/api/v1/reports"

DEFAULT_TIMEOUT = 15.0

#: 必填环境变量（缺任何一项都直接拒，不给「先跑起来再说」的机会）。
REQUIRED_ENV_VARS: tuple[str, ...] = (ENV_BASE_URL, ENV_TOKEN)

#: 报告类型 → 首页字段名。一类报告对应一个首页字段（正文取不全就不能当取到了）。
REPORT_FIELD_BY_TYPE: dict[str, str] = {
    "病理": "病理报告正文",
    "检验": "检验报告正文",
    "影像": "影像报告正文",
}

#: 默认逐类查询（顺序即查询顺序，便于轨迹阅读）。
REPORT_TYPES: tuple[str, ...] = ("病理", "检验", "影像")

#: 回执码里表示「成功」的那些取值。院内接口常见 ``0`` / ``200`` / ``"ok"``。
SUCCESS_CODES: frozenset[str] = frozenset({"0", "200", "0000", "ok", "success", "true"})

#: 内置的报告字段候选名（各厂商常见叫法）。映射表里的候选排在前面。
BUILTIN_REPORT_FIELDS: dict[str, tuple[str, ...]] = {
    "exam_no": ("exam_no", "examNo", "report_no"),
    "report_time": ("report_time", "reportTime", "report_date"),
    "report_text": ("report_text", "reportText", "content"),
    "status": ("status",),
    "error_code": ("error_code", "errorCode"),
    "error_message": ("error_message", "errorMessage", "message"),
}

# —— 条目级三态（与字段三态同义，只是落在报告条目上）——
STATUS_FILLED = "filled"  # 报告取到且正文非空
STATUS_EMPTY = "empty"  # 报告已回但正文为空 / 报告尚未出 → 来源中确无
STATUS_FAILED = "failed"  # 对端报这条取不到 → 取材失败

#: 对端 ``status`` 字段的取值口径 → 本条目态。
_REMOTE_FAILED_STATUS = frozenset({"error", "failed", "failure", "异常", "失败", "无权限"})
_REMOTE_EMPTY_STATUS = frozenset({"", "none", "null", "pending", "unreported", "未出", "待出"})


class ReportApiConfig(BaseModel):
    """报告接口配置（凭据全部来自环境变量）。

    本模型不提供「在代码里写死端点」的口子 —— 主机地址与令牌都在环境变量里，
    避免某天有人为了跑通测试把院内前置机地址抄进源码。
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str
    token: str
    timeout: float = DEFAULT_TIMEOUT
    reports_path: str = REPORTS_PATH

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "ReportApiConfig":
        """从环境变量读配置；缺失项一次性全部点名（配一次端点不用来回试几轮）。"""
        source: Mapping[str, str] = os.environ if env is None else env

        missing = [
            name
            for name in REQUIRED_ENV_VARS
            if not str(source.get(name, "") or "").strip()
        ]
        if missing:
            raise ExtractionError(
                ErrorCode.REPORT_CONFIG_INVALID,
                "报告接口配置缺失：凭据位必须由环境变量提供",
                missing=list(missing),
                required=list(REQUIRED_ENV_VARS),
                hint="复制 .env.example 为 .env 后填写；缺项一律不猜默认值",
            )

        timeout = _read_number(source, ENV_TIMEOUT, DEFAULT_TIMEOUT)
        path = str(source.get(ENV_REPORTS_PATH, "") or "").strip() or REPORTS_PATH
        if not path.startswith("/"):
            path = "/" + path

        return cls(
            base_url=str(source[ENV_BASE_URL]).strip(),
            token=str(source[ENV_TOKEN]),
            timeout=timeout,
            reports_path=path,
        )

    def endpoint(self) -> str:
        """报告查询端点（``base_url`` 末尾斜杠会被吃掉，不出双斜杠）。"""
        return f"{self.base_url.rstrip('/')}{self.reports_path}"


def _read_number(source: Mapping[str, str], name: str, default: float) -> float:
    """读一个数值型环境变量；写了但写坏了要显式报错，不能默默用默认值。"""
    raw = str(source.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ExtractionError(
            ErrorCode.REPORT_CONFIG_INVALID,
            f"报告接口配置项取值非法：{name}",
            variable=name,
            raw=raw,
        ) from None
    if value <= 0:
        raise ExtractionError(
            ErrorCode.REPORT_CONFIG_INVALID,
            f"报告接口配置项必须为正数秒：{name}",
            variable=name,
            raw=raw,
        )
    return value


class ReportApiAdapter(BaseAdapter):
    """LIS·PACS 报告接口取数适配器。

    产出与文件投递 / HIS 只读视图同一个 ``CasePackage``（见 ``adapters/base.py`` 的
    统一契约），三种取数形态的产出可在 conformance 测试里逐字段比对。
    """

    name = "report_api"
    source_kind = "report_api"

    def __init__(
        self,
        *,
        config: Optional[ReportApiConfig] = None,
        env: Optional[Mapping[str, str]] = None,
        client: Optional[httpx.Client] = None,
        transport: Optional[httpx.BaseTransport] = None,
        field_map: Optional[FieldMap] = None,
    ) -> None:
        self._config = config
        self._env = env
        self._owns_client = client is None
        #: 院区映射表里的报告字段候选名（各厂商叫法不同）。为空则用随包默认表。
        self._field_map = field_map or field_map_from_env(env)
        self._report_fields = self._field_map.report_field_map()
        # ``trust_env=False``：**不走系统代理**。报告正文含患者病理诊断，走个人机器上
        # 的系统代理等于把住院数据从院内科网隧道出去 —— 那是数据外泄，不是「顺便用一下」。
        # 内网前置机本来就该直连，代理对这条链路只有坏处。
        self._client = client or httpx.Client(transport=transport, trust_env=False)

    def close(self) -> None:
        """关掉自建客户端（注入进来的不关）。"""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "ReportApiAdapter":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # —— 对外入口 ——

    def fetch(self, **params: Any) -> CasePackage:
        """按住院号取一份报告病历包。"""
        package = CasePackage(source_kind=self.source_kind)
        self.merge(package, **params)
        return package

    def merge(self, package: CasePackage, **params: Any) -> CasePackage:
        """把报告取（重取）并进已有病历包。

        同一 ``exam_no`` **就地更新**，不重复入库 —— 报告列表长度不变。
        """
        inpatient_no = str(params.get("inpatient_no") or "").strip()
        if not inpatient_no:
            raise ExtractionError(
                ErrorCode.REPORT_CONFIG_INVALID,
                "报告接口取数缺少住院号（inpatient_no）",
            )
        config = self._config or ReportApiConfig.from_env(self._env)
        exam_no = str(params.get("exam_no") or "").strip()
        report_types = tuple(params.get("report_types") or REPORT_TYPES)

        if not package.inpatient_no:
            package.inpatient_no = inpatient_no

        for report_type in report_types:
            source_name = source_name_of(report_type)
            try:
                records = self._fetch_type(config, report_type, inpatient_no, exam_no)
            except ExtractionError as err:
                self._record_failure(package, source_name, err)
                continue
            failed_items = 0
            for record in records:
                if record["status"] == STATUS_FAILED:
                    failed_items += 1
                self._upsert_report(package, record)
            result = filled_result(source_name, row_count=len(records))
            if failed_items:
                result.message = (
                    f"报告 {len(records)} 条，其中 {failed_items} 条取材失败"
                    "（对应首页字段落 failed，不按『来源中确无』处理）"
                )
            self._upsert_source_result(package, result)
        return package

    # —— 取数 ——

    def _fetch_type(
        self,
        config: ReportApiConfig,
        report_type: str,
        inpatient_no: str,
        exam_no: str,
    ) -> list[dict[str, Any]]:
        response = self._request(config, report_type, inpatient_no, exam_no)
        return self._parse_reports(response, report_type, inpatient_no)

    def _request(
        self,
        config: ReportApiConfig,
        report_type: str,
        inpatient_no: str,
        exam_no: str,
    ) -> httpx.Response:
        """发一次查询。

        超时与不可达分开：超时通常是对端慢（前置机在算 / 在跑批），不可达是网络或
        前置机没起。混成一个码，信息科只能两头猜。
        """
        url = config.endpoint()
        params: dict[str, str] = {
            "inpatient_no": inpatient_no,
            "report_type": report_type,
        }
        if exam_no:
            params["exam_no"] = exam_no
        headers = {
            "Authorization": f"Bearer {config.token}",
            "Accept": "application/json",
        }
        try:
            return self._client.get(
                url,
                params=params,
                headers=headers,
                timeout=config.timeout,
            )
        except httpx.TimeoutException:
            raise ExtractionError(
                ErrorCode.REPORT_TIMEOUT,
                f"报告接口查询超时：{report_type}",
                report_type=report_type,
                timeout=config.timeout,
            ) from None
        except httpx.HTTPError as err:
            raise ExtractionError(
                ErrorCode.REPORT_UNREACHABLE,
                f"报告接口不可达：{report_type}",
                report_type=report_type,
                reason=type(err).__name__,
            ) from None

    def _parse_reports(
        self,
        response: httpx.Response,
        report_type: str,
        inpatient_no: str,
    ) -> list[dict[str, Any]]:
        """解析回包：HTTP 层错误先判，再解信封，再看回执码，最后才逐条归一。"""
        remote_code, remote_message = _remote_error_of(response)

        if response.status_code in (401, 403):
            raise ExtractionError(
                ErrorCode.REPORT_AUTH_FAILED,
                f"报告接口鉴权失败：{remote_message or '令牌无效或无权限'}",
                report_type=report_type,
                status=response.status_code,
                remote_error_code=remote_code,
            )
        if response.status_code >= 500:
            raise ExtractionError(
                ErrorCode.REPORT_HTTP_SERVER_ERROR,
                f"报告接口服务端错误：{remote_message or ('HTTP ' + str(response.status_code))}",
                report_type=report_type,
                status=response.status_code,
                remote_error_code=remote_code,
            )
        if response.status_code >= 400:
            raise ExtractionError(
                ErrorCode.REPORT_HTTP_CLIENT_ERROR,
                f"报告接口拒绝本次查询：{remote_message or ('HTTP ' + str(response.status_code))}",
                report_type=report_type,
                status=response.status_code,
                remote_error_code=remote_code,
            )

        try:
            body = response.json()
        except ValueError:
            raise ExtractionError(
                ErrorCode.REPORT_RESPONSE_INVALID,
                "报告接口回包不是合法 JSON",
                report_type=report_type,
                status=response.status_code,
                body_preview=response.text[:200],
            ) from None
        if not isinstance(body, dict):
            raise ExtractionError(
                ErrorCode.REPORT_RESPONSE_INVALID,
                "报告接口回包顶层不是对象",
                report_type=report_type,
                got=type(body).__name__,
            )

        envelope_code = _envelope_code(body)
        if envelope_code and envelope_code.strip().lower() not in SUCCESS_CODES:
            message = str(body.get("message") or body.get("msg") or body.get("error_message") or "")
            raise ExtractionError(
                ErrorCode.REPORT_HTTP_CLIENT_ERROR,
                f"报告接口回执报错：{message or envelope_code}",
                report_type=report_type,
                remote_error_code=envelope_code,
            )

        payload = body.get("data")
        if payload is None:
            payload = body
        items = payload.get("reports") if isinstance(payload, dict) else payload
        if items is None:
            raise ExtractionError(
                ErrorCode.REPORT_RESPONSE_INVALID,
                "报告接口回包缺 reports 段",
                report_type=report_type,
                keys=sorted(body.keys()),
            )
        if not isinstance(items, list):
            raise ExtractionError(
                ErrorCode.REPORT_RESPONSE_INVALID,
                "报告接口回包 reports 段不是数组",
                report_type=report_type,
                got=type(items).__name__,
            )
        return [
            self._normalize(item, report_type, inpatient_no) for item in items
        ]

    def _field_names(self, name: str) -> tuple[str, ...]:
        """某规范字段在本院接口里的候选名（映射表优先，内置兜底）。"""
        mapped = self._report_fields.get(name, ())
        builtin = BUILTIN_REPORT_FIELDS.get(name, ())
        names: list[str] = []
        for candidate in (*mapped, *builtin):
            if candidate and candidate not in names:
                names.append(candidate)
        return tuple(names)

    def _pick(self, item: Mapping[str, Any], name: str) -> Any:
        """按候选名取对端字段值（取第一个非空值）。"""
        for key in self._field_names(name):
            value = item.get(key)
            if value is not None:
                return value
        return None

    def _normalize(
        self,
        item: Any,
        report_type: str,
        inpatient_no: str,
    ) -> dict[str, Any]:
        """把一条报告归一成内部结构，并定它的条目态。"""
        if not isinstance(item, dict):
            raise ExtractionError(
                ErrorCode.REPORT_RESPONSE_INVALID,
                "报告接口回包 reports 段含非对象条目",
                report_type=report_type,
                got=type(item).__name__,
            )
        exam_no = cell_text(self._pick(item, "exam_no"))
        if not exam_no:
            raise ExtractionError(
                ErrorCode.REPORT_RESPONSE_INVALID,
                "报告接口回包条目缺 exam_no（检查号），无法绑定到住院号",
                report_type=report_type,
            )
        remote_status = cell_text(self._pick(item, "status")).lower()
        error_code = cell_text(self._pick(item, "error_code"))
        error_message = cell_text(self._pick(item, "error_message"))
        report_text = cell_text(self._pick(item, "report_text"))

        if error_code or remote_status in _REMOTE_FAILED_STATUS:
            status = STATUS_FAILED
        elif not report_text or remote_status in _REMOTE_EMPTY_STATUS:
            status = STATUS_EMPTY
        else:
            status = STATUS_FILLED

        return {
            "exam_no": exam_no,
            "report_type": report_type,
            "report_time": cell_text(self._pick(item, "report_time")),
            "report_text": report_text,
            "status": status,
            "error_code": error_code,
            "error_message": error_message,
            "inpatient_no": inpatient_no,
            "source": self.source_kind,
        }

    # —— 入包 ——

    def _upsert_report(self, package: CasePackage, record: dict[str, Any]) -> bool:
        """同一 ``exam_no`` 就地更新，不重复入库；返回 True 表示新增。"""
        exam_no = record["exam_no"]
        for index, existing in enumerate(package.reports):
            if str(existing.get("exam_no", "")) == exam_no:
                package.reports[index] = record
                self._upsert_document(package, record)
                return False
        package.reports.append(record)
        self._upsert_document(package, record)
        return True

    def _upsert_document(self, package: CasePackage, record: dict[str, Any]) -> None:
        """报告正文同时落成文书，供文书要素抽取工具按文书类型取材。

        取不到正文的条目（失败）不产文书：空文书会被下游读成「文书在但没内容」，
        掩盖掉这次失败。
        """
        if record["status"] == STATUS_FAILED:
            return
        doc = Document(
            doc_type=f"{record['report_type']}报告",
            doc_id=record["exam_no"],
            text=record["report_text"],
            encoding="utf-8",
        )
        for index, existing in enumerate(package.documents):
            if existing.doc_id == doc.doc_id and existing.doc_type == doc.doc_type:
                package.documents[index] = doc
                return
        package.documents.append(doc)

    def _upsert_source_result(self, package: CasePackage, result: SourceResult) -> None:
        """登记来源结果；同一来源重取时**就地替换**，不堆重复条目与重复告警。"""
        for index, existing in enumerate(package.source_results):
            if existing.source_name == result.source_name:
                package.source_results[index] = result
                package.warnings = [
                    warning
                    for warning in package.warnings
                    if f"{result.source_name}：" not in warning
                ]
                break
        else:
            package.source_results.append(result)
        if result.failed:
            package.warnings.append(
                f"[{result.error_code}] {result.source_name}：{result.message}"
            )

    def _record_failure(
        self,
        package: CasePackage,
        source_name: str,
        error: ExtractionError,
    ) -> None:
        """登记一个失败来源：该类型整源 failed，其余类型继续取材。"""
        code = error.code.value if isinstance(error.code, ErrorCode) else str(error.code)
        remote_code = str(error.context.get("remote_error_code") or "")
        self._upsert_source_result(
            package,
            failure_result(source_name, code, error.message, remote_error_code=remote_code),
        )


# —— 回包解析辅助 ——


def source_name_of(report_type: str) -> str:
    """来源名（形如「报告接口·病理」）。"""
    return f"报告接口·{report_type}"


def report_type_of(source_name: str) -> str:
    """从来源名反取报告类型；不是报告接口来源则返回空串。"""
    prefix = "报告接口·"
    if not source_name.startswith(prefix):
        return ""
    return source_name[len(prefix):]


def _envelope_code(body: Mapping[str, Any]) -> str:
    """取回执码（``code`` / ``error_code``）。取不到返回空串。"""
    for key in ("code", "error_code", "errorCode", "result_code"):
        if key in body and body[key] is not None:
            return str(body[key]).strip()
    return ""


def _remote_error_of(response: httpx.Response) -> tuple[str, str]:
    """从回包里取回执错误码与错误说明，**原样透出**（不改写、不归并）。

    取不到就返回空串 —— 解析失败不该反过来把一次明确失败变成「说不清是什么错」。
    """
    try:
        body = response.json()
    except ValueError:
        return "", ""
    if not isinstance(body, dict):
        return "", ""
    code = _envelope_code(body)
    message = str(
        body.get("message")
        or body.get("msg")
        or body.get("error_message")
        or body.get("errorMessage")
        or ""
    )
    return code, message


# —— 字段三态投影 ——


def report_field_statuses(package: CasePackage) -> dict[str, str]:
    """报告接口这一路，每个首页字段的取值状态。

    - ``filled``：报告取到且正文非空；
    - ``absent``：报告已回但正文为空 / 尚未出报告 / 这一类根本没查到（来源中确无）；
    - ``failed``：查询失败或条目报错（取材失败）。

    **一条报告取不全就不算取到**：首页字段要的是这份报告的结论，正文缺一半还按
    ``filled`` 走，等于把一次取材失败伪装成「来源里本来就没有」。
    """
    failed_types: set[str] = set()
    filled_types: set[str] = set()
    empty_types: set[str] = set()

    for result in package.source_results:
        report_type = report_type_of(result.source_name)
        if not report_type:
            continue
        if result.failed:
            failed_types.add(report_type)

    for record in package.reports:
        report_type = str(record.get("report_type", ""))
        status = str(record.get("status", ""))
        if status == STATUS_FAILED:
            failed_types.add(report_type)
        elif status == STATUS_EMPTY:
            empty_types.add(report_type)
        else:
            filled_types.add(report_type)

    statuses: dict[str, str] = {}
    for report_type, field_name in REPORT_FIELD_BY_TYPE.items():
        if report_type in failed_types:
            statuses[field_name] = "failed"
        elif report_type in filled_types:
            statuses[field_name] = "filled"
        elif report_type in empty_types:
            statuses[field_name] = "absent"
        else:
            statuses[field_name] = "absent"
    return statuses


def failed_report_fields(package: CasePackage) -> list[str]:
    """因报告取材失败而落 ``failed`` 的首页字段名。"""
    return [
        field_name
        for field_name, status in report_field_statuses(package).items()
        if status == "failed"
    ]


def load_report_case_pack(
    inpatient_no: str,
    *,
    exam_no: str = "",
    config: Optional[ReportApiConfig] = None,
    env: Optional[Mapping[str, str]] = None,
    report_types: Optional[Iterable[str]] = None,
    field_map: Optional[FieldMap] = None,
) -> CasePackage:
    """按住院号从 LIS·PACS 报告接口取一份住院病历包。"""
    adapter = ReportApiAdapter(config=config, env=env, field_map=field_map)
    try:
        return adapter.fetch(
            inpatient_no=inpatient_no,
            exam_no=exam_no,
            report_types=tuple(report_types) if report_types else REPORT_TYPES,
        )
    finally:
        adapter.close()
