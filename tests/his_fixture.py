"""HIS 只读视图测试夹具构造器（测试数据层，不含任何产品判定逻辑）。

本模块只做一件事：把「HIS 侧的一组只读视图」落成一个真实的 SQLite 数据库文件，
让适配器跑真 SQL（真驱动、真视图、真错误），而不是对着替身对象自说自话。

数据与 ``tests/fixtures/case_pack_demo/``（文件投递形态的同一病例）同源，
因此两条取数路径的字段候选可以直接逐字段比对。

变体（``variant`` 参数）覆盖五类现场失败：

============  ==========================================================
变体          造出来的现场
============  ==========================================================
``ok``        正常视图
``renamed``   视图列被改名（诊断名称 → 诊断名）—— 列集合比对发现
``broken``    视图引用了已被改名的基表列 —— 驱动报 no such column
``utf16``     库字符集为 UTF-16 —— 非 UTF-8，中文会乱码
``slow``      视图查询极慢 —— 触发语句超时
============  ==========================================================
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

# 与 tests/fixtures/case_pack_demo/ 同一病例（脱敏教学样例）
INPATIENT_NO = "住院号示例-001"
CASE_NO = "病案号示例-001"
ADMISSION_TIME = "2026-03-02 09:20"
DISCHARGE_TIME = "2026-03-11 11:05"

DIAGNOSIS_ROWS = (
    ("主要诊断", "急性化脓性阑尾炎（穿孔性）", "K35.9", "有"),
    ("其他诊断", "急性化脓性腹膜炎", "K35.9", "有"),
    ("其他诊断", "高血压 3 级（极高危）", "I10.05", None),
)

OPERATION_ROW = ("腹腔镜下阑尾切除术", "47.07", "2026-03-03", "1", "全身麻醉")

ORDER_ROWS = (
    ("手术", "腹腔镜下阑尾切除术", "2026-03-03 10:30", "已执行", "1"),
    ("出院", "转院至第一人民医院", "2026-03-11 09:00", "已执行", None),
)

VARIANTS = ("ok", "renamed", "broken", "utf16", "slow")


def build_his_db(path: Path, variant: str = "ok") -> Path:
    """造一份 HIS 只读视图库（真实 SQLite 文件），返回路径。"""
    if variant not in VARIANTS:
        raise ValueError(f"未知变体：{variant}（可用：{'、'.join(VARIANTS)}）")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()

    conn = sqlite3.connect(path)
    try:
        if variant == "utf16":
            # 字符集在库创建时定死：非 UTF-8 会让中文与生僻字乱码
            conn.execute("PRAGMA encoding = 'UTF-16'")
        _create_base_tables(conn, variant)
        _create_views(conn, variant)
        _insert_rows(conn, variant)
        if variant == "broken":
            # 视图已按旧列名建好，这里再把基表列改掉 —— 制造「视图没跟着改」的断口
            _break_diagnosis_view(conn)
        conn.commit()
    finally:
        conn.close()
    return path


def _create_base_tables(conn: sqlite3.Connection, variant: str) -> None:
    """基表：住院登记 / 诊断 / 手术 / 医嘱执行。

    ``broken`` 变体的诊断基表**先按旧列名建**（视图要引用它），稍后由
    ``_break_diagnosis_view`` 换成新列名 —— 模拟「院内改了基表列名、只读视图
    没跟着改」这一现场，驱动会在取数时直接报 no such column。
    """
    conn.execute(
        "CREATE TABLE T_HIS_ADMISSION ("
        "住院号 TEXT, 病案号 TEXT, 入院时间 TEXT, 出院时间 TEXT, "
        "性别 TEXT, 年龄 TEXT, 科室 TEXT)"
    )
    diag_name = "诊断名" if variant == "renamed" else "诊断名称"
    conn.execute(
        f"CREATE TABLE T_HIS_DIAGNOSIS ("
        f"住院号 TEXT, 诊断类型 TEXT, {diag_name} TEXT, 诊断代码 TEXT, 入院病情 TEXT)"
    )
    conn.execute(
        "CREATE TABLE T_HIS_OPERATION ("
        "住院号 TEXT, 手术名称 TEXT, 手术代码 TEXT, 手术日期 TEXT, 主要标识 TEXT, 麻醉方式 TEXT)"
    )
    conn.execute(
        "CREATE TABLE T_HIS_ORDER_EXEC ("
        "住院号 TEXT, 医嘱类别 TEXT, 医嘱内容 TEXT, 执行时间 TEXT, 执行状态 TEXT, 主要标识 TEXT)"
    )


def _break_diagnosis_view(conn: sqlite3.Connection) -> None:
    """把诊断基表的列改名，但只读视图还写着旧列名。

    做法：删掉基表再按新列名重建 —— 视图引用的是表名，表名没变、列名变了，
    取数时驱动直接报 ``no such column: 诊断名称``。
    （SQLite 的 ``ALTER TABLE RENAME COLUMN`` 会顺带改写视图里的列名引用，
    那样就造不出「视图没跟着改」的真实故障，故不用它。）
    """
    conn.execute("DROP TABLE T_HIS_DIAGNOSIS")
    conn.execute(
        "CREATE TABLE T_HIS_DIAGNOSIS ("
        "住院号 TEXT, 诊断类型 TEXT, 诊断名 TEXT, 诊断代码 TEXT, 入院病情 TEXT)"
    )


def _create_views(conn: sqlite3.Connection, variant: str) -> None:
    """只读视图：住院登记 / 出院诊断 / 手术操作 / 医嘱执行。"""
    conn.execute(
        "CREATE VIEW V_HIS_ADMISSION AS "
        "SELECT 住院号, 病案号, 入院时间, 出院时间, 性别, 年龄, 科室 FROM T_HIS_ADMISSION"
    )
    if variant == "renamed":
        # 院内把列改了名：视图暴露的是新列名，旧列名取不到
        conn.execute(
            "CREATE VIEW V_HIS_DIAGNOSIS AS "
            "SELECT 住院号, 诊断类型, 诊断名, 诊断代码, 入院病情 FROM T_HIS_DIAGNOSIS"
        )
    elif variant == "broken":
        # 视图本身还写着旧列名，基表列已改 —— 驱动直接报 no such column
        conn.execute(
            "CREATE VIEW V_HIS_DIAGNOSIS AS "
            "SELECT 住院号, 诊断类型, 诊断名称, 诊断代码, 入院病情 FROM T_HIS_DIAGNOSIS"
        )
    else:
        conn.execute(
            "CREATE VIEW V_HIS_DIAGNOSIS AS "
            "SELECT 住院号, 诊断类型, 诊断名称, 诊断代码, 入院病情 FROM T_HIS_DIAGNOSIS"
        )
    if variant == "slow":
        # 视图查询极慢：只有真正取行时才展开那个大递归
        conn.execute(
            "CREATE VIEW V_HIS_OPERATION AS "
            "SELECT o.住院号, o.手术名称, o.手术代码, o.手术日期, o.主要标识, o.麻醉方式 "
            "FROM T_HIS_OPERATION o, ("
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 40000000) "
            "SELECT count(*) AS n FROM c)"
        )
    else:
        conn.execute(
            "CREATE VIEW V_HIS_OPERATION AS "
            "SELECT 住院号, 手术名称, 手术代码, 手术日期, 主要标识, 麻醉方式 FROM T_HIS_OPERATION"
        )
    conn.execute(
        "CREATE VIEW V_HIS_ORDER_EXEC AS "
        "SELECT 住院号, 医嘱类别, 医嘱内容, 执行时间, 执行状态, 主要标识 FROM T_HIS_ORDER_EXEC"
    )


def _insert_rows(conn: sqlite3.Connection, variant: str) -> None:
    """填数据。``slow`` 变体的手术视图不插行（慢在视图展开本身）。"""
    conn.execute(
        "INSERT INTO T_HIS_ADMISSION VALUES (?,?,?,?,?,?,?)",
        (INPATIENT_NO, CASE_NO, ADMISSION_TIME, DISCHARGE_TIME, "男", "47", "普通外科"),
    )
    diag_name = "诊断名" if variant == "renamed" else "诊断名称"
    for row in DIAGNOSIS_ROWS:
        conn.execute(
            f"INSERT INTO T_HIS_DIAGNOSIS VALUES (?,?,?,?,?)",
            (INPATIENT_NO, row[0], row[1], row[2], row[3]),
        )
    conn.execute(
        "INSERT INTO T_HIS_OPERATION VALUES (?,?,?,?,?,?)",
        (INPATIENT_NO, *OPERATION_ROW),
    )
    for row in ORDER_ROWS:
        conn.execute(
            "INSERT INTO T_HIS_ORDER_EXEC VALUES (?,?,?,?,?,?)",
            (INPATIENT_NO, *row),
        )


def dsn_for(path: Path) -> str:
    """把库文件路径转成适配器认的 DSN（协议头 + 路径，无账号口令）。"""
    return "sqlite://" + str(Path(path).resolve())


def build_case_pack_files(target: Path) -> Path:
    """造一份「同一病例」的文件投递形态病历包（供跨路径比对用）。

    结构化导出表 + 出院记录 txt，与 ``tests/fixtures/case_pack_demo/`` 同形。
    """
    import csv

    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    table_path = target / "住院病案首页（结构化导出）.csv"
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
    rows = []
    for diag_type, diag_name, diag_code, condition in DIAGNOSIS_ROWS:
        rows.append(
            [
                INPATIENT_NO,
                CASE_NO,
                diag_type,
                diag_name,
                diag_code,
                condition or "",
                "",
                "",
                "",
                "",
            ]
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
    with table_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)
    return target


def find_view_row(package, table_name: str, key: str = "住院号") -> Optional[dict]:
    """在病历包里找到某张表的第一行（测试断言用）。"""
    table = package.table_by_name(table_name)
    if table is None or not table.rows:
        return None
    return table.rows[0]
