"""取数适配层②：HIS 只读视图（只读 SQL + 五类失败路径）。

院内信息科最常见的一路：HIS 侧开一组**只读视图**，病案室按住院号取数。
本模块按 PEP 249（DB-API 2.0）写，与具体数据库无关：

- 驱动按 DSN 协议头选择（``oracle`` / ``postgresql`` / ``mysql`` / ``sqlserver`` / ``sqlite``）；
- 凭据只从环境变量读（``CF_HIS_DSN`` / ``CF_HIS_USER`` / ``CF_HIS_PASSWORD``），
  代码里不出现任何连接串字面量，DSN 里也不许带账号口令；
- 只发 SELECT：视图名与列名来自映射表，对不上就报错，不猜、不补、不从残缺视图推断。

五类失败各给明确错误码（口径见 ``docs/integration/error-codes.md``）：

| 现场 | 错误码 | 判定依据 |
|---|---|---|
| 连不上 | ``E1101`` | 连接阶段抛错（库不存在 / 主机不可达 / 连接被拒） |
| 字段改名 | ``E1003`` | 视图实际列与必备列不符 → 整源 failed，缺失列名随错返回 |
| 只读账号无权限 | ``E1102`` | 驱动报 insufficient privileges / permission denied / not authorized |
| 字符集非 UTF-8 | ``E1103`` | 会话字符集探测结果不在 UTF-8 家族，或字节列严格解码失败 |
| 查询超时 | ``E1104`` | 语句超过 ``CF_HIS_QUERY_TIMEOUT`` 被中断 |

单源失败不中断整单：某一视图失败，其余视图继续取材，失败来源在
``CasePackage.source_results`` 与 warnings 里可查，与「来源中确无」严格分开。
"""

from __future__ import annotations

import importlib
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import parse_qsl, unquote, urlsplit
from urllib.request import pathname2url

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, StructuredTable, cell_text
from .base import BaseAdapter, filled_result, failure_result, missing_columns_result
from .field_map import FieldMap, ViewSpec, default_field_map, field_map_from_env

# —— 凭据位（全部来自环境变量，代码内无连接串字面量）——
ENV_DSN = "CF_HIS_DSN"
ENV_USER = "CF_HIS_USER"
ENV_PASSWORD = "CF_HIS_PASSWORD"
ENV_QUERY_TIMEOUT = "CF_HIS_QUERY_TIMEOUT"

DEFAULT_QUERY_TIMEOUT = 15.0


@dataclass(frozen=True)
class DriverSpec:
    """一个 DB-API 驱动方言的描述。

    ``charset_sql`` 是会话字符集探测语句；``charset_value_index`` 指明取结果第几列
    （MySQL 的 ``SHOW VARIABLES LIKE`` 返回两列）。``charset_sql`` 为空表示该方言
    没有统一探测语句，改由字节列严格 UTF-8 解码兜底。

    ``module`` 可以是模块名（运行时 ``importlib`` 导入），也可以是已导入的模块对象
    —— 后者用于在没有装对应驱动的机器上验证连接参数与 SQL 生成。
    """

    scheme: str
    module: Any
    quote: str = '"'
    charset_sql: str = ""
    charset_value_index: int = 0
    accepted_charsets: tuple[str, ...] = ("utf-8", "utf8")
    install_hint: str = ""


DRIVERS: dict[str, DriverSpec] = {
    "oracle": DriverSpec(
        scheme="oracle",
        module="oracledb",
        charset_sql=(
            "SELECT value FROM nls_database_parameters WHERE parameter = 'NLS_CHARACTERSET'"
        ),
        accepted_charsets=("al32utf8", "utf8", "utf-8"),
        install_hint="pip install oracledb",
    ),
    "postgresql": DriverSpec(
        scheme="postgresql",
        module="psycopg",
        charset_sql="SHOW server_encoding",
        accepted_charsets=("utf8", "utf-8"),
        install_hint="pip install 'psycopg[binary]'",
    ),
    "mysql": DriverSpec(
        scheme="mysql",
        module="pymysql",
        quote="`",
        charset_sql="SHOW VARIABLES LIKE 'character_set_results'",
        charset_value_index=1,
        accepted_charsets=("utf8", "utf8mb4", "utf-8"),
        install_hint="pip install pymysql",
    ),
    "sqlserver": DriverSpec(
        scheme="sqlserver",
        module="pyodbc",
        accepted_charsets=(),
        install_hint="pip install pyodbc",
    ),
    "sqlite": DriverSpec(
        scheme="sqlite",
        module="sqlite3",
        charset_sql="PRAGMA encoding",
        accepted_charsets=("utf-8", "utf8"),
    ),
}


