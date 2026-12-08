"""三适配器一致性 conformance 与失败路径矩阵的共享夹具（测试数据层）。

本模块只做一件事：把**同一个病例**摆成三种取数形态，让三条路各自取一遍，
然后逐字段比。

三种形态：

1. **文件投递** —— 病案室收到的一包文件（结构化导出表 + 住院登记表 + 医嘱执行表
   + 三份报告文书）；
2. **HIS 只读视图** —— 同一病例的四个只读视图；
3. **LIS·PACS 报告接口** —— 同一病例的三类报告正文。

外加一套**示范院区 B**：视图名、导出表头列名、报告接口字段名全换一套，
用来验证「换院区只改映射表，不改适配器代码」。

数据是手写的脱敏教学样例（与 ``tests/fixtures/case_pack_demo/`` 同一病例口径），
不是从规则生成器产出的，也不参与金标准判定。
"""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlsplit

from frontpage_fill.models import CasePackage, cell_text

# —— 同一病例的规范内容（三路共用）——

INPATIENT_NO = "住院号示例-001"
CASE_NO = "病案号示例-001"
ADMISSION_TIME = "2026-03-02 09:20"
DISCHARGE_TIME = "2026-03-11 11:05"
SEX = "男"
AGE = "47"
DEPT = "普通外科"

#: （诊断类型, 诊断名称, 诊断代码, 入院病情）
DIAGNOSIS_ROWS = (
    ("主要诊断", "急性化脓性阑尾炎（穿孔性）", "K35.9", "有"),
    ("其他诊断", "急性化脓性腹膜炎", "K35.9", "有"),
    ("其他诊断", "高血压 3 级（极高危）", "I10.05", ""),
)

#: （手术名称, 手术代码, 手术日期, 主要标识, 麻醉方式）
OPERATION_ROW = ("腹腔镜下阑尾切除术", "47.07", "2026-03-03", "1", "全身麻醉")

#: （医嘱类别, 医嘱内容, 执行时间, 执行状态, 主要标识）
ORDER_ROWS = (
    ("手术", "腹腔镜下阑尾切除术", "2026-03-03 10:30", "已执行", "1"),
    ("出院", "转院至第一人民医院", "2026-03-11 09:00", "已执行", ""),
)

#: 报告类型 → 报告正文（三份文书与三个接口回包共用同一段文字）
REPORT_TEXTS = {
    "病理": "病理报告：阑尾切除标本，镜下见急性化脓性阑尾炎（穿孔性），中性粒细胞弥漫浸润。",
    "检验": "检验报告：白细胞 16.8×10^9/L，中性粒细胞百分比 88.4%。",
    "影像": "影像报告：阑尾区积液，管壁增厚。",
}

#: 报告类型 → 检查号
REPORT_EXAM_NOS = {"病理": "EX-P-001", "检验": "EX-L-001", "影像": "EX-I-001"}

#: 报告类型 → 文书类型（文件投递按文件名认，报告接口按类型拼）
REPORT_DOC_TYPES = {kind: f"{kind}报告" for kind in REPORT_TEXTS}

#: 报告接口令牌（测试替身，非真实凭据）。
REPORT_TOKEN = "report-token-not-a-real-secret"


# —— 期望内容（比对的基准）——


def _expected_registration() -> dict[str, str]:
    return {
        "住院号": INPATIENT_NO,
        "病案号": CASE_NO,
        "入院时间": ADMISSION_TIME,
        "出院时间": DISCHARGE_TIME,
    }


EXPECTED_DIAGNOSES = sorted(
    (diag_type, name, code) for diag_type, name, code, _ in DIAGNOSIS_ROWS
)
EXPECTED_OPERATIONS = sorted(
    [(OPERATION_ROW[0], OPERATION_ROW[1], OPERATION_ROW[2], OPERATION_ROW[3])]
)
EXPECTED_ORDERS = sorted(
    (category, content, exec_time, status, flag) for category, content, exec_time, status, flag in ORDER_ROWS
)
EXPECTED_DOCUMENTS = {REPORT_DOC_TYPES[kind]: text for kind, text in REPORT_TEXTS.items()}
EXPECTED_REPORTS = {REPORT_EXAM_NOS[kind]: REPORT_TEXTS[kind] for kind in REPORT_TEXTS}

