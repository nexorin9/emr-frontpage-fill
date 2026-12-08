"""出站写回：病案平台首页提交客户端 + 回执解析 + 幂等重投。

这是本产品**唯一**往外写的地方。前 39 个任务做的都是「读进来、算出来、
交给人看」；这一任务起，编码员确认过的首页要**真的进到院内病案平台**，
才算闭环。

**接口形态**（正式对接规范见 ``docs/integration/mpi-submit-spec.md``）::

    POST {CF_MPI_BASE_URL}/api/v1/medical-record/frontpage
    Authorization: Bearer {CF_MPI_TOKEN}
    X-App-Key: {CF_MPI_APP_KEY}
    Idempotency-Key: {住院号}#{提交版本}
    Content-Type: application/json

    {"dataset": "住院病人调查表", "dataset_version": "2016",
     "inpatient_no": "...", "case_no": "...", "submit_version": 1,
     "fields": [{"name": "主要诊断", "value": "...", ...}],
     "hard_check": {...}}

回执::

    {"code": "0", "data": {"case_no": "...", "submit_version": 1,
                           "receipt_no": "...", "status": "accepted",
                           "error_code": "", "field_errors": []}}

**回执状态与本产品整单态一一对应**（``state/order_state.py``）：

============  ==========================================  ==================
回执状态      含义                                        整单态
============  ==========================================  ==================
accepted      平台已入库（可能带栏目级回退 → 部分成功）   ``accepted``
rejected      平台明确拒收，带 ``error_code``             ``rejected``
pending_ack   请求发出但没拿到回执（超时 / 5xx 退避耗尽）  ``pending_ack``
============  ==========================================  ==================

**四类失败语义**（码表见 ``docs/integration/error-codes.md``）：

============================  ==========  =================================
现场                          错误码      处置
============================  ==========  =================================
HTTP 4xx                      ``E2904``   **不重试**，直接落 ``rejected``，
                                          回执错误码原样显示给编码员
HTTP 5xx                      ``E2905``   指数退避重试 ≤2 次，仍失败则落
                                          ``pending_ack``（平台状态未知）
提交超时                      ``E2903``   落 ``pending_ack``，同一把键可重投
主机不可达                    ``E2902``   键释放（``aborted``），可重试
401 / 403                     ``E2907``   令牌 / 应用标识问题，找信息科
回包结构不合规                ``E2906``   不猜、不兜底，判失败
============================  ==========  =================================

**为什么超时要落 pending_ack 而不是 rejected**：超时只说明「我们没收到回执」，
**不说明「平台没收到」**。写成 rejected，编码员会以为「这次没成交」，改完字段
再提 —— 而平台上可能已经落了一份首页，结果就是两份首页、一份覆盖一份。
落 ``pending_ack`` 并用**同一把幂等键**重投，平台侧按键去重，才不会重复。

**凭据位**全部来自环境变量（``CF_MPI_BASE_URL`` / ``CF_MPI_TOKEN`` /
``CF_MPI_APP_KEY``），代码内不出现任何主机地址或令牌字面量。

**不走系统代理**（``httpx.Client(trust_env=False)``）：提交体带患者首页字段，
经个人机器上的系统代理出网等于把住院数据从院内科网隧道出去。前置机本来就该直连。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Optional, Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict

from ..errors import ErrorCode, ExtractionError
from ..models import OrderState
from ..state.idempotency import IdempotencyKey, IdempotencyService, SubmitOutcome
from ..state.order_state import OrderStateMachine

# —— 凭据位（真源在此，配置面与文档都从这里长出来）——
ENV_BASE_URL = "CF_MPI_BASE_URL"
ENV_TOKEN = "CF_MPI_TOKEN"
ENV_APP_KEY = "CF_MPI_APP_KEY"
ENV_TIMEOUT = "CF_MPI_TIMEOUT"
ENV_SUBMIT_PATH = "CF_MPI_SUBMIT_PATH"
ENV_MAX_RETRIES = "CF_MPI_MAX_RETRIES"
ENV_BACKOFF_BASE_SECONDS = "CF_MPI_BACKOFF_BASE_SECONDS"
ENV_BACKOFF_MAX_SECONDS = "CF_MPI_BACKOFF_MAX_SECONDS"

#: 必填环境变量（缺任何一项都直接拒，不给「先跑起来再说」的机会）。
REQUIRED_ENV_VARS: tuple[str, ...] = (ENV_BASE_URL, ENV_TOKEN, ENV_APP_KEY)

#: 首页提交路径（相对 ``base_url``）。各院前置机路径前缀不一样，用
#: ``CF_MPI_SUBMIT_PATH`` 覆盖；主机地址永远来自环境变量。
SUBMIT_PATH = "/api/v1/medical-record/frontpage"

DEFAULT_TIMEOUT = 20.0

#: 5xx 退避重试上限：**最多 2 次**（合计 3 次请求）。写死上限是有理由的 ——
#: 首页提交不是幂等的读操作，重试次数越多，「平台上落了两份」的概率越大。
MAX_RETRY_CEILING = 2
DEFAULT_MAX_RETRIES = MAX_RETRY_CEILING

DEFAULT_BACKOFF_BASE_SECONDS = 0.5
DEFAULT_BACKOFF_MAX_SECONDS = 8.0

# —— 数据集口径 ——

#: 报文承载的数据集名（《住院病人调查表》）。
DATASET_NAME = "住院病人调查表"

#: 数据集版本（与 2016 版首页填报规范配套）。
DATASET_VERSION = "2016"

# —— 回执状态 ——

RECEIPT_ACCEPTED = "accepted"
RECEIPT_REJECTED = "rejected"
RECEIPT_PENDING_ACK = "pending_ack"

#: 对端 ``status`` 取值 → 本产品认得的回执状态。
#:
#: ``partial`` 归到 ``accepted``：**整单已入库**，只是部分栏目被平台规则打回，
#: 那些栏目要改完走新的提交版本 —— 但这份首页本身已经是一份有效首页，
#: 不能算被拒。
REMOTE_STATUS_MAP: dict[str, str] = {
    "accepted": RECEIPT_ACCEPTED,
    "accept": RECEIPT_ACCEPTED,
    "success": RECEIPT_ACCEPTED,
    "ok": RECEIPT_ACCEPTED,
    "partial": RECEIPT_ACCEPTED,
    "partial_success": RECEIPT_ACCEPTED,
    "rejected": RECEIPT_REJECTED,
    "reject": RECEIPT_REJECTED,
    "failed": RECEIPT_REJECTED,
    "failure": RECEIPT_REJECTED,
    "pending_ack": RECEIPT_PENDING_ACK,
}

#: 回执码里表示「成功」的那些取值（院内接口常见 ``0`` / ``200`` / ``"ok"``）。
SUCCESS_CODES: frozenset[str] = frozenset({"0", "200", "0000", "ok", "success", "true"})

#: 本地占位回执号的前缀 —— **不是平台回执号**，只是本产品给这次提交编的流水号。
#:
#: 平台在「HTTP 4xx 拒收」与「HTTP 200 但业务码报错」两种情况下通常**不会**给
#: 回执号（没生成东西，凭什么给号）。但幂等台账要求回执号非空（没有回执号就
#: 无法证明落地），因此本产品用本地流水号顶上，并在此**显式标明它不是平台的号**。
LOCAL_RECEIPT_PREFIX = "LOCAL"

#: 待回执占位号的前缀（超时 / 5xx 退避耗尽时用）。平台回执到达后会被真实回执号
#: 覆盖（同一把键重投成功后 ``complete()`` 会改写该列）。
PENDING_RECEIPT_PREFIX = "PENDING"


def local_receipt_no(key: IdempotencyKey) -> str:
    """本地占位回执号（平台未给号时用）。摘要入号，不把住院号抄进回执号。"""
    return f"{LOCAL_RECEIPT_PREFIX}-{key.digest[:16]}"


def pending_receipt_no(key: IdempotencyKey) -> str:
    """待回执占位号（平台状态未知时用）。"""
    return f"{PENDING_RECEIPT_PREFIX}-{key.digest[:16]}"


def header_idempotency_key(key: IdempotencyKey) -> str:
    """出站请求头 ``Idempotency-Key`` 的取值。

    规范键串是 ``<住院号>#<提交版本>``，但**住院号未必是 ASCII**（本项目的
    脱敏样例就是中文住院号）。HTTP 头值只允许 ASCII，中文直接放进去会在
    客户端侧就抛 ``UnicodeEncodeError`` —— 请求根本发不出去。

    因此这里做**百分号编码**：编码后是纯 ASCII，且**可原样解码回规范键串**
    （平台侧 ``unquote`` 一下就知道这是哪份住院病的第几版），同时对同一把键
    始终得到同一个值。住院号本来就是纯数字的医院（``00012345#1``）编码后
    与原串逐字相同 —— 线上看不出差别。
    """
    return quote(key.key, safe="")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# —— 配置面 ——


class MpiSubmitConfig(BaseModel):
    """病案平台提交接口配置（凭据全部来自环境变量）。

    本模型不提供「在代码里写死端点」的口子 —— 主机地址、令牌与应用标识都在
    环境变量里，避免某天有人为了跑通测试把院内地址抄进源码。
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str
    token: str
    app_key: str
    timeout: float = DEFAULT_TIMEOUT
    submit_path: str = SUBMIT_PATH
    max_retries: int = DEFAULT_MAX_RETRIES
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS
    backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "MpiSubmitConfig":
        """从环境变量读配置；缺失项一次性全部点名（配一次端点不用来回试几轮）。"""
        source: Mapping[str, str] = os.environ if env is None else env

        missing = [
            name
            for name in REQUIRED_ENV_VARS
            if not str(source.get(name, "") or "").strip()
        ]
        if missing:
            raise ExtractionError(
                ErrorCode.MPI_CONFIG_INVALID,
                "病案平台提交配置缺失：凭据位必须由环境变量提供",
                missing=list(missing),
                required=list(REQUIRED_ENV_VARS),
                hint="复制 .env.example 为 .env 后填写；缺项一律不猜默认值",
            )

        path = str(source.get(ENV_SUBMIT_PATH, "") or "").strip() or SUBMIT_PATH
        if not path.startswith("/"):
            path = "/" + path

        return cls(
            base_url=str(source[ENV_BASE_URL]).strip(),
            token=str(source[ENV_TOKEN]),
            app_key=str(source[ENV_APP_KEY]),
            timeout=_read_number(source, ENV_TIMEOUT, DEFAULT_TIMEOUT),
            submit_path=path,
            max_retries=_read_int(source, ENV_MAX_RETRIES, DEFAULT_MAX_RETRIES),
            backoff_base_seconds=_read_number(
                source, ENV_BACKOFF_BASE_SECONDS, DEFAULT_BACKOFF_BASE_SECONDS
            ),
            backoff_max_seconds=_read_number(
                source, ENV_BACKOFF_MAX_SECONDS, DEFAULT_BACKOFF_MAX_SECONDS
            ),
        )

    def endpoint(self) -> str:
        """提交端点（``base_url`` 末尾斜杠会被吃掉，不出双斜杠）。"""
        return f"{self.base_url.rstrip('/')}{self.submit_path}"