@dataclass(frozen=True)
class HisViewConfig:
    """HIS 只读视图取数配置（凭据全部来自环境变量）。

    ``views`` 覆盖视图名，``column_maps`` 覆盖列名映射：换院区（视图名、列名不同）
    只改配置，不改本模块代码。

    ``field_map`` 是**外置映射表**（``config/adapter-field-map.json`` 一类）：
    换院区改表不改代码。表由 ``CF_ADAPTER_FIELD_MAP`` 指定；``views`` /
    ``column_maps`` 是代码内的一次性覆盖，优先级高于映射表。
    """

    dsn: str
    user: str
    password: str
    query_timeout: float = DEFAULT_QUERY_TIMEOUT
    views: Mapping[str, str] = field(default_factory=dict)
    column_maps: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    field_map: Optional[FieldMap] = None

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "HisViewConfig":
        env = os.environ if env is None else env
        missing = [
            name
            for name in (ENV_DSN, ENV_USER, ENV_PASSWORD)
            if not str(env.get(name, "")).strip()
        ]
        if missing:
            raise ExtractionError(
                ErrorCode.DB_CONFIG_INVALID,
                "HIS 只读视图配置缺失：凭据位必须由环境变量提供",
                missing=missing,
            )
        timeout_text = str(env.get(ENV_QUERY_TIMEOUT, "")).strip()
        timeout = DEFAULT_QUERY_TIMEOUT
        if timeout_text:
            try:
                timeout = float(timeout_text)
            except ValueError:
                raise ExtractionError(
                    ErrorCode.DB_CONFIG_INVALID,
                    "HIS 查询超时配置非法",
                    variable=ENV_QUERY_TIMEOUT,
                    value=timeout_text,
                ) from None
            if timeout <= 0:
                raise ExtractionError(
                    ErrorCode.DB_CONFIG_INVALID,
                    "HIS 查询超时配置必须为正数秒",
                    variable=ENV_QUERY_TIMEOUT,
                    value=timeout_text,
                )
        return cls(
            dsn=str(env[ENV_DSN]).strip(),
            user=str(env[ENV_USER]).strip(),
            password=str(env[ENV_PASSWORD]),
            query_timeout=timeout,
            field_map=field_map_from_env(env),
        )


#: 默认视图契约（随包映射表）。换院区改映射表，不改本模块代码。
VIEW_SPECS: tuple[ViewSpec, ...] = default_field_map().view_specs()


@dataclass(frozen=True)
class ParsedDsn:
    """DSN 解析结果：协议头 / 主机 / 端口 / 路径 / 附加参数。

    ``path`` 保留前导斜杠（sqlite 用绝对路径），``database`` 是不带斜杠的库名
    （oracle / postgresql / mysql 用服务名）。
    """

    scheme: str
    host: str = ""
    port: str = ""
    path: str = ""
    options: Mapping[str, str] = field(default_factory=dict)

    @property
    def database(self) -> str:
        """库名 / 服务名（不含前导斜杠）。"""
        return self.path.lstrip("/")


def parse_dsn(dsn: str) -> ParsedDsn:
    """解析 DSN。

    账号口令**不许**出现在 DSN 里（``user:pass@host`` 一律拒绝）：凭据只从
    ``CF_HIS_USER`` / ``CF_HIS_PASSWORD`` 读，避免连接串进日志、进版本库。
    """
    raw = (dsn or "").strip()
    if not raw:
        raise ExtractionError(ErrorCode.DB_CONFIG_INVALID, "HIS 数据源地址为空", variable=ENV_DSN)
    if "://" not in raw:
        raise ExtractionError(
            ErrorCode.DB_CONFIG_INVALID,
            "HIS 数据源地址缺少协议头（形如「协议头://主机:端口/库名」）",
            variable=ENV_DSN,
        )
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in DRIVERS:
        raise ExtractionError(
            ErrorCode.DB_CONFIG_INVALID,
            "不支持的 HIS 数据源协议",
            scheme=scheme,
            supported=sorted(DRIVERS),
        )
    netloc = parts.netloc
    if "@" in netloc:
        raise ExtractionError(
            ErrorCode.DB_CONFIG_INVALID,
            "HIS 数据源地址不得携带账号口令，凭据只从环境变量读",
            variable=ENV_DSN,
        )
    host, _, port = netloc.partition(":")
    options = {key: value for key, value in parse_qsl(parts.query)}
    return ParsedDsn(
        scheme=scheme,
        host=unquote(host),
        port=unquote(port),
        path=unquote(parts.path),
        options=options,
    )