#: 结构化来源（住院登记 / 出院诊断 / 手术操作 / 医嘱执行）的可比内容。
STRUCTURED_KEYS = ("registration", "diagnoses", "operations", "orders")


def expected_view(route: str) -> dict[str, Any]:
    """某一取数形态**应该**取到的内容（基准，不是实现算出来的）。"""
    if route == "file_drop":
        return {
            "registration": _expected_registration(),
            "diagnoses": EXPECTED_DIAGNOSES,
            "operations": EXPECTED_OPERATIONS,
            "orders": EXPECTED_ORDERS,
            "documents": EXPECTED_DOCUMENTS,
            "reports": {},
        }
    if route == "his_view":
        return {
            "registration": _expected_registration(),
            "diagnoses": EXPECTED_DIAGNOSES,
            "operations": EXPECTED_OPERATIONS,
            "orders": EXPECTED_ORDERS,
            "documents": {},
            "reports": {},
        }
    if route == "report_api":
        return {
            # 报告接口这一路不承载住院登记与结构化来源（那是另两路的事）
            "registration": {"住院号": INPATIENT_NO, "病案号": "", "入院时间": "", "出院时间": ""},
            "diagnoses": [],
            "operations": [],
            "orders": [],
            "documents": EXPECTED_DOCUMENTS,
            "reports": EXPECTED_REPORTS,
        }
    raise ValueError(f"未知取数形态：{route}")


# —— 投影：把病历包压成「可比内容」——


def project(package: CasePackage) -> dict[str, Any]:
    """把一份病历包投影成可比内容。

    投影掉来源形态的包装（表名、doc_id、行号），只留业务内容：三条路取的是
    同一个病例，比的应该是内容，不是包装。取值口径统一走 ``models.cell_text``，
    空值统一成空串（不写 ``None``）。
    """
    diagnoses: list[tuple[str, str, str]] = []
    operations: list[tuple[str, str, str, str]] = []
    orders: list[tuple[str, str, str, str, str]] = []
    for table in package.tables:
        if table.status != "filled":
            continue
        for row in table.rows:
            diag_name = cell_text(row.get("诊断名称"))
            if diag_name:
                diagnoses.append(
                    (
                        cell_text(row.get("诊断类型")),
                        diag_name,
                        cell_text(row.get("诊断代码")),
                    )
                )
            op_name = cell_text(row.get("手术名称"))
            if op_name:
                operations.append(
                    (
                        op_name,
                        cell_text(row.get("手术代码")),
                        cell_text(row.get("手术日期")),
                        cell_text(row.get("主要标识")),
                    )
                )
            order_content = cell_text(row.get("医嘱内容"))
            if order_content:
                orders.append(
                    (
                        cell_text(row.get("医嘱类别")),
                        order_content,
                        cell_text(row.get("执行时间")),
                        cell_text(row.get("执行状态")),
                        cell_text(row.get("主要标识")),
                    )
                )
    return {
        "registration": {
            "住院号": package.inpatient_no,
            "病案号": package.case_no,
            "入院时间": package.admission_time,
            "出院时间": package.discharge_time,
        },
        "diagnoses": sorted(diagnoses),
        "operations": sorted(operations),
        "orders": sorted(orders),
        "documents": {doc.doc_type: doc.text for doc in package.documents},
        "reports": {str(r.get("exam_no", "")): str(r.get("report_text", "")) for r in package.reports},
    }