def _read_number(source: Mapping[str, str], name: str, default: float) -> float:
    """读一个数值型环境变量；写了但写坏了要显式报错，不能默默用默认值。"""
    raw = str(source.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ExtractionError(
            ErrorCode.MPI_CONFIG_INVALID,
            f"病案平台提交配置项取值非法：{name}",
            variable=name,
            raw=raw,
        ) from None
    if value <= 0:
        raise ExtractionError(
            ErrorCode.MPI_CONFIG_INVALID,
            f"病案平台提交配置项必须为正数秒：{name}",
            variable=name,
            raw=raw,
        ) from None
    return value


def _read_int(source: Mapping[str, str], name: str, default: int) -> int:
    """读一个整数型环境变量；写坏要显式报错。"""
    raw = str(source.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ExtractionError(
            ErrorCode.MPI_CONFIG_INVALID,
            f"病案平台提交配置项取值非法：{name}",
            variable=name,
            raw=raw,
        ) from None
    if value < 0:
        raise ExtractionError(
            ErrorCode.MPI_CONFIG_INVALID,
            f"病案平台提交配置项不得为负：{name}",
            variable=name,
            raw=raw,
        ) from None
    if value > MAX_RETRY_CEILING:
        raise ExtractionError(
            ErrorCode.MPI_CONFIG_INVALID,
            f"病案平台提交的 5xx 退避重试次数不得超过 {MAX_RETRY_CEILING} 次"
            f"（收到 {value}）：首页提交不是幂等读操作，重试越多，"
            "平台上落两份首页的概率越大。",
            variable=name,
            raw=raw,
            ceiling=MAX_RETRY_CEILING,
        ) from None
    return value


# —— 回执 ——


@dataclass(frozen=True)
class FieldError:
    """栏目级回退（部分成功时平台逐栏给的原因）。"""

    field_name: str
    error_code: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "error_code": self.error_code,
            "message": self.message,
        }


@dataclass(frozen=True)
class SubmitReceipt:
    """病案平台的首页提交回执。

    ``status`` 是**归一化后**的状态（``accepted`` / ``rejected`` /
    ``pending_ack``）；``remote_status`` 保留对端原值，便于事后核对「平台当时
    到底回的什么」。
    """

    case_no: str = ""
    submit_version: int = 1
    receipt_no: str = ""
    status: str = RECEIPT_ACCEPTED
    error_code: str = ""
    error_message: str = ""
    field_errors: tuple[FieldError, ...] = ()
    remote_status: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def partial(self) -> bool:
        """部分成功：整单入库，但部分栏目被平台规则打回。"""
        return bool(self.field_errors)

    @property
    def is_platform_receipt(self) -> bool:
        """回执号是不是平台给的（``LOCAL-`` / ``PENDING-`` 前缀的都是本地占位）。"""
        return not str(self.receipt_no).startswith(
            (LOCAL_RECEIPT_PREFIX, PENDING_RECEIPT_PREFIX)
        )

    def to_dict(self) -> dict[str, Any]:
        """交给幂等台账的形状（台账校验 ``status`` / ``receipt_no`` / ``error_code``）。"""
        return {
            "case_no": self.case_no,
            "submit_version": int(self.submit_version),
            "receipt_no": self.receipt_no,
            "status": self.status,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "field_errors": [item.to_dict() for item in self.field_errors],
            "remote_status": self.remote_status,
            "partial": self.partial,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "SubmitReceipt":
        """从台账里存的回执还原（重投时逐字返回的就是它）。"""
        items = raw.get("field_errors") or []
        errors = tuple(
            FieldError(
                field_name=str(item.get("field_name", "")),
                error_code=str(item.get("error_code", "")),
                message=str(item.get("message", "")),
            )
            for item in items
            if isinstance(item, Mapping)
        )
        return cls(
            case_no=str(raw.get("case_no", "")),
            submit_version=int(raw.get("submit_version", 1) or 1),
            receipt_no=str(raw.get("receipt_no", "")),
            status=str(raw.get("status", RECEIPT_ACCEPTED)),
            error_code=str(raw.get("error_code", "")),
            error_message=str(raw.get("error_message", "")),
            field_errors=errors,
            remote_status=str(raw.get("remote_status", "")),
            raw=dict(raw),
        )


# —— 提交体 ——


@dataclass(frozen=True)
class FrontpagePayload:
    """《住院病人调查表》报文。

    ``fields`` 只含**已确认**的栏位：未确认栏位与取材失败栏位都不在里面
    （见 ``build_frontpage_payload``）。``hard_check`` 是这道闸门的凭据 ——
    平台据此知道这份表经过了逐栏人工确认、是谁确认的、什么时候确认的。
    """

    inpatient_no: str
    submit_version: int
    fields: tuple[dict[str, Any], ...] = ()
    hard_check: Mapping[str, Any] = field(default_factory=dict)
    case_no: str = ""
    dataset: str = DATASET_NAME
    dataset_version: str = DATASET_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "dataset_version": self.dataset_version,
            "inpatient_no": self.inpatient_no,
            "case_no": self.case_no,
            "submit_version": int(self.submit_version),
            # 规范键串在报文体里再带一份：请求头里的那份是百分号编码的（ASCII
            # 限制），报文这份是可读的，平台侧两边对得上。
            "idempotency_key": f"{self.inpatient_no}#{int(self.submit_version)}",
            "fields": [dict(item) for item in self.fields],
            "hard_check": dict(self.hard_check),
        }

    def field_names(self) -> list[str]:
        return [str(item.get("name", "")) for item in self.fields]

    def canonical(self) -> dict[str, Any]:
        """同键重投必须送**同一份内容** —— 摘要只算内容，不算本次尝试的易变元数据。

        ``hard_check.checked_at`` 是「这一次什么时候过的确认闸门」，重投时自然会
        变（那是**另一次**检查）。把它算进幂等摘要，会让**合法重投**被判成
        「同一把键配了两版内容」（E2602）—— 编码员点了重投，却被告知去换版本号，
        那是把工具自己的记账毛刺甩给现场。

        逐栏的「确认时间」是同一类东西：同一份首页隔一分钟重投，确认动作会重新
        落一次时间戳 —— **内容没变而摘要变了**，重投照样被判成 E2602。因此确认
        **时间**也从摘要里去掉；确认**人**留着（换人确认是另一件事，那是内容变了）。
        逐栏取值、出处、依据、依据类型、取值状态、说明都是内容，一项不动。

        真正的内容是 ``fields``（逐栏取值、确认人、出处、依据）：
        内容变了就该换版本号，内容没变就该让重投过去。
        """
        body = self.to_dict()
        hard = dict(body.get("hard_check", {}))
        hard.pop("checked_at", None)
        body["hard_check"] = hard
        body["fields"] = [
            {key: value for key, value in dict(item).items() if key != "confirmed_at"}
            for item in body.get("fields", [])
        ]
        return body

    def value_of(self, field_name: str) -> Optional[str]:
        for item in self.fields:
            if str(item.get("name", "")) == field_name:
                return str(item.get("value", ""))
        return None


class ConfirmationSource(Protocol):
    """提交体的来源：确认闸门（``confirm.ConfirmationGate`` 满足本协议）。

    用协议而不是直接依赖具体类，是为了让出站层只认「已确认字段在哪」这一件事，
    不掺和确认动作的实现细节。
    """

    def submission_body(self) -> list[dict[str, Any]]: ...

    def pending_fields(self) -> list[str]: ...

    def failed_fields(self) -> list[str]: ...


def build_frontpage_payload(
    source: ConfirmationSource,
    *,
    inpatient_no: str,
    case_no: str = "",
    submit_version: int = 1,
    operator: str = "",
    at: str = "",
) -> FrontpagePayload:
    """裁出《住院病人调查表》报文。

    **三条裁剪口径**（与 ``confirm.ConfirmationGate.submission_body`` 一致，
    但这里**独立再判一次**）：

    1. 未确认的栏位不进提交体；
    2. 取材失败（``failed``）的栏位不进提交体 —— 失败不是空值，不得按 ``-``
       蒙混过去；
    3. 「留空并说明」的栏位按 ``-`` 提交并附说明（来源中确无的合法终态）。

    第 1、2 条在出站侧**再判一次**，不是为了重复劳动，而是为了让「绝不进提交体」
    这条纪律有独立的一道闸：确认层哪天改坏了，出站层还会拦一次。拦下时抛
    ``E2908`` 并点名是哪几栏 —— 宁可提交失败，也不让平台收到一份编码员没见过的表。
    """
    no = str(inpatient_no or "").strip()
    if not no:
        raise ExtractionError(
            ErrorCode.MPI_PAYLOAD_INVALID,
            "提交体缺住院号：没有住院号就没有幂等键，也没有权威主键。",
            inpatient_no=str(inpatient_no),
        )
    if int(submit_version) < 1:
        raise ExtractionError(
            ErrorCode.MPI_PAYLOAD_INVALID,
            f"提交版本号必须 ≥ 1，收到「{submit_version}」。",
            inpatient_no=no,
            submit_version=submit_version,
        )

    rows = list(source.submission_body())
    pending = set(source.pending_fields())
    failed = set(source.failed_fields())

    leaked = [
        str(row.get("字段名", ""))
        for row in rows
        if str(row.get("字段名", "")) in pending or str(row.get("字段名", "")) in failed
    ]
    if leaked:
        raise ExtractionError(
            ErrorCode.MPI_PAYLOAD_INVALID,
            "提交体来源混入了未确认 / 取材失败的栏位，已拦下："
            + "、".join(sorted(set(leaked)))
            + "。未确认与取材失败的栏位绝不进提交体。",
            inpatient_no=no,
            leaked_fields=sorted(set(leaked)),
            pending_fields=sorted(pending),
            failed_fields=sorted(failed),
        )

    entries: list[dict[str, Any]] = []
    blanked = 0
    for row in rows:
        value = str(row.get("值", ""))
        if value == "-":
            blanked += 1
        entries.append(
            {
                "name": str(row.get("字段名", "")),
                "value": value,
                "note": str(row.get("说明", "")),
                "status": str(row.get("取值状态", "")),
                "confirmed_by": str(row.get("确认人", "")),
                "confirmed_at": str(row.get("确认时间", "")),
                "evidence": str(row.get("出处定位", "")),
                "basis": str(row.get("依据", "")),
            }
        )

    hard_check = {
        "confirmed_count": len(entries),
        "blanked_count": blanked,
        # 取材失败而未填的栏位**只记数不记名**：失败栏位不进提交体。
        "omitted_count": len(failed),
        "operator": operator,
        "checked_at": at or _now(),
    }

    return FrontpagePayload(
        inpatient_no=no,
        submit_version=int(submit_version),
        fields=tuple(entries),
        hard_check=hard_check,
        case_no=str(case_no or ""),
    )


# —— 出站客户端 ——


class MpiSubmitClient:
    """病案平台首页提交出站客户端。

    一次 ``post`` = 一次提交尝试。它只管三件事：**把报文发出去**、
    **把回执归一**、**按错误语义决定重试还是放弃**。幂等与状态机在
    ``FrontpageSubmitService`` 那一层。
    """

    def __init__(
        self,
        *,
        config: Optional[MpiSubmitConfig] = None,
        env: Optional[Mapping[str, str]] = None,
        client: Optional[httpx.Client] = None,
        transport: Optional[httpx.BaseTransport] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._env = env
        self._owns_client = client is None
        self._sleep = sleep
        # ``trust_env=False``：**不走系统代理**。提交体带患者首页字段，
        # 走个人机器上的系统代理等于把住院数据从院内科网隧道出去。
        self._client = client or httpx.Client(transport=transport, trust_env=False)

    def close(self) -> None:
        """关掉自建客户端（注入进来的不关）。"""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "MpiSubmitClient":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # —— 提交 ——

    def post(self, key: IdempotencyKey, payload: "FrontpagePayload | Mapping[str, Any]") -> dict[str, Any]:
        """发一次提交，返回**归一化后的回执字典**。

        成功与「平台明确拒收」都走回执返回（``accepted`` / ``rejected``）；
        「平台状态未知」（超时 / 5xx 退避耗尽）与「没发出去」（不可达）抛异常，
        由上层分别落 ``pending_ack`` 与 ``aborted``。
        """
        config = self._config or MpiSubmitConfig.from_env(self._env)
        body = payload.to_dict() if isinstance(payload, FrontpagePayload) else dict(payload)
        url = config.endpoint()
        headers = {
            "Authorization": f"Bearer {config.token}",
            "X-App-Key": config.app_key,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            # 幂等键随请求头带过去：平台侧据此去重，同键重投不产生第二份首页。
            # 头值走百分号编码（住院号未必是 ASCII，见 header_idempotency_key）。
            "Idempotency-Key": header_idempotency_key(key),
        }

        attempts = config.max_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                response = self._client.post(
                    url, json=body, headers=headers, timeout=config.timeout
                )
            except httpx.TimeoutException:
                # 超时不重试：请求可能已落地，自动重发反而多一份。
                # 落 pending_ack，由编码员按同一把键重投。
                raise ExtractionError(
                    ErrorCode.MPI_TIMEOUT,
                    f"病案平台提交超时（第 {attempt}/{attempts} 次尝试）："
                    "平台侧是否收到未知，须以同一幂等键重投。",
                    key=key.key,
                    attempts=attempt,
                    timeout=config.timeout,
                ) from None
            except httpx.HTTPError as err:
                raise ExtractionError(
                    ErrorCode.MPI_UNREACHABLE,
                    "病案平台不可达：提交未发出，键已释放，可重试。",
                    key=key.key,
                    attempts=attempt,
                    reason=type(err).__name__,
                ) from None

            if response.status_code >= 500:
                if attempt < attempts:
                    self._sleep(self._backoff(config, attempt))
                    continue
                raise ExtractionError(
                    ErrorCode.MPI_HTTP_SERVER_ERROR,
                    f"病案平台服务端错误（重试 {attempts - 1} 次后仍失败，"
                    f"HTTP {response.status_code}）：平台侧是否收到未知，"
                    "须以同一幂等键重投。",
                    key=key.key,
                    attempts=attempt,
                    status=response.status_code,
                ) from None

            return self._parse(response, key).to_dict()

        raise ExtractionError(  # pragma: no cover - 循环必然 return 或 raise
            ErrorCode.MPI_HTTP_SERVER_ERROR,
            "病案平台提交未取得回执。",
            key=key.key,
        )

    @staticmethod
    def _backoff(config: MpiSubmitConfig, attempt: int) -> float:
        """指数退避：基数 × 2^(n-1)，单次封顶。"""
        delay = config.backoff_base_seconds * (2 ** (attempt - 1))
        return min(delay, config.backoff_max_seconds)

    # —— 回执解析 ——

    def _parse(self, response: httpx.Response, key: IdempotencyKey) -> SubmitReceipt:
        """把 HTTP 响应归一成回执。

        顺序很重要：**先判 HTTP 层，再解信封，再看回执状态，最后才逐字段归一**。
        """
        body = _json_or_none(response)
        payload = _payload_of(body)
        remote_code, remote_message = _remote_error_of(body)

        if response.status_code in (401, 403):
            raise ExtractionError(
                ErrorCode.MPI_AUTH_FAILED,
                f"病案平台鉴权失败：{remote_message or '令牌无效或应用标识无权限'}",
                key=key.key,
                status=response.status_code,
                remote_error_code=remote_code,
            )

        if response.status_code >= 400:
            # 4xx：**不重试**，直接落 rejected。回执错误码原样显示，不改写。
            return SubmitReceipt(
                case_no=str(payload.get("case_no", "")),
                submit_version=_int_or(payload.get("submit_version"), key.submit_version),
                receipt_no=str(payload.get("receipt_no", "") or "") or local_receipt_no(key),
                status=RECEIPT_REJECTED,
                error_code=remote_code or f"MPI-HTTP-{response.status_code}",
                error_message=remote_message or f"HTTP {response.status_code}",
                field_errors=_field_errors_of(payload),
                remote_status=str(payload.get("status", "") or ""),
                raw=dict(body) if isinstance(body, Mapping) else {},
            )

        if not isinstance(body, Mapping):
            raise ExtractionError(
                ErrorCode.MPI_RESPONSE_INVALID,
                "病案平台回包不是合法 JSON 对象",
                key=key.key,
                status=response.status_code,
                body_preview=response.text[:200],
            )

        # HTTP 200 但业务码报错（院内接口常见）：按拒收处理，不当成功。
        if remote_code and remote_code.strip().lower() not in SUCCESS_CODES:
            return SubmitReceipt(
                case_no=str(payload.get("case_no", "")),
                submit_version=_int_or(payload.get("submit_version"), key.submit_version),
                receipt_no=str(payload.get("receipt_no", "") or "") or local_receipt_no(key),
                status=RECEIPT_REJECTED,
                error_code=remote_code,
                error_message=remote_message,
                field_errors=_field_errors_of(payload),
                remote_status=str(payload.get("status", "") or ""),
                raw=dict(body),
            )

        remote_status = str(payload.get("status", "") or "").strip()
        normalized = REMOTE_STATUS_MAP.get(remote_status.lower())
        if normalized is None:
            raise ExtractionError(
                ErrorCode.MPI_RESPONSE_INVALID,
                f"病案平台回执状态不认得「{remote_status or '空'}」："
                f"可选值为 {'、'.join(sorted(set(REMOTE_STATUS_MAP.values())))}。",
                key=key.key,
                remote_status=remote_status,
                keys=sorted(payload.keys()) if isinstance(payload, Mapping) else [],
            )

        receipt_no = str(payload.get("receipt_no", "") or "").strip()
        if not receipt_no:
            # 没有回执号就无法证明落地 —— 不猜、不兜底，判失败。
            raise ExtractionError(
                ErrorCode.MPI_RESPONSE_INVALID,
                "病案平台回执缺回执号：没有回执号的提交无法证明落地，不得记为已提交。",
                key=key.key,
                remote_status=remote_status,
            )

        error_code = str(payload.get("error_code", "") or "").strip()
        if normalized == RECEIPT_REJECTED and not error_code:
            raise ExtractionError(
                ErrorCode.MPI_RESPONSE_INVALID,
                "病案平台回执是 rejected 却没带 error_code：编码员无从知道该改什么。",
                key=key.key,
                remote_status=remote_status,
            )

        return SubmitReceipt(
            case_no=str(payload.get("case_no", "")),
            submit_version=_int_or(payload.get("submit_version"), key.submit_version),
            receipt_no=receipt_no,
            status=normalized,
            error_code=error_code,
            error_message=str(payload.get("error_message", "") or payload.get("message", "") or ""),
            field_errors=_field_errors_of(payload),
            remote_status=remote_status,
            raw=dict(body),
        )


# —— 回包解析辅助 ——


def _json_or_none(response: httpx.Response) -> Any:
    """回包解 JSON；解不动返回 ``None``（不猜、不兜底）。"""
    try:
        return response.json()
    except ValueError:
        return None


def _payload_of(body: Any) -> Mapping[str, Any]:
    """取回包里的数据段：优先 ``data``，否则取顶层。"""
    if not isinstance(body, Mapping):
        return {}
    data = body.get("data")
    if isinstance(data, Mapping):
        return data
    return body


def _remote_error_of(body: Any) -> tuple[str, str]:
    """取回执错误码与错误说明，**原样透出**（不改写、不归并）。"""
    if not isinstance(body, Mapping):
        return "", ""
    code = ""
    for name in ("error_code", "code", "errorCode", "result_code"):
        value = body.get(name)
        if value is not None and str(value).strip():
            code = str(value).strip()
            break
    message = str(
        body.get("message")
        or body.get("msg")
        or body.get("error_message")
        or body.get("errorMessage")
        or ""
    )
    return code, message


def _field_errors_of(payload: Mapping[str, Any]) -> tuple[FieldError, ...]:
    """取栏目级回退清单（部分成功时平台逐栏给的原因）。"""
    raw = None
    for name in ("field_errors", "fieldErrors", "rejected_fields", "field_results"):
        value = payload.get(name)
        if isinstance(value, list):
            raw = value
            break
    if not raw:
        return ()
    errors: list[FieldError] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = str(
            item.get("field_name")
            or item.get("name")
            or item.get("字段名")
            or ""
        )
        code = str(item.get("error_code") or item.get("code") or "")
        message = str(item.get("message") or item.get("说明") or item.get("error_message") or "")
        errors.append(FieldError(field_name=name, error_code=code, message=message))
    return tuple(errors)


def _int_or(value: Any, default: int) -> int:
    """把对端可能给成字符串的版本号转成整数；转不动用默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


# —— 与降级守护的接线 ——


def as_submit_fn(
    client: MpiSubmitClient,
    payload: "FrontpagePayload | Mapping[str, Any]",
) -> Callable[[IdempotencyKey], dict[str, Any]]:
    """把出站客户端适配成 ``ModelBackedExtraction.submit(submit_fn=…)`` 的形状。

    降级守护（``degrade/degradation.py``，任务 39）已经把「降级不放行」与
    「同键不重发」两道门立好，并把出站协议留成一个 ``submit_fn`` 插口。
    本函数就是那个插口的实现：拿幂等键去发，平台侧按键去重。

    用法::

        from frontpage_fill.degrade import ModelBackedExtraction
        from frontpage_fill.outbound import MpiSubmitClient, as_submit_fn

        client = MpiSubmitClient(env=os.environ)
        runner.submit(
            payload,
            submit_fn=as_submit_fn(client, payload),
            inpatient_no="住院号示例-001",
            submit_version=1,
        )

    注意口径：**回执 → 整单态**的映射在 ``FrontpageSubmitService`` 那一层
    （它才知道 ``pending_ack`` 与「本地占位回执号」意味着什么）。降级守护这条
    路径只保证「降级不放行 + 同键不重发」，状态推进请走服务层。
    """

    def _submit(idempotency_key: IdempotencyKey) -> dict[str, Any]:
        return client.post(idempotency_key, payload)

    return _submit


# —— 提交服务 ——


@dataclass(frozen=True)
class SubmitResult:
    """一次提交的结果（编码员在界面上看到的就这些）。"""

    inpatient_no: str
    submit_version: int
    status: str
    receipt_no: str = ""
    case_no: str = ""
    error_code: str = ""
    error_message: str = ""
    partial: bool = False
    field_errors: tuple[FieldError, ...] = ()
    replayed: bool = False
    attempts: int = 1
    omitted_fields: tuple[str, ...] = ()
    order_state: str = ""
    payload: Optional[FrontpagePayload] = None

    @property
    def accepted(self) -> bool:
        return self.status == RECEIPT_ACCEPTED

    @property
    def rejected(self) -> bool:
        return self.status == RECEIPT_REJECTED

    @property
    def pending_ack(self) -> bool:
        return self.status == RECEIPT_PENDING_ACK

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "submit_version": int(self.submit_version),
            "status": self.status,
            "receipt_no": self.receipt_no,
            "case_no": self.case_no,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "partial": self.partial,
            "field_errors": [item.to_dict() for item in self.field_errors],
            "replayed": self.replayed,
            "attempts": int(self.attempts),
            "omitted_fields": list(self.omitted_fields),
            "order_state": self.order_state,
            "payload": self.payload.to_dict() if self.payload is not None else None,
        }


#: 整单已有结论的状态（重投时不再回退）。
TERMINAL_ORDER_STATES: tuple[OrderState, ...] = (
    OrderState.ACCEPTED,
    OrderState.REJECTED,
    OrderState.PENDING_ACK,
)

#: 允许发起提交（或重投）的整单态。``accepted`` / ``rejected`` / ``pending_ack``
#: 在列是因为**重投**要走这条路：同一把幂等键重投拿首次回执，不产生第二份首页。
SUBMITTABLE_ORDER_STATES: tuple[OrderState, ...] = (
    OrderState.CONFIRMING,
    OrderState.SUBMITTING,
    OrderState.REPLAYING,
    OrderState.PENDING_ACK,
    OrderState.ACCEPTED,
    OrderState.REJECTED,
)


class FrontpageSubmitService:
    """提交服务：裁报文 → 幂等保护下提交 → 驱动整单态 → 交回结果。

    幂等由 ``IdempotencyService`` 负责（同键只发一次、重投返回首次回执）；
    整单态由 ``OrderStateMachine`` 负责（``submitting → submitted →
    accepted｜rejected｜pending_ack``）。本服务只把两件事按顺序摆好，并把
    「超时 → pending_ack」「4xx → rejected」「不可达 → 不推进」这三条现场语义
    落到具体状态上。
    """

    def __init__(
        self,
        *,
        client: Optional[MpiSubmitClient] = None,
        config: Optional[MpiSubmitConfig] = None,
        env: Optional[Mapping[str, str]] = None,
        idempotency: Optional[IdempotencyService] = None,
        order_machine: Optional[OrderStateMachine] = None,
    ) -> None:
        self._client = client or MpiSubmitClient(config=config, env=env)
        self._idempotency = idempotency or IdempotencyService()
        self._machine = order_machine

    @property
    def client(self) -> MpiSubmitClient:
        return self._client

    @property
    def idempotency(self) -> IdempotencyService:
        return self._idempotency

    @property
    def order_machine(self) -> Optional[OrderStateMachine]:
        return self._machine

    # —— 提交 ——

    def submit(
        self,
        source: ConfirmationSource,
        *,
        inpatient_no: str,
        case_no: str = "",
        submit_version: int = 1,
        operator: str = "",
        degraded: bool = False,
    ) -> SubmitResult:
        """提交一份已确认的病案首页。

        顺序：先裁报文 → 再过确认闸门 → 再进幂等保护 → 再驱动整单态。

        ``degraded=True`` 表示这一单的取材处在**降级**中（模型不可达 /
        超时 / 结构化校验失败）。降级中提交一律拒绝（``E2802``）：降级时只交出
        原文片段与出处位置，值还没判出来，提交出去的是一份没人确认过的表。
        """
        if degraded:
            raise ExtractionError(
                ErrorCode.DEGRADED_SUBMIT_BLOCKED,
                "降级中不得提交：模型不可达，取材这一段还没判出来，"
                "只交出了原文片段与出处位置。等模型可达后重跑，或由编码员人工判断。",
                inpatient_no=str(inpatient_no or ""),
            )
        no = str(inpatient_no or "").strip()
        payload = build_frontpage_payload(
            source,
            inpatient_no=no,
            case_no=case_no,
            submit_version=submit_version,
            operator=operator,
        )

        pending = list(source.pending_fields())
        failed = set(source.failed_fields())
        # 取材失败的栏位**永远不可确认**（字段态守卫不允许给失败栏位确认），
        # 因此它一直挂在「未确认」名单里 —— 但它不是「编码员还没过目」，
        # 而是「这一栏压根没取到」。把它算成阻塞项，失败一次就永远提交不了。
        # 阻塞项 = 未确认 **且** 不是取材失败。
        blocking = [name for name in pending if name not in failed]
        if blocking:
            raise ExtractionError(
                ErrorCode.MPI_PAYLOAD_INVALID,
                f"尚有 {len(blocking)} 个字段未确认，不得提交："
                + "、".join(blocking)
                + "。未确认字段不进提交体。",
                inpatient_no=no,
                pending_fields=blocking,
            )

        key = IdempotencyKey(inpatient_no=no, submit_version=int(submit_version))
        omitted = tuple(source.failed_fields())

        machine = self._machine
        self._require_confirming(machine, no)
        self._enter_replay_if_needed(machine, no)
        self._drive(
            machine,
            OrderState.SUBMITTING,
            confirmed_fields=len(payload.fields),
            pending_fields=0,
        )

        try:
            outcome = self._idempotency.submit_once(
                no,
                int(submit_version),
                submit_fn=lambda idempotency_key: self._client.post(idempotency_key, payload),
                # 摘要走**内容视图**：同键重投送的是同一份内容，摘要必须一致。
                payload=payload.canonical(),
            )
        except ExtractionError as err:
            return self._handle_failed_attempt(err, key, payload, omitted)

        receipt = SubmitReceipt.from_dict(outcome.receipt)
        self._apply_receipt(machine, receipt, payload, omitted, outcome)
        return self._result(
            receipt=receipt,
            payload=payload,
            omitted=omitted,
            outcome=outcome,
            machine=machine,
        )

    # —— 失败语义 ——

    def _handle_failed_attempt(
        self,
        error: ExtractionError,
        key: IdempotencyKey,
        payload: FrontpagePayload,
        omitted: tuple[str, ...],
    ) -> SubmitResult:
        """提交没拿到回执时的三条分支。

        * **超时 / 5xx 退避耗尽** → ``pending_ack``：平台侧状态未知，用同一把
          键重投，不会产生第二份首页；
        * **不可达** → 键释放（``aborted``），整单**不推进**，只登记拒判原因；
        * 其它 → 原样抛出。
        """
        if error.code in (ErrorCode.MPI_TIMEOUT, ErrorCode.MPI_HTTP_SERVER_ERROR):
            receipt_no = pending_receipt_no(key)
            note = (
                f"{error.code.value} {error.message}"
                "（平台侧是否收到未知；重投须用同一幂等键，平台按键去重）"
            )
            self._idempotency.store.mark_pending_ack(
                key,
                receipt_no=receipt_no,
                note=note,
                error_code=error.code.value,
            )
            machine = self._machine
            self._drive(machine, OrderState.SUBMITTED, receipt_no=receipt_no)
            self._drive(machine, OrderState.PENDING_ACK, note=note)
            return SubmitResult(
                inpatient_no=key.inpatient_no,
                submit_version=key.submit_version,
                status=RECEIPT_PENDING_ACK,
                receipt_no=receipt_no,
                error_code=error.code.value,
                error_message=error.message,
                omitted_fields=omitted,
                order_state=machine.record.state.value if machine else "",
                payload=payload,
            )

        if error.code is ErrorCode.MPI_UNREACHABLE:
            # 请求没发出去：整单**不推进**（推进了就等于告诉界面「已在提交」）。
            machine = self._machine
            if machine is not None:
                machine.mark_blocked(error.code.value, error.message)
            raise

        raise

    # —— 整单态 ——

    @staticmethod
    def _require_confirming(machine: Optional[OrderStateMachine], inpatient_no: str) -> None:
        """提交必须在确认环节之后：没走过确认的东西不该被送出去。

        已经拿到结论的整单（``accepted`` / ``rejected`` / ``pending_ack``）也放行
        —— 那是**重投**路径：同一把幂等键重投拿首次回执，不产生第二份首页。
        """
        if machine is None:
            return
        if machine.state in SUBMITTABLE_ORDER_STATES:
            return
        raise ExtractionError(
            ErrorCode.MPI_PAYLOAD_INVALID,
            f"整单当前态为「{machine.state.value}」，尚未进入确认环节，不得提交："
            "提交必须建立在逐字段确认之后。",
            inpatient_no=inpatient_no,
            current=machine.state.value,
        )

    @staticmethod
    def _enter_replay_if_needed(
        machine: Optional[OrderStateMachine], inpatient_no: str
    ) -> None:
        """待重投的单据先走 ``pending_ack → replaying``（状态机要求的唯一入口）。"""
        if machine is None or machine.state is not OrderState.PENDING_ACK:
            return
        machine.transition(
            OrderState.REPLAYING,
            note=f"同一幂等键重投（住院号 {inpatient_no}）",
        )

    def _apply_receipt(
        self,
        machine: Optional[OrderStateMachine],
        receipt: SubmitReceipt,
        payload: FrontpagePayload,
        omitted: tuple[str, ...],
        outcome: SubmitOutcome,
    ) -> None:
        """按回执推进整单态：``submitted → accepted｜rejected``。"""
        self._drive(machine, OrderState.SUBMITTED, receipt_no=receipt.receipt_no)
        if receipt.status == RECEIPT_REJECTED:
            self._drive(
                machine,
                OrderState.REJECTED,
                error_code=receipt.error_code,
                note=receipt.error_message,
            )
        else:
            self._drive(machine, OrderState.ACCEPTED, receipt_no=receipt.receipt_no)

    @staticmethod
    def _drive(
        machine: Optional[OrderStateMachine],
        target: OrderState,
        **kwargs: Any,
    ) -> None:
        """推整单态；已有结论的单据不回退（重投时整单可能已是 accepted）。"""
        if machine is None:
            return
        if machine.state is target:
            return
        if machine.state in TERMINAL_ORDER_STATES:
            # 已有结论：不再回退，也不改状态 —— 回退会让台账与平台事实分叉。
            return
        machine.transition(target, **kwargs)

    @staticmethod
    def _result(
        *,
        receipt: SubmitReceipt,
        payload: FrontpagePayload,
        omitted: tuple[str, ...],
        outcome: SubmitOutcome,
        machine: Optional[OrderStateMachine] = None,
    ) -> SubmitResult:
        return SubmitResult(
            inpatient_no=payload.inpatient_no,
            submit_version=payload.submit_version,
            status=receipt.status,
            receipt_no=receipt.receipt_no,
            case_no=receipt.case_no,
            error_code=receipt.error_code,
            error_message=receipt.error_message,
            partial=receipt.partial,
            field_errors=receipt.field_errors,
            replayed=bool(outcome.replayed),
            attempts=int(outcome.record.attempts),
            omitted_fields=omitted,
            order_state=machine.record.state.value if machine is not None else "",
            payload=payload,
        )


__all__ = [
    "DATASET_NAME",
    "DATASET_VERSION",
    "DEFAULT_TIMEOUT",
    "ENV_APP_KEY",
    "ENV_BACKOFF_BASE_SECONDS",
    "ENV_BACKOFF_MAX_SECONDS",
    "ENV_BASE_URL",
    "ENV_MAX_RETRIES",
    "ENV_SUBMIT_PATH",
    "ENV_TIMEOUT",
    "ENV_TOKEN",
    "LOCAL_RECEIPT_PREFIX",
    "MAX_RETRY_CEILING",
    "PENDING_RECEIPT_PREFIX",
    "RECEIPT_ACCEPTED",
    "RECEIPT_PENDING_ACK",
    "RECEIPT_REJECTED",
    "REMOTE_STATUS_MAP",
    "REQUIRED_ENV_VARS",
    "SUBMITTABLE_ORDER_STATES",
    "SUBMIT_PATH",
    "TERMINAL_ORDER_STATES",
    "ConfirmationSource",
    "FieldError",
    "FrontpagePayload",
    "FrontpageSubmitService",
    "MpiSubmitClient",
    "MpiSubmitConfig",
    "SubmitReceipt",
    "SubmitResult",
    "as_submit_fn",
    "build_frontpage_payload",
    "header_idempotency_key",
    "local_receipt_no",
    "pending_receipt_no",
]