# —— 错误分类 ——

SQLSTATE_TIMEOUT = {"57014"}
SQLSTATE_PERMISSION = {"42501"}
SQLSTATE_AUTH = {"28000"}
SQLSTATE_VIEW_MISSING = {"42P01"}
SQLSTATE_COLUMN_MISSING = {"42703"}
SQLSTATE_UNREACHABLE = {
    "08000",
    "08001",
    "08002",
    "08003",
    "08004",
    "08006",
    "08007",
    "08P01",
}

TIMEOUT_SIGNATURES = (
    "timeout",
    "timed out",
    "canceling statement",
    "query canceled",
    "statement timeout",
    "maximum statement execution time",
    "lock wait timeout",
    "ora-01013",
    "hyt00",
    "hyt01",
    "interrupted",
)
PERMISSION_SIGNATURES = (
    "insufficient privileges",
    "insufficient privilege",
    "permission denied",
    "access denied",
    "not authorized",
    "command denied",
    "ora-01031",
    "select command denied",
    "prohibited",
)
AUTH_SIGNATURES = (
    "invalid username",
    "invalid password",
    "authentication failed",
    "login failed",
    "ora-01017",
    "ora-28000",
    "password expired",
)
VIEW_MISSING_SIGNATURES = (
    "no such table",
    "no such view",
    "does not exist",
    "doesn't exist",
    "ora-00942",
    "invalid object name",
    "unknown table",
)
COLUMN_MISSING_SIGNATURES = (
    "no such column",
    "unknown column",
    "ora-00904",
    "invalid identifier",
)
CHARSET_SIGNATURES = (
    "illegal character",
    "invalid character",
    "ora-01756",
    "cannot decode",
    "codec can't",
    "incorrect string value",
)

#: 从驱动报错文本里捞出被改名的列名（信息科据此定位到具体列）。
MISSING_COLUMN_PATTERNS = (
    re.compile(r"no such column:\s*\"?([A-Za-z0-9_一-鿿]+)"),
    re.compile(r"unknown column\s+\"?([A-Za-z0-9_一-鿿]+)"),
    re.compile(r"ORA-00904:\s*\"([^\"]+)\""),
    re.compile(r"invalid identifier\s*\"([^\"]+)\""),
    re.compile(r"column\s+\"?([A-Za-z0-9_一-鿿]+)\"?\s+does not exist"),
)


def _sqlstate_of(error: BaseException) -> str:
    """取 SQLSTATE（psycopg 的 ``sqlstate``、pyodbc 的 args[0]）。"""
    for attr in ("sqlstate", "pgcode"):
        code = getattr(error, attr, None)
        if code:
            return str(code)
    args = getattr(error, "args", ())
    if args and isinstance(args[0], str):
        candidate = args[0].strip()
        if (
            len(candidate) == 5
            and candidate.isascii()
            and candidate.isalnum()
            and candidate.isupper()
        ):
            return candidate
    return ""


def missing_column_name(message: str) -> str:
    """从驱动报错文本里取出被改名的列名（取不到返回空串）。"""
    for pattern in MISSING_COLUMN_PATTERNS:
        match = pattern.search(message)
        if match:
            return match.group(1)
    return ""