def structure_signature(package: CasePackage) -> dict[str, Any]:
    """内部结构签名：同一结构，不因取数形态而变。

    只记**字段名**（不记内容），因为结构一致性与内容一致性是两件事：
    三路产出的顶层字段名必须完全一样；某一路没带的那类元素，其字段名由
    另一路的同类元素担保。
    """
    return {
        "package_fields": sorted(package.to_dict().keys()),
        "document_fields": sorted({key for doc in package.documents for key in doc.to_dict()}),
        "table_fields": sorted({key for table in package.tables for key in table.to_dict()}),
        "source_result_fields": sorted(
            {key for result in package.source_results for key in result.to_dict()}
        ),
        "report_fields": sorted({key for report in package.reports for key in report}),
    }


# —— 文件投递形态 ——


def build_file_pack(target: Path) -> Path:
    """文件投递形态的病历包（默认院区：规范列名）。

    四份来源各按各的来：住院登记（专属表）/ 医嘱执行（专属表）/
    住院病案首页导出表（共享表，承载诊断与手术）/ 三份报告文书。
    """
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)

    with (target / "住院登记.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["住院号", "病案号", "入院时间", "出院时间", "性别", "年龄", "科室"])
        writer.writerow([INPATIENT_NO, CASE_NO, ADMISSION_TIME, DISCHARGE_TIME, SEX, AGE, DEPT])

    with (target / "医嘱执行.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["医嘱类别", "医嘱内容", "执行时间", "执行状态", "主要标识"])
        for row in ORDER_ROWS:
            writer.writerow(list(row))

    columns = [
        "住院号",
        "病案号",
        "诊断类型",
        "诊断名称",
        "诊断代码",
        "入院病情",
        "手术名称",
        "手术代码",
        "手术日期",
        "主要标识",
    ]
    rows: list[list[str]] = []
    for diag_type, diag_name, diag_code, condition in DIAGNOSIS_ROWS:
        rows.append(
            [INPATIENT_NO, CASE_NO, diag_type, diag_name, diag_code, condition, "", "", "", ""]
        )
    rows.append(
        [
            INPATIENT_NO,
            CASE_NO,
            "",
            "",
            "",
            "",
            OPERATION_ROW[0],
            OPERATION_ROW[1],
            OPERATION_ROW[2],
            OPERATION_ROW[3],
        ]
    )
    with (target / "住院病案首页（结构化导出）.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)

    for kind, text in REPORT_TEXTS.items():
        (target / f"{kind}报告.txt").write_text(text, encoding="utf-8")
    return target


def build_file_pack_campus_b(target: Path) -> Path:
    """示范院区 B 的文件投递形态：导出表头列名全换一套（文件名列不变）。

    文件名仍按院内约定叫「住院登记.csv」等 —— 换院区换的是**列名**，不是病案室
    投递时起的文件名（表名识别口径见 ``adapters/file_drop.py``）。
    """
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)

    with (target / "住院登记.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["IP_NO", "CASE_NO", "ADMIT_TIME", "DISCHARGE_TIME", "SEX", "AGE", "DEPT"])
        writer.writerow([INPATIENT_NO, CASE_NO, ADMISSION_TIME, DISCHARGE_TIME, SEX, AGE, DEPT])

    with (target / "医嘱执行.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["ORDER_CATEGORY", "ORDER_CONTENT", "EXEC_TIME", "EXEC_STATUS", "PRIMARY_FLAG"])
        for row in ORDER_ROWS:
            writer.writerow(list(row))

    columns = [
        "IP_NO",
        "CASE_NO",
        "DIAG_TYPE",
        "DIAG_NAME",
        "DIAG_CODE",
        "ADMI_CONDITION",
        "OP_NAME",
        "OP_CODE",
        "OP_DATE",
        "PRIMARY_FLAG",
    ]
    rows: list[list[str]] = []
    for diag_type, diag_name, diag_code, condition in DIAGNOSIS_ROWS:
        rows.append(
            [INPATIENT_NO, CASE_NO, diag_type, diag_name, diag_code, condition, "", "", "", ""]
        )
    rows.append(
        [
            INPATIENT_NO,
            CASE_NO,
            "",
            "",
            "",
            "",
            OPERATION_ROW[0],
            OPERATION_ROW[1],
            OPERATION_ROW[2],
            OPERATION_ROW[3],
        ]
    )
    with (target / "住院病案首页（结构化导出）.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)

    for kind, text in REPORT_TEXTS.items():
        (target / f"{kind}报告.txt").write_text(text, encoding="utf-8")
    return target


# —— HIS 只读视图形态 ——


def build_his_db(path: Path) -> Path:
    """默认院区的 HIS 只读视图库（真实 SQLite 文件）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE T_HIS_ADMISSION (住院号 TEXT, 病案号 TEXT, 入院时间 TEXT, "
            "出院时间 TEXT, 性别 TEXT, 年龄 TEXT, 科室 TEXT)"
        )
        conn.execute(
            "INSERT INTO T_HIS_ADMISSION VALUES (?,?,?,?,?,?,?)",
            (INPATIENT_NO, CASE_NO, ADMISSION_TIME, DISCHARGE_TIME, SEX, AGE, DEPT),
        )
        conn.execute(
            "CREATE TABLE T_HIS_DIAGNOSIS (住院号 TEXT, 诊断类型 TEXT, 诊断名称 TEXT, "
            "诊断代码 TEXT, 入院病情 TEXT)"
        )
        for row in DIAGNOSIS_ROWS:
            conn.execute(
                "INSERT INTO T_HIS_DIAGNOSIS VALUES (?,?,?,?,?)",
                (INPATIENT_NO, row[0], row[1], row[2], row[3] or None),
            )
        conn.execute(
            "CREATE TABLE T_HIS_OPERATION (住院号 TEXT, 手术名称 TEXT, 手术代码 TEXT, "
            "手术日期 TEXT, 主要标识 TEXT, 麻醉方式 TEXT)"
        )
        conn.execute(
            "INSERT INTO T_HIS_OPERATION VALUES (?,?,?,?,?,?)",
            (INPATIENT_NO, *OPERATION_ROW),
        )
        conn.execute(
            "CREATE TABLE T_HIS_ORDER_EXEC (住院号 TEXT, 医嘱类别 TEXT, 医嘱内容 TEXT, "
            "执行时间 TEXT, 执行状态 TEXT, 主要标识 TEXT)"
        )
        for row in ORDER_ROWS:
            conn.execute(
                "INSERT INTO T_HIS_ORDER_EXEC VALUES (?,?,?,?,?,?)",
                (INPATIENT_NO, *row),
            )
        conn.execute(
            "CREATE VIEW V_HIS_ADMISSION AS SELECT 住院号, 病案号, 入院时间, 出院时间, "
            "性别, 年龄, 科室 FROM T_HIS_ADMISSION"
        )
        conn.execute(
            "CREATE VIEW V_HIS_DIAGNOSIS AS SELECT 住院号, 诊断类型, 诊断名称, 诊断代码, "
            "入院病情 FROM T_HIS_DIAGNOSIS"
        )
        conn.execute(
            "CREATE VIEW V_HIS_OPERATION AS SELECT 住院号, 手术名称, 手术代码, 手术日期, "
            "主要标识, 麻醉方式 FROM T_HIS_OPERATION"
        )
        conn.execute(
            "CREATE VIEW V_HIS_ORDER_EXEC AS SELECT 住院号, 医嘱类别, 医嘱内容, 执行时间, "
            "执行状态, 主要标识 FROM T_HIS_ORDER_EXEC"
        )
        conn.commit()
    finally:
        conn.close()
    return path


def build_his_db_campus_b(path: Path) -> Path:
    """示范院区 B 的 HIS 只读视图库：视图名与列名全换一套。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE T_B_ADMISSION (IP_NO TEXT, CASE_NO TEXT, ADMIT_TIME TEXT, "
            "DISCHARGE_TIME TEXT, SEX TEXT, AGE TEXT, DEPT TEXT)"
        )
        conn.execute(
            "INSERT INTO T_B_ADMISSION VALUES (?,?,?,?,?,?,?)",
            (INPATIENT_NO, CASE_NO, ADMISSION_TIME, DISCHARGE_TIME, SEX, AGE, DEPT),
        )
        conn.execute(
            "CREATE TABLE T_B_DIAGNOSIS (IP_NO TEXT, DIAG_TYPE TEXT, DIAG_NAME TEXT, "
            "DIAG_CODE TEXT, ADMI_CONDITION TEXT)"
        )
        for row in DIAGNOSIS_ROWS:
            conn.execute(
                "INSERT INTO T_B_DIAGNOSIS VALUES (?,?,?,?,?)",
                (INPATIENT_NO, row[0], row[1], row[2], row[3] or None),
            )
        conn.execute(
            "CREATE TABLE T_B_OPERATION (IP_NO TEXT, OP_NAME TEXT, OP_CODE TEXT, "
            "OP_DATE TEXT, PRIMARY_FLAG TEXT, ANES TEXT)"
        )
        conn.execute(
            "INSERT INTO T_B_OPERATION VALUES (?,?,?,?,?,?)",
            (INPATIENT_NO, *OPERATION_ROW),
        )
        conn.execute(
            "CREATE TABLE T_B_ORDER_EXEC (IP_NO TEXT, ORDER_CATEGORY TEXT, ORDER_CONTENT TEXT, "
            "EXEC_TIME TEXT, EXEC_STATUS TEXT, PRIMARY_FLAG TEXT)"
        )
        for row in ORDER_ROWS:
            conn.execute(
                "INSERT INTO T_B_ORDER_EXEC VALUES (?,?,?,?,?,?)",
                (INPATIENT_NO, *row),
            )
        conn.execute(
            "CREATE VIEW V_B_ADMISSION AS SELECT IP_NO, CASE_NO, ADMIT_TIME, DISCHARGE_TIME, "
            "SEX, AGE, DEPT FROM T_B_ADMISSION"
        )
        conn.execute(
            "CREATE VIEW V_B_DIAGNOSIS AS SELECT IP_NO, DIAG_TYPE, DIAG_NAME, DIAG_CODE, "
            "ADMI_CONDITION FROM T_B_DIAGNOSIS"
        )
        conn.execute(
            "CREATE VIEW V_B_OPERATION AS SELECT IP_NO, OP_NAME, OP_CODE, OP_DATE, "
            "PRIMARY_FLAG, ANES FROM T_B_OPERATION"
        )
        conn.execute(
            "CREATE VIEW V_B_ORDER_EXEC AS SELECT IP_NO, ORDER_CATEGORY, ORDER_CONTENT, "
            "EXEC_TIME, EXEC_STATUS, PRIMARY_FLAG FROM T_B_ORDER_EXEC"
        )
        conn.commit()
    finally:
        conn.close()
    return path


def dsn_for(path: Path) -> str:
    """库文件路径 → 适配器认的 DSN（协议头 + 路径，无账号口令）。"""
    return "sqlite://" + str(Path(path).resolve())


# —— 报告接口形态 ——

Responder = Callable[[dict[str, str]], "tuple[int, str, float]"]


class _ReportHandler(BaseHTTPRequestHandler):
    """把请求转交给测试里给的 responder。"""

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        parsed = urlsplit(self.path)
        query = dict(parse_qsl(parsed.query))
        self.server.captured.append(  # type: ignore[attr-defined]
            {
                "path": parsed.path,
                "query": query,
                "headers": {key.lower(): value for key, value in self.headers.items()},
            }
        )
        status, payload, delay = self.server.responder(query)  # type: ignore[attr-defined]
        if delay:
            time.sleep(delay)
        body = payload.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端超时后已断开：这正是超时用例里会发生的事，不算错误。
            pass

    def log_message(self, *args: Any) -> None:  # noqa: D401 - 静音访问日志
        return


def start_report_server(responder: Responder) -> tuple[ThreadingHTTPServer, list[dict[str, Any]]]:
    """起一个真实本地 HTTP 服务（``127.0.0.1`` 随机端口），返回（服务, 抓到的请求）。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ReportHandler)
    server.responder = responder  # type: ignore[attr-defined]
    server.captured = []  # type: ignore[attr-defined]
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.daemon = True
    thread.start()
    server._thread = thread  # type: ignore[attr-defined]
    return server, server.captured  # type: ignore[attr-defined]


def stop_report_server(server: ThreadingHTTPServer) -> None:
    server.shutdown()
    server.server_close()
    thread = getattr(server, "_thread", None)
    if thread is not None:
        thread.join(timeout=5)


def collect_three_routes(workdir: Path) -> dict[str, CasePackage]:
    """三路各取一遍同一个病例，返回 ``{形态: 病历包}``。

    测试与报告生成脚本共用这一个入口 —— 报告里的数字必须是真跑出来的，
    不能是另写一遍的。
    """
    from frontpage_fill.adapters.file_drop import load_case_pack
    from frontpage_fill.adapters.his_view import HisViewConfig, load_his_case_pack
    from frontpage_fill.adapters.report_api import load_report_case_pack

    workdir = Path(workdir)
    file_package = load_case_pack(build_file_pack(workdir / "pack"))
    his_package = load_his_case_pack(
        INPATIENT_NO,
        config=HisViewConfig(
            dsn=dsn_for(build_his_db(workdir / "his_view.db")),
            user="只读账号",
            password="只读口令",
        ),
    )
    server, _ = start_report_server(default_responder())
    try:
        report_package = load_report_case_pack(
            INPATIENT_NO,
            env=report_env(base_url_of(server)),
        )
    finally:
        stop_report_server(server)
    return {
        "file_drop": file_package,
        "his_view": his_package,
        "report_api": report_package,
    }


def base_url_of(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def report_env(base_url: str, **overrides: str) -> dict[str, str]:
    """报告接口凭据位环境变量。"""
    env = {
        "CF_REPORT_BASE_URL": base_url,
        "CF_REPORT_TOKEN": REPORT_TOKEN,
        "CF_REPORT_TIMEOUT": "5",
    }
    env.update(overrides)
    return env


def report_payload(
    report_type: str,
    exam_no: str,
    text: str,
    *,
    field_names: Optional[dict[str, str]] = None,
    status: str = "reported",
    error_code: str = "",
    error_message: str = "",
) -> dict[str, Any]:
    """一条报告的回包条目。字段名可换（示范院区 B 用另一套）。"""
    names = {
        "exam_no": "exam_no",
        "report_time": "report_time",
        "report_text": "report_text",
        "status": "status",
    }
    names.update(field_names or {})
    item: dict[str, Any] = {
        names["exam_no"]: exam_no,
        "report_type": report_type,
        names["report_time"]: "2026-03-05 10:20",
        names["report_text"]: text,
        names["status"]: status,
    }
    if error_code:
        item["error_code"] = error_code
        item["error_message"] = error_message
    return {"code": "0", "message": "success", "data": {"reports": [item]}}


def default_responder(
    field_names: Optional[dict[str, str]] = None,
    texts: Optional[dict[str, str]] = None,
) -> Responder:
    """三类报告各回一条。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        kind = query.get("report_type", "病理")
        text = (texts or REPORT_TEXTS)[kind]
        body = report_payload(
            kind,
            REPORT_EXAM_NOS[kind],
            text,
            field_names=field_names,
        )
        return 200, json.dumps(body, ensure_ascii=False), 0.0

    return _responder


# —— 院区映射表 ——

#: 示范院区 B 的映射表：视图名、列名、导出表头别名、报告接口字段名全换。
CAMPUS_B_FIELD_MAP: dict[str, Any] = {
    "version": "2026-03-B",
    "campus": "示范院区B",
    "views": [
        {
            "name": "住院登记",
            "view": "V_B_ADMISSION",
            "key_column": "住院号",
            "required": ["住院号", "入院时间", "出院时间"],
            "optional": ["病案号", "性别", "年龄", "科室"],
            "columns": {
                "住院号": "IP_NO",
                "病案号": "CASE_NO",
                "入院时间": "ADMIT_TIME",
                "出院时间": "DISCHARGE_TIME",
                "性别": "SEX",
                "年龄": "AGE",
                "科室": "DEPT",
            },
        },
        {
            "name": "出院诊断",
            "view": "V_B_DIAGNOSIS",
            "key_column": "住院号",
            "required": ["诊断类型", "诊断名称"],
            "optional": ["诊断代码", "入院病情"],
            "columns": {
                "住院号": "IP_NO",
                "诊断类型": "DIAG_TYPE",
                "诊断名称": "DIAG_NAME",
                "诊断代码": "DIAG_CODE",
                "入院病情": "ADMI_CONDITION",
            },
        },
        {
            "name": "手术操作",
            "view": "V_B_OPERATION",
            "key_column": "住院号",
            "required": ["手术名称"],
            "optional": ["手术代码", "手术日期", "主要标识", "麻醉方式"],
            "columns": {
                "住院号": "IP_NO",
                "手术名称": "OP_NAME",
                "手术代码": "OP_CODE",
                "手术日期": "OP_DATE",
                "主要标识": "PRIMARY_FLAG",
                "麻醉方式": "ANES",
            },
        },
        {
            "name": "医嘱执行",
            "view": "V_B_ORDER_EXEC",
            "key_column": "住院号",
            "required": ["医嘱内容"],
            "optional": [
                "医嘱类别",
                "执行时间",
                "执行状态",
                "主要标识",
                "麻醉方式",
                "手术名称",
                "手术代码",
                "手术日期",
            ],
            "columns": {
                "住院号": "IP_NO",
                "医嘱内容": "ORDER_CONTENT",
                "医嘱类别": "ORDER_CATEGORY",
                "执行时间": "EXEC_TIME",
                "执行状态": "EXEC_STATUS",
                "主要标识": "PRIMARY_FLAG",
                "麻醉方式": "ANES",
                "手术名称": "OP_NAME",
                "手术代码": "OP_CODE",
                "手术日期": "OP_DATE",
            },
        },
    ],
    "aliases": {
        "住院号": ["IP_NO"],
        "病案号": ["CASE_NO"],
        "入院时间": ["ADMIT_TIME"],
        "出院时间": ["DISCHARGE_TIME"],
        "性别": ["SEX"],
        "年龄": ["AGE"],
        "科室": ["DEPT"],
        "诊断类型": ["DIAG_TYPE"],
        "诊断名称": ["DIAG_NAME"],
        "诊断代码": ["DIAG_CODE"],
        "入院病情": ["ADMI_CONDITION"],
        "手术名称": ["OP_NAME"],
        "手术代码": ["OP_CODE"],
        "手术日期": ["OP_DATE"],
        "主要标识": ["PRIMARY_FLAG"],
        "麻醉方式": ["ANES"],
        "医嘱内容": ["ORDER_CONTENT"],
        "医嘱类别": ["ORDER_CATEGORY"],
        "执行时间": ["EXEC_TIME"],
        "执行状态": ["EXEC_STATUS"],
    },
    "report_fields": {
        "exam_no": ["checkNo"],
        "report_time": ["reportDate"],
        "report_text": ["reportBody"],
        "status": ["reportStatus"],
        "error_code": ["errCode"],
        "error_message": ["errMsg"],
    },
}

#: 示范院区 B 的报告接口字段名（回包用这一套）。
CAMPUS_B_REPORT_FIELDS = {
    "exam_no": "checkNo",
    "report_time": "reportDate",
    "report_text": "reportBody",
    "status": "reportStatus",
}


def write_field_map(path: Path, data: dict[str, Any]) -> Path:
    """把一份映射表写到磁盘（供 ``CF_ADAPTER_FIELD_MAP`` 指过去）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
