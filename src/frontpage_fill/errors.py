"""统一错误码与异常类型。

失败必须可观测、可定位：每个错误都带稳定错误码 + 上下文，不静默吞掉。
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Optional


class ErrorCode(str, Enum):
    """错误码（三类取数形态共用一套口径）。"""

    # 入站 · 文件投递
    FILE_NOT_FOUND = "E1001"
    ENCODING_UNSUPPORTED = "E1002"
    COLUMN_MISSING = "E1003"
    EMPTY_SOURCE = "E1004"
    FIELD_TOO_LONG = "E1005"

    # 入站 · HIS 只读视图（缺列与文件投递共用 E1003）
    DB_UNREACHABLE = "E1101"        # 连不上（库不存在 / 主机不可达 / 连接被拒）
    DB_PERMISSION_DENIED = "E1102"  # 只读账号对视图无查询权限
    DB_CHARSET_NOT_UTF8 = "E1103"   # 会话字符集非 UTF-8（中文与生僻字会乱码）
    DB_QUERY_TIMEOUT = "E1104"      # 查询超时（超出 CF_HIS_QUERY_TIMEOUT）
    DB_CONFIG_INVALID = "E1105"     # 凭据位缺失 / DSN 非法 / 驱动缺失
    DB_VIEW_NOT_FOUND = "E1106"     # 只读视图未开通
    DB_AUTH_FAILED = "E1107"        # 账号或口令无效
    DB_QUERY_FAILED = "E1108"       # 其他查询失败（驱动报错未归入上面几类）
    FIELD_MAP_INVALID = "E1109"     # 字段名映射表不存在 / 结构非法

    # 入站 · LIS·PACS 报告接口（缺列与文件投递共用 E1003）
    REPORT_CONFIG_INVALID = "E1201"      # 凭据位缺失 / 端点非法
    REPORT_UNREACHABLE = "E1202"         # 连不上（主机不可达 / 连接被拒）
    REPORT_TIMEOUT = "E1203"             # 超时（连接超时或读取超时）
    REPORT_HTTP_CLIENT_ERROR = "E1204"   # HTTP 4xx（不重试），回执错误码原样透出
    REPORT_HTTP_SERVER_ERROR = "E1205"   # HTTP 5xx
    REPORT_RESPONSE_INVALID = "E1206"    # 回包结构不合规（非 JSON / 缺必备字段）
    REPORT_AUTH_FAILED = "E1207"         # 401 / 403（令牌无效或无权限）

    # 实体绑定 · 住院号 ↔ 病案号
    ENTITY_DUPLICATE_INPATIENT = "E1301"      # 同一住院号出现在多份病历包
    ENTITY_SAME_NAME_DIFFERENT_INPATIENT = "E1302"  # 同名不同住院号，不按姓名合并
    ENTITY_CASE_NO_CONFLICT = "E1303"         # 同一住院号对应多个病案号 / 病案号已被别的住院号占用
    ENTITY_IDENTITY_MISSING = "E1304"         # 住院号缺失，无法绑定

    # 本机存储 · 字段态 / 整单态 / 审计行 / 快照
    STORE_DB_UNAVAILABLE = "E1401"      # 库打不开 / 不可写 / 目录不可写
    STORE_SCHEMA_INVALID = "E1402"      # 表结构非法（库被手工改过）
    STORE_IDENTITY_MISSING = "E1403"    # 落库缺住院号（没有权威主键不得落库）

    # 编排 · 工具
    TOOL_UNKNOWN = "E2001"
    TOOL_FAILED = "E2002"
    TOOL_RETRY_EXHAUSTED = "E2003"
    TOOL_ARGS_INVALID = "E2004"
    TOOL_CONTRACT_VIOLATION = "E2005"
    TOOL_NOT_WHITELISTED = "E2006"
    TOOL_ELEMENT_UNSUPPORTED = "E2007"  # 工具不支持该文书要素（能力缺口，不是「来源中确无」）
    DOC_PARSE_FAILED = "E2008"          # 文书解析异常 / 锚点漂移（取材失败）

    # 编排 · ICD 字典映射
    ICD_DICTIONARY_INVALID = "E2101"       # 院内 ICD 字典表读不动 / 结构非法 / 版本元数据写坏
    ICD_CODE_STRUCTURE_INVALID = "E2102"   # 编码结构不合格（第一层不通过，不进入字典映射层）

    # 编排 · 主要诊断候选（模型给候选，人来定）
    PRIMARY_DIAGNOSIS_NO_CANDIDATE = "E2201"  # 模型未给出可回放出处锚点的候选（判不了，不是「确无」）
    PENDING_LIST_INVALID = "E2202"            # 待确认清单读不动（文件损坏 / 非合法 JSON）

    # 编排 · 主要手术的选择与排序
    MAIN_OPERATION_UNDECIDABLE = "E2203"      # 判不出主手术（来源没标主要项且模型不可达）
    MAIN_OPERATION_ORDER_INVALID = "E2204"    # 模型给出的排序不是来源手术项的排列（漏项 / 编造）

    # 编排 · 其他诊断排序（第十九条）
    OTHER_DIAGNOSIS_CODE_MISSING = "E2205"        # 其他诊断条目全部缺诊断编码（无可用条目）
    OTHER_DIAGNOSIS_TIER_TABLE_INVALID = "E2206"  # 归类对照表读不动 / 结构非法（不静默退回默认表）

    # 编排 · 入院病情标志（四取值 + 经验推断）
    ADMISSION_CONDITION_NO_CANDIDATE = "E2207"      # 模型未给出可回放出处锚点的候选（判不了，不是「确无」）
    ADMISSION_CONDITION_VALUE_OUT_OF_DOMAIN = "E2208"  # 来源已填的入院病情取值不在四取值域内（取值域违规）

    # 编排 · 出处锚定（区间随原文校验）
    ANCHOR_OUT_OF_RANGE = "E2301"    # 锚点区间越界（原文长度已变 / 行号越界）
    ANCHOR_DRIFTED = "E2302"         # 锚点内容漂移（区间内的原文与锚定句不一致）
    ANCHOR_SOURCE_MISSING = "E2303"  # 锚点指向的来源不在包里（文书或表读不动 / 未投递）

    # 守门 · ICD 编码业务校验规则表（第三层业务校验的外置口径表）
    ICD_BUSINESS_RULES_INVALID = "E2401"  # 业务校验规则表读不动 / 结构非法 / 条目依据写坏

    # 守门 · 院内首页模板表（必填栏集合的外置表）
    FRONTPAGE_TEMPLATE_INVALID = "E2501"        # 模板表不存在 / 读不动 / 顶层结构非法
    FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN = "E2502"  # 表头列名不识别 / 必填取值不合法

    # 幂等 · 本机幂等台账（住院号 + 提交版本）
    IDEMPOTENCY_KEY_INVALID = "E2601"     # 幂等键非法：住院号为空 / 提交版本不是正整数
    IDEMPOTENCY_KEY_CONFLICT = "E2602"    # 同键冲突：并发在途 / 同键内容不一致 / 已拒收的键不得复用
    IDEMPOTENCY_RECEIPT_INVALID = "E2603"  # 平台回执结构非法（缺回执号 / 状态不认得）

    # 轨迹 · 落盘与模型调用留痕
    TRACE_IDENTITY_MISSING = "E2701"   # 轨迹落盘缺住院号（没有权威主键，事后对不上是哪一单）
    TRACE_VERSION_INVALID = "E2702"    # 轨迹落盘的提交版本非法（不是正整数）
    TRACE_OUTPUT_UNUSABLE = "E2703"    # 模型调通了但产出不可用（降级：产出判不了，等人工核对）

    # 降级路径 · 模型不可达 / 超时 / 结构化校验失败
    DEGRADED_CONFIRM_BLOCKED = "E2801"  # 降级中确认字段（状态未被误推进，只交出原文片段）
    DEGRADED_SUBMIT_BLOCKED = "E2802"   # 降级中提交（提交体必须为空）
    DEGRADE_STATE_INVALID = "E2803"     # 续跑快照读不动 / 结构非法 / 缺上一轮结论

    # 出站 · 病案平台首页提交
    MPI_CONFIG_INVALID = "E2901"       # 凭据位缺失 / 配置非法（重试次数越界等）
    MPI_UNREACHABLE = "E2902"          # 主机不可达 / 连接被拒（请求没发出去，键可释放重试）
    MPI_TIMEOUT = "E2903"              # 提交超时（平台侧状态未知 → 落 pending_ack 待重投）
    MPI_HTTP_CLIENT_ERROR = "E2904"    # HTTP 4xx（不重试）→ 直接落 rejected，回执码原样透出
    MPI_HTTP_SERVER_ERROR = "E2905"    # HTTP 5xx（退避重试 ≤2 次）→ 仍失败则落 pending_ack
    MPI_RESPONSE_INVALID = "E2906"     # 回包结构不合规（非 JSON / 缺回执号 / 状态不认得 / rejected 缺 error_code）
    MPI_AUTH_FAILED = "E2907"          # 401 / 403（令牌无效或应用标识无权限）
    MPI_PAYLOAD_INVALID = "E2908"      # 提交体不合规（未确认 / 失败字段混入 / 缺住院号 / 整单未进确认环节）

    # 编排 · 收敛
    NOT_CONVERGED = "E3001"

    # 源语义对照 · 源产品三态词汇 → 本轮字段三态的映射
    SOURCE_STATUS_UNKNOWN = "E3101"  # 源产品 analysis_status 词汇不认识 / 出参自相矛盾

    # 运维通道 · 轨迹复盘
    TRACE_REPLAY_INVALID = "E3102"  # 轨迹文件读不动 / 结构不认得（复盘无从重建）

    # 状态机
    STATE_TRANSITION_ILLEGAL = "E4001"
    STATE_UNKNOWN = "E4002"
    STATE_PRECONDITION_FAILED = "E4003"

    # 模型网关（单一兼容协议：对话补全 + JSON Schema 结构化输出）
    MODEL_CONFIG_INVALID = "E5001"        # 配置缺失 / 非法
    MODEL_CONNECT_FAILED = "E5002"        # 连接不可达 / 连接超时
    MODEL_READ_TIMEOUT = "E5003"          # 读取超时
    MODEL_HTTP_CLIENT_ERROR = "E5004"     # HTTP 4xx（不重试）
    MODEL_HTTP_SERVER_ERROR = "E5005"     # HTTP 5xx（退避重试）
    MODEL_RESPONSE_INVALID = "E5006"      # 响应结构 / 结构化输出不合规

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


class ExtractionError(Exception):
    """带错误码与上下文的提取异常。"""

    def __init__(self, code: ErrorCode, message: str, **context: Any) -> None:
        self.code = code
        self.message = message
        self.context = context
        detail = "".join(f" {k}={v!r}" for k, v in context.items())
        super().__init__(f"[{code.value}] {message}{detail}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "context": dict(self.context),
        }


class NotConvergedError(ExtractionError):
    """编排未收敛（E3001）：给缺口字段清单，并保留部分状态。

    未收敛不是「没取到就结束」，而是必须让调用方看见**还缺哪些字段**、
    **哪些字段是被失败卡住的**、以及**已经取到了什么**。因此异常上挂着
    ``gap_fields`` / ``blocked_fields`` / ``rounds`` 与编排状态本身。
    """

    def __init__(
        self,
        message: str,
        *,
        gap_fields: list[str],
        blocked_fields: list[str],
        rounds: int,
        state: Any = None,
    ) -> None:
        super().__init__(
            ErrorCode.NOT_CONVERGED,
            message,
            gap_fields=list(gap_fields),
            blocked_fields=list(blocked_fields),
            rounds=rounds,
        )
        self.gap_fields = list(gap_fields)
        self.blocked_fields = list(blocked_fields)
        self.rounds = rounds
        self.state = state


class EntityAmbiguityError(ExtractionError):
    """实体绑定歧义拒判（E1301 / E1302 / E1303）。

    歧义不是「取不到」，是「有两份说得通的答案，而本产品不替人挑一个」。
    异常上挂着完整歧义清单：候选住院号、来源文件路径、差异字段 ——
    编码员与信息科照着就能定位到「是哪两份投递包重了」「哪两个住院号撞了名」
    「病案号跟库里那条对不上」。

    拒判不等于失败：这一单还在，只是卡在身份确认上等人来判。
    """

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        ambiguities: list[Any],
        **context: Any,
    ) -> None:
        items = list(ambiguities)
        blocked = sorted({no for item in items for no in getattr(item, "candidate_inpatient_nos", [])})
        super().__init__(
            code,
            message,
            ambiguities=[item.to_dict() for item in items],
            blocked_inpatient_nos=blocked,
            **context,
        )
        self.ambiguities = items
        self.blocked_inpatient_nos = blocked


class EntityIdentityMissingError(ExtractionError):
    """住院号缺失，身份无法绑定（E1304）。

    没有住院号就没有权威主键：此时的「同名」「同出院时间」都不构成同一个人的
    证据。与其猜一个，不如显式报缺，让信息科去查取数配置。
    """

    def __init__(self, message: str, **context: Any) -> None:
        super().__init__(ErrorCode.ENTITY_IDENTITY_MISSING, message, **context)


class IdempotencyError(ExtractionError):
    """幂等台账出错（E2601 键非法 / E2603 回执结构非法）。

    幂等是「同一份首页不得被提交两次」这件事的本地护栏。护栏自己出错时
    同样要显式报出来 —— 护栏默默放行，等于把「提交两次」这件事留给平台
    去发现，而那时两份首页可能都已经落库了。
    """

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.IDEMPOTENCY_KEY_INVALID,
        key: str = "",
        **context: Any,
    ) -> None:
        super().__init__(code, message, key=key, **context)
        self.key = key


class IdempotencyConflictError(IdempotencyError):
    """同一幂等键发生冲突（E2602）。

    三种现场都归到这里，各带不同的现场说明：

    1. **并发在途** —— 同一住院号 + 同一提交版本正在另一处提交，本进程
       不得再发一次（等它落地后拿首次回执即可）；
    2. **同键内容不一致** —— 同一个键配了不同的提交内容，说明上游把两版
       首页混成了一个键，必须人工拆开；
    3. **已拒收的键不得复用** —— 平台已明确拒收，修正后必须走新的提交
       版本，而不是拿同一个键再撞一次。
    """

    def __init__(
        self,
        message: str,
        *,
        key: str = "",
        reason: str = "",
        **context: Any,
    ) -> None:
        super().__init__(
            message,
            code=ErrorCode.IDEMPOTENCY_KEY_CONFLICT,
            key=key,
            reason=reason,
            **context,
        )
        self.reason = reason


class StoreError(ExtractionError):
    """本机存储出错（E1401 库不可用 / E1402 表结构非法 / E1403 缺住院号）。

    存储是审计链的最后一环：审计行落了库，质控岗与内审才追得到「这一栏为什么
    填成这个」。因此存储出错必须**显式报出来**，不能悄悄跳过 —— 跳过意味着
    这一栏的来路没被记下，而台账上看不出来（少了一行与「本来就没有」是两件事）。

    三类现场各带一个码：

    1. **E1401 库不可用** —— 目录不可写、库文件损坏、磁盘满、只读介质；
    2. **E1402 表结构非法** —— 库被手工改过，或版本升级后旧表缺列；
    3. **E1403 缺住院号** —— 没有权威主键的行不许落库（否则查不回去）。
    """

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.STORE_DB_UNAVAILABLE,
        **context: Any,
    ) -> None:
        super().__init__(code, message, **context)
        self.code = code


class StateTransitionError(ExtractionError):
    """状态迁移被拒（E4001 非法迁移 / E4002 未知状态）。

    非法迁移必须**显式被拒并说清理由**：静默忽略一次非法迁移，等于让状态
    与实际业务事实悄悄分叉 —— 到质控岗追问「这一栏为什么是空的」时，已经
    没人说得清是哪一步走岔的。因此异常上带着当前态、目标态、当前态允许的
    目标态清单，以及这一条被拒的具体原因。
    """

    def __init__(
        self,
        message: str,
        *,
        current: str = "",
        target: str = "",
        allowed: Optional[list[str]] = None,
        scope: str = "",
        entity: str = "",
        code: ErrorCode = ErrorCode.STATE_TRANSITION_ILLEGAL,
        **extra: Any,
    ) -> None:
        super().__init__(
            code,
            message,
            current=current,
            target=target,
            allowed=list(allowed or []),
            scope=scope,
            entity=entity,
            **extra,
        )
        self.current = current
        self.target = target
        self.allowed = list(allowed or [])
        self.scope = scope
        self.entity = entity


class StatePreconditionError(StateTransitionError):
    """迁移合法但前置条件不满足（E4003）。

    与「非法迁移」分开：``candidate → confirmed`` 在迁移表里是合法边，
    但字段值为空、或三态是 failed、或没有确认人，迁移表本身拦不住 ——
    这类要靠守卫拦，并说清缺哪一条。
    """

    def __init__(
        self,
        message: str,
        *,
        current: str = "",
        target: str = "",
        allowed: Optional[list[str]] = None,
        scope: str = "",
        entity: str = "",
        requirement: str = "",
        **extra: Any,
    ) -> None:
        super().__init__(
            message,
            current=current,
            target=target,
            allowed=allowed,
            scope=scope,
            entity=entity,
            code=ErrorCode.STATE_PRECONDITION_FAILED,
            requirement=requirement,
            **extra,
        )
        self.requirement = requirement