def classify_db_error(
    error: BaseException,
    *,
    phase: str,
    source: str = "",
    sql: str = "",
    timed_out: bool = False,
) -> ExtractionError:
    """把驱动异常归一成带错误码的 ``ExtractionError``。

    判定顺序：SQLSTATE 优先（最精确），再落消息特征串，最后按阶段给默认码。
    ``phase`` 取 ``connect`` / ``session`` / ``query``——连接阶段默认「连不上」，
    查询阶段默认「查询失败」。``timed_out=True`` 表示本次异常确由语句超时触发，
    直接落超时码，不再猜消息文本。
    """
    message = str(error).strip()
    lowered = message.lower()
    sqlstate = _sqlstate_of(error)
    context: dict[str, Any] = {"source": source, "sqlstate": sqlstate}
    if sql:
        context["sql"] = sql[:200]

    def build(code: ErrorCode, detail: str, **extra: Any) -> ExtractionError:
        return ExtractionError(code, detail, **context, **extra)

    if timed_out:
        return build(ErrorCode.DB_QUERY_TIMEOUT, f"HIS 查询超时：{message}")

    if sqlstate in SQLSTATE_TIMEOUT:
        return build(ErrorCode.DB_QUERY_TIMEOUT, f"HIS 查询超时：{message}")
    if sqlstate in SQLSTATE_PERMISSION:
        return build(ErrorCode.DB_PERMISSION_DENIED, f"HIS 只读账号无权限：{message}")
    if sqlstate in SQLSTATE_AUTH:
        return build(ErrorCode.DB_AUTH_FAILED, f"HIS 账号或口令无效：{message}")
    if sqlstate in SQLSTATE_COLUMN_MISSING:
        name = missing_column_name(message)
        return build(
            ErrorCode.COLUMN_MISSING,
            f"HIS 视图字段改名：{message}",
            missing=[name] if name else [],
        )
    if sqlstate in SQLSTATE_VIEW_MISSING:
        return build(ErrorCode.DB_VIEW_NOT_FOUND, f"HIS 只读视图不存在：{message}")
    if sqlstate in SQLSTATE_UNREACHABLE:
        return build(ErrorCode.DB_UNREACHABLE, f"HIS 连不上：{message}")

    if any(sig in lowered for sig in TIMEOUT_SIGNATURES):
        return build(ErrorCode.DB_QUERY_TIMEOUT, f"HIS 查询超时：{message}")
    if any(sig in lowered for sig in AUTH_SIGNATURES):
        return build(ErrorCode.DB_AUTH_FAILED, f"HIS 账号或口令无效：{message}")
    if any(sig in lowered for sig in PERMISSION_SIGNATURES):
        return build(ErrorCode.DB_PERMISSION_DENIED, f"HIS 只读账号无权限：{message}")
    if any(sig in lowered for sig in COLUMN_MISSING_SIGNATURES):
        name = missing_column_name(message)
        return build(
            ErrorCode.COLUMN_MISSING,
            f"HIS 视图字段改名：{message}",
            missing=[name] if name else [],
        )
    if any(sig in lowered for sig in VIEW_MISSING_SIGNATURES):
        return build(ErrorCode.DB_VIEW_NOT_FOUND, f"HIS 只读视图不存在：{message}")
    if any(sig in lowered for sig in CHARSET_SIGNATURES):
        return build(ErrorCode.DB_CHARSET_NOT_UTF8, f"HIS 字符集非 UTF-8：{message}")

    if phase == "connect":
        return build(ErrorCode.DB_UNREACHABLE, f"HIS 连不上：{message}")
    if phase == "session":
        return build(ErrorCode.DB_QUERY_FAILED, f"HIS 会话初始化失败：{message}")
    return build(ErrorCode.DB_QUERY_FAILED, f"HIS 查询失败：{message}")


class _Deadline:
    """语句级截止时间（sqlite 用 progress handler 兜底超时）。"""

    def __init__(self) -> None:
        self.expires_at: Optional[float] = None

    def arm(self, seconds: float) -> None:
        self.expires_at = time.monotonic() + seconds

    def expired(self) -> bool:
        return self.expires_at is not None and time.monotonic() > self.expires_at


class HisViewAdapter(BaseAdapter):
    """HIS 只读视图取数适配器。

    产出与文件投递路径同一个 ``CasePackage``（见 ``adapters/base.py`` 的统一契约），
    三种取数形态的产出可在 conformance 测试里逐字段比对。
    """

    name = "his_view"
    source_kind = "his_view"

    def __init__(
        self,
        *,
        config: Optional[HisViewConfig] = None,
        env: Optional[Mapping[str, str]] = None,
        session_setup: Optional[Callable[[Any], None]] = None,
        drivers: Optional[Mapping[str, DriverSpec]] = None,
        field_map: Optional[FieldMap] = None,
    ) -> None:
        self._config = config
        self._env = env
        #: 连接建立后的会话加固钩子（如安装 SQLite authorizer、设置只读会话）。
        #: 院内信息科可在此挂自己的会话策略；测试用它复现「只读账号无权限」。
        self._session_setup = session_setup
        self._drivers = dict(drivers or DRIVERS)
        #: 外置字段名映射表（换院区改表不改代码）。为空时按环境变量取，
        #: 再取不到就用随包的默认表。
        self._field_map = field_map
        self._deadline = _Deadline()
        self._paramstyle = "qmark"
        self._timeout = DEFAULT_QUERY_TIMEOUT

    # —— 对外入口 ——

    def fetch(self, **params: Any) -> CasePackage:
        """按住院号取一份住院病历包。"""
        inpatient_no = str(params.get("inpatient_no") or "").strip()
        if not inpatient_no:
            raise ExtractionError(
                ErrorCode.DB_CONFIG_INVALID,
                "HIS 取数缺少住院号（inpatient_no）",
            )
        config = self._config or HisViewConfig.from_env(self._env)
        self._timeout = config.query_timeout
        view_specs = self._view_specs(config)
        parsed = parse_dsn(config.dsn)
        driver_spec = self._drivers.get(parsed.scheme)
        if driver_spec is None:
            raise ExtractionError(
                ErrorCode.DB_CONFIG_INVALID,
                "不支持的 HIS 数据源协议",
                scheme=parsed.scheme,
                supported=sorted(self._drivers),
            )
        module = self._import_driver(driver_spec)
        self._paramstyle = str(getattr(module, "paramstyle", "qmark") or "qmark")
        connection = self._connect(module, driver_spec, parsed, config)
        try:
            self._session_setup_once(connection, driver_spec, config)
            self._check_charset(connection, driver_spec, config)
            return self._collect(connection, driver_spec, config, inpatient_no, view_specs)
        finally:
            self._close(connection)

    def _view_specs(self, config: HisViewConfig) -> tuple[ViewSpec, ...]:
        """本次取数用的视图契约。

        优先级：适配器显式给的映射表 → 配置里的映射表 → 环境变量指的映射表 →
        随包默认表。映射表只换「本院叫什么」，不换「这一类来源要哪些字段」。
        """
        field_map = self._field_map or config.field_map
        if field_map is None:
            field_map = field_map_from_env(self._env)
        specs = field_map.view_specs()
        if not specs:
            raise ExtractionError(
                ErrorCode.FIELD_MAP_INVALID,
                "字段名映射表里没有任何视图契约",
                campus=field_map.campus,
                version=field_map.version,
            )
        return specs

    # —— 连接 ——

    def _import_driver(self, spec: DriverSpec) -> Any:
        if not isinstance(spec.module, str):
            # 已导入的模块对象：用于在没有装对应驱动的机器上验证连接参数与 SQL 生成。
            return spec.module
        try:
            return importlib.import_module(spec.module)
        except ImportError:
            raise ExtractionError(
                ErrorCode.DB_CONFIG_INVALID,
                "缺少数据库驱动模块",
                module=spec.module,
                hint=spec.install_hint,
            ) from None

    def _connect(
        self,
        module: Any,
        spec: DriverSpec,
        parsed: ParsedDsn,
        config: HisViewConfig,
    ) -> Any:
        kwargs = self._connect_kwargs(module, spec, parsed, config)
        try:
            return module.connect(**kwargs)
        except ExtractionError:
            raise
        except Exception as err:  # 连接阶段异常 → 连不上 / 权限 / 口令
            raise classify_db_error(err, phase="connect", source="连接") from err

    def _connect_kwargs(
        self,
        module: Any,
        spec: DriverSpec,
        parsed: ParsedDsn,
        config: HisViewConfig,
    ) -> dict[str, Any]:
        if spec.scheme == "oracle":
            target = parsed.host
            if parsed.port:
                target = f"{target}:{parsed.port}"
            if parsed.database:
                target = f"{target}/{parsed.database}"
            return {"user": config.user, "password": config.password, "dsn": target}
        if spec.scheme == "postgresql":
            return {
                "host": parsed.host,
                "port": parsed.port or "5432",
                "dbname": parsed.database,
                "user": config.user,
                "password": config.password,
            }
        if spec.scheme == "mysql":
            return {
                "host": parsed.host,
                "port": int(parsed.port or 3306),
                "database": parsed.database,
                "user": config.user,
                "password": config.password,
                "charset": "utf8mb4",
            }
        if spec.scheme == "sqlserver":
            driver_name = parsed.options.get("driver", "")
            if not driver_name:
                raise ExtractionError(
                    ErrorCode.DB_CONFIG_INVALID,
                    "SQL Server 数据源缺少 ODBC 驱动名（?driver={...}）",
                    variable=ENV_DSN,
                )
            server = f"{parsed.host},{parsed.port}" if parsed.port else parsed.host
            parts = [f"DRIVER={{{driver_name}}}", f"SERVER={server}"]
            if parsed.database:
                parts.append(f"DATABASE={parsed.database}")
            return {
                "connection_string": ";".join(parts) + ";",
                "user": config.user,
                "password": config.password,
            }
        # sqlite：只读打开（mode=ro），文件不存在由驱动报错，不静默建库
        path = parsed.path or parsed.host
        if not path:
            raise ExtractionError(
                ErrorCode.DB_CONFIG_INVALID,
                "SQLite 数据源缺少数据库文件路径",
                variable=ENV_DSN,
            )
        return {
            "database": f"file:{pathname2url(os.path.abspath(path))}?mode=ro",
            "uri": True,
            "timeout": config.query_timeout,
        }

    def _session_setup_once(
        self,
        connection: Any,
        spec: DriverSpec,
        config: HisViewConfig,
    ) -> None:
        """会话加固：装语句超时 + 跑调用方钩子。"""
        try:
            if spec.scheme == "sqlite":
                connection.set_progress_handler(
                    lambda: 1 if self._deadline.expired() else 0, 1000
                )
            elif spec.scheme == "postgresql":
                self._execute_raw(
                    connection,
                    spec,
                    f"SET statement_timeout = {int(config.query_timeout * 1000)}",
                )
            elif spec.scheme == "mysql":
                self._execute_raw(
                    connection,
                    spec,
                    f"SET SESSION max_execution_time = {int(config.query_timeout * 1000)}",
                )
            elif spec.scheme == "oracle":
                connection.call_timeout = int(config.query_timeout * 1000)
            if self._session_setup is not None:
                self._session_setup(connection)
        except ExtractionError:
            raise
        except Exception as err:
            raise classify_db_error(err, phase="session", source="会话初始化") from err

    def _check_charset(
        self,
        connection: Any,
        spec: DriverSpec,
        config: HisViewConfig,
    ) -> None:
        """探测会话字符集；不是 UTF-8 家族就停手，避免写出乱码首页。"""
        if not spec.charset_sql:
            return
        rows = self._query_rows(connection, spec, spec.charset_sql, None, source="字符集探测")
        if not rows:
            return
        row = rows[0]
        index = spec.charset_value_index
        value = row[index] if index < len(row) else row[-1]
        charset = cell_text(value)
        if not charset:
            return
        normalized = charset.strip().lower().replace("_", "-")
        accepted = {item.lower().replace("_", "-") for item in spec.accepted_charsets}
        if normalized not in accepted:
            raise ExtractionError(
                ErrorCode.DB_CHARSET_NOT_UTF8,
                "HIS 会话字符集不是 UTF-8，中文与生僻字会乱码，拒绝取材",
                charset=charset,
                accepted=sorted(spec.accepted_charsets),
                probe=spec.charset_sql,
            )

    # —— 取数 ——

    def _collect(
        self,
        connection: Any,
        spec: DriverSpec,
        config: HisViewConfig,
        inpatient_no: str,
        view_specs: tuple[ViewSpec, ...] = VIEW_SPECS,
    ) -> CasePackage:
        package = CasePackage(source_kind=self.source_kind)
        for view_spec in view_specs:
            view_name = config.views.get(view_spec.name, view_spec.view)
            try:
                table = self._fetch_view(
                    connection, spec, view_spec, view_name, inpatient_no, config
                )
            except ExtractionError as err:
                self._record_failure(package, view_spec, view_name, err)
                continue
            package.tables.append(table)
            package.source_results.append(
                filled_result(view_spec.name, row_count=len(table.rows))
            )
        self._fill_registration(package)
        return package

    def _record_failure(
        self,
        package: CasePackage,
        view_spec: ViewSpec,
        view_name: str,
        error: ExtractionError,
    ) -> None:
        """登记一个失败来源：整源 failed + 缺失列名随错返回，不从残缺视图推断。"""
        missing = [str(name) for name in (error.context.get("missing") or [])]
        code = error.code.value if isinstance(error.code, ErrorCode) else str(error.code)
        table = StructuredTable(
            name=view_spec.name,
            doc_id=view_name,
            status="failed",
            missing_columns=missing,
        )
        table.notes.append(f"[{code}] {error.message}")
        package.tables.append(table)
        if code == ErrorCode.COLUMN_MISSING.value and missing:
            result = missing_columns_result(view_spec.name, missing, message=error.message)
        else:
            result = failure_result(view_spec.name, code, error.message)
        package.source_results.append(result)
        package.warnings.append(f"[{code}] {view_spec.name}：{error.message}")

    def _column_pairs(self, view_spec: ViewSpec, config: HisViewConfig) -> list[tuple[str, str]]:
        """（内部列名, 库内列名）对照：默认取视图契约，可由院区映射覆盖。"""
        override = config.column_maps.get(view_spec.name, {})
        return [
            (internal, override.get(internal, view_spec.db_column(internal)))
            for internal, _ in view_spec.columns
        ]

    def _fetch_view(
        self,
        connection: Any,
        spec: DriverSpec,
        view_spec: ViewSpec,
        view_name: str,
        inpatient_no: str,
        config: HisViewConfig,
    ) -> StructuredTable:
        """取一个视图：先探列名（确认没被改名），再取行。"""
        quote = spec.quote
        pairs = self._column_pairs(view_spec, config)
        probe_sql = f"SELECT * FROM {quote}{view_name}{quote} WHERE 1 = 0"
        available = self._describe(connection, spec, probe_sql, source=view_spec.name)
        internal_by_db = {db_name: internal for internal, db_name in pairs}
        internal_present = {
            internal_by_db[name] for name in available if name in internal_by_db
        }
        missing_required = [c for c in view_spec.required_all if c not in internal_present]
        if missing_required:
            raise ExtractionError(
                ErrorCode.COLUMN_MISSING,
                f"{view_spec.name} 视图字段改名，缺列：{'、'.join(missing_required)}；"
                "该来源整源 failed，不从残缺视图推断任何值",
                source=view_spec.name,
                view=view_name,
                missing=missing_required,
                available=sorted(available),
            )
        missing_optional = [c for c in view_spec.optional if c not in internal_present]

        selected = [(internal, db) for internal, db in pairs if db in available]
        if not selected:
            raise ExtractionError(
                ErrorCode.COLUMN_MISSING,
                f"{view_spec.name} 视图没有可识别的列",
                source=view_spec.name,
                view=view_name,
                available=sorted(available),
            )
        select_list = ", ".join(f"{quote}{db_name}{quote}" for _, db_name in selected)
        key_db = dict(pairs).get(view_spec.key_column, view_spec.key_column)
        placeholder = self._placeholder(self._paramstyle, "inpatient_no")
        sql = (
            f"SELECT {select_list} FROM {quote}{view_name}{quote} "
            f"WHERE {quote}{key_db}{quote} = {placeholder}"
        )
        rows = self._query_rows(connection, spec, sql, inpatient_no, source=view_spec.name)

        table = StructuredTable(
            name=view_spec.name,
            doc_id=view_name,
            columns=[internal for internal, _ in selected],
        )
        for index, raw_row in enumerate(rows, start=1):
            record: dict[str, Any] = {}
            for (internal, _), value in zip(selected, raw_row):
                record[internal] = self._cell(value, view_spec.name)
            record["__meta__"] = {
                "table_name": view_spec.name,
                "doc_id": view_name,
                "row_no": index,
            }
            table.rows.append(record)
        if missing_optional:
            table.notes.append(
                f"视图缺可选列：{'、'.join(missing_optional)}（对应首页字段不产出，不算整源失败）"
            )
        return table

    def _fill_registration(self, package: CasePackage) -> None:
        """从住院登记来源回填住院号 / 病案号 / 入出院时间。"""
        table = package.table_by_name("住院登记")
        if table is None or table.status != "filled" or not table.rows:
            if table is None:
                package.warnings.append("HIS 住院登记来源缺失，住院登记信息留空")
            return
        row = table.rows[0]
        package.inpatient_no = package.inpatient_no or str(row.get("住院号") or "").strip()
        package.case_no = package.case_no or str(row.get("病案号") or "").strip()
        package.admission_time = package.admission_time or str(row.get("入院时间") or "").strip()
        package.discharge_time = package.discharge_time or str(row.get("出院时间") or "").strip()

    def _cell(self, value: Any, source: str) -> str:
        """单元格取值转文本；字节列按 UTF-8 严格解码，解不动就是字符集问题。"""
        if isinstance(value, (bytes, bytearray, memoryview)):
            try:
                return bytes(value).decode("utf-8")
            except UnicodeDecodeError as err:
                raise ExtractionError(
                    ErrorCode.DB_CHARSET_NOT_UTF8,
                    f"HIS 返回的字节内容不是 UTF-8：{source}",
                    source=source,
                    detail=str(err),
                ) from err
        return cell_text(value)

    # —— 底层执行 ——

    def _describe(
        self,
        connection: Any,
        spec: DriverSpec,
        sql: str,
        *,
        source: str,
    ) -> list[str]:
        """取结果集列名（``cursor.description``）——字段改名就靠它发现。"""
        self._deadline.arm(self._timeout)
        cursor = connection.cursor()
        try:
            self._execute(cursor, sql, None)
            description = cursor.description or []
            return [str(item[0]) for item in description]
        except ExtractionError:
            raise
        except Exception as err:
            timed_out = self._deadline.expired()
            raise classify_db_error(
                err, phase="query", source=source, sql=sql, timed_out=timed_out
            ) from err
        finally:
            self._close_cursor(cursor)

    def _execute_raw(
        self,
        connection: Any,
        spec: DriverSpec,
        sql: str,
        params: Optional[Sequence[Any]] = None,
    ) -> list[tuple[Any, ...]]:
        return self._query_rows(connection, spec, sql, params, source="会话初始化")

    def _query_rows(
        self,
        connection: Any,
        spec: DriverSpec,
        sql: str,
        params: Optional[Any],
        *,
        source: str,
    ) -> list[tuple[Any, ...]]:
        """执行一条 SELECT 并取回全部行。

        超时语义：sqlite 走 progress handler 主动中断；其余方言由会话级
        ``statement_timeout`` / ``call_timeout`` / ``max_execution_time`` 兜底。
        """
        self._deadline.arm(self._timeout)
        cursor = connection.cursor()
        try:
            self._execute(cursor, sql, self._bind(params))
            rows = cursor.fetchall()
        except ExtractionError:
            raise
        except Exception as err:
            timed_out = self._deadline.expired()
            raise classify_db_error(
                err, phase="query", source=source, sql=sql, timed_out=timed_out
            ) from err
        finally:
            self._close_cursor(cursor)
        return list(rows or [])

    @staticmethod
    def _execute(cursor: Any, sql: str, params: Optional[Any]) -> None:
        """执行语句；无参数时不传参元组（部分驱动不接受 ``None`` 参数）。"""
        if params is None:
            cursor.execute(sql)
        else:
            cursor.execute(sql, params)

    def _bind(self, params: Optional[Any]) -> Any:
        """按驱动参数风格绑定查询参数。

        单值必须包成**元组**：直接传字符串会被驱动当成字符序列逐个绑定
        （住院号 9 个字 → 9 个占位符 → "Incorrect number of bindings"）。
        """
        if params is None:
            return None
        if self._paramstyle in {"named", "pyformat"}:
            return {"inpatient_no": params}
        return (params,)

    @staticmethod
    def _placeholder(paramstyle: str, name: str) -> str:
        if paramstyle == "named":
            return f":{name}"
        if paramstyle == "pyformat":
            return f"%({name})s"
        if paramstyle == "numeric":
            return ":1"
        return "?"

    @staticmethod
    def _close_cursor(cursor: Any) -> None:
        try:
            cursor.close()
        except Exception:  # pragma: no cover - 驱动差异，关闭失败不影响结果
            pass

    @staticmethod
    def _close(connection: Any) -> None:
        try:
            connection.close()
        except Exception:  # pragma: no cover - 关闭失败不影响取数结果
            pass


def load_his_case_pack(
    inpatient_no: str,
    *,
    config: Optional[HisViewConfig] = None,
    env: Optional[Mapping[str, str]] = None,
    session_setup: Optional[Callable[[Any], None]] = None,
    field_map: Optional[FieldMap] = None,
) -> CasePackage:
    """按住院号从 HIS 只读视图取一份住院病历包。"""
    adapter = HisViewAdapter(
        config=config,
        env=env,
        session_setup=session_setup,
        field_map=field_map,
    )
    return adapter.fetch(inpatient_no=inpatient_no)
