#!/usr/bin/env python3
"""本地确定性合成器：产出真实形态住院病历包 + 字段级样本。

固定 seed → 同样输出；重复运行产物字节一致，由 ``scripts/run_all.sh`` 用
sha256 清单比对守住。

真实院内病历包不可得，本脚本是数据阶梯里的「标准合成生成器」一档。
它**不伪造「来自真实医院」的数据**：所有标识均为占位样例
（住院号示例-0001 / 病案号示例-0001），编码表是内置的**合成子集**而非官方字典
（真实库在 code.nhsa.gov.cn 动态维护，见 ``domain/dictionaries/医保编码规则_ICD与药品.md`` §5）。

生成物只落两处，都不参与通过判定：

- ``data/corpus/`` —— 规模压测语料（可由脚本重建，不进版本库）
- ``tests/stress/`` —— 压力与鲁棒性样本（与 ``tests/gold/`` 物理分开）

病历包刻意带上院内现场常见形态，每一种形态都能在适配器上打出可观测行为：

======================  ==========================================================
形态                    落在哪
======================  ==========================================================
文书编码三种轮转          UTF-8 / GBK / GB18030 各占约三分之一，生僻字只在 GB18030 下可解
多表头 + 合并单元格      标题行与分组表头合并，表头行靠「已知字段名命中数」定位
空入院病情栏            院内常见漏填，该栏不参与取值
空诊断栏 + 脏行          内容列全是占位垃圾值的行被跳过并计数
超长字段                超过 2000 字符的备注被截断并留痕
缺列                    该来源整源 failed，是失败路径的真实素材（不参与判定）
======================  ==========================================================

用法::

    python3 scripts/synth_case_pack.py                       # 生成默认规模
    python3 scripts/synth_case_pack.py --check               # 只自检既有产物
    python3 scripts/synth_case_pack.py --count 8 --out-root /tmp/x   # 小批量试跑
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

#: 默认随机种子。改这一个数字会改掉整批语料，所以它是本脚本的「版本号」。
DEFAULT_SEED = 20261207

#: 文书编码轮转。三种都要覆盖：适配层的编码自动探测正是为它们写的。
ENCODINGS = ("utf-8", "gbk", "gb18030")

#: 规模门槛（任务书硬指标）。自检输出与测试都按这两个数判定。
MIN_CASE_PACKS = 300
MIN_FIELD_SAMPLES = 5000

#: 固定时间戳：xlsx 的 zip 条目时间与文档属性都归一到它，产物才能字节一致。
FIXED_DT = datetime(2026, 1, 1, 0, 0, 0)
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)

#: 生僻字。其中「𪚥」「䶮」在 GBK 里**没有对应码位**，只有 GB18030 能解 ——
#: 语料里的 GB18030 病例因此在 GBK 下必然解码失败，这是编码探测能被真正测到的前提。
#: 髋疝蠡蘡鼹郯鸬龘靐 则是 GBK 内已收录但日常少见的字，一并留着贴近真实病历。
RARE_CHARS = "髋疝蠡蘡鼹郯鸬龘靐"

#: GBK 装不下的生僻字。只写进 GB18030 病例，否则 GBK 病例根本编不出来。
GB18030_ONLY_CHARS = "𪚥䶮"

#: 每个病例产出的字段级样本条数（20 条 × 320 份 = 6400 条，超过 5000 的门槛）。
FIELDS_PER_CASE = 20

#: 结构化导出表的列顺序。前三列是主表必备列，缺任一列 → 整源 failed。
HEADERS = (
    "住院号",
    "病案号",
    "入院时间",
    "出院时间",
    "诊断类型",
    "诊断名称",
    "诊断代码",
    "入院病情",
    "手术名称",
    "手术代码",
    "手术日期",
    "主要标识",
    "备注",
)

#: 内置诊断编码子集（1 字母 + 5 数字，医保编码规则 §1 结构）。
#: 这是合成用子集，不是官方字典；名称取自通用临床表述。
DIAGNOSES: tuple[tuple[str, str], ...] = (
    ("急性阑尾炎伴弥漫性腹膜炎", "K35000"),
    ("急性阑尾炎伴局限性腹膜炎", "K35100"),
    ("阑尾周围脓肿", "K35200"),
    ("腹股沟疝", "K40000"),
    ("急性胆囊炎", "K81000"),
    ("胆囊结石", "K80000"),
    ("胆总管结石", "K80300"),
    ("急性胆管炎", "K83000"),
    ("上消化道出血", "K92200"),
    ("胃溃疡", "K27600"),
    ("肺炎，未特指", "J18900"),
    ("慢性阻塞性肺疾病", "J44000"),
    ("2 型糖尿病", "E11000"),
    ("高血压 3 级（极高危）", "I10050"),
    ("急性 ST 段抬高型心肌梗死", "I21000"),
    ("脑梗死", "I63000"),
    ("慢性肾脏病 4 期", "N18400"),
    ("肾结石", "N20000"),
    ("泌尿道感染", "N39000"),
    ("脓毒症", "A41900"),
    ("胃恶性肿瘤", "C16000"),
    ("结肠恶性肿瘤", "C18000"),
    ("肺恶性肿瘤", "C34300"),
    ("乳腺癌", "C50000"),
    ("腰椎间盘突出症", "M51200"),
    ("骨质疏松症", "M81000"),
    ("股骨颈骨折", "S72000"),
    ("肺部占位", "R91000"),
)

#: 内置手术编码子集（6 位纯数字，医保编码规则 §2 结构）。
OPERATIONS: tuple[tuple[str, str], ...] = (
    ("颅骨切开术", "011100"),
    ("肺叶切除术", "324100"),
    ("胃根治术", "435600"),
    ("结肠切除术", "457300"),
    ("腹腔镜下阑尾切除术", "470700"),
    ("胆囊切除术", "515300"),
    ("腹股沟疝修补术", "534100"),
    ("输尿管镜碎石术", "563200"),
    ("经尿道前列腺电切术", "596200"),
    ("子宫下段剖宫产术", "741001"),
    ("股骨骨折切开复位内固定术", "793300"),
    ("腰椎椎间盘摘除术", "805100"),
    ("人工全髋关节置换术", "815300"),
    ("乳腺癌改良根治术", "854000"),
    ("冠状动脉支架植入术", "884100"),
    ("包皮环切术", "885700"),
    ("鼻内镜下鼻窦开放术", "896500"),
)

DEPARTMENTS = (
    "普通外科病区",
    "心血管内科病区",
    "呼吸与危重症医学科病区",
    "消化内科病区",
    "神经内科病区",
    "骨科病区",
    "肿瘤内科病区",
    "泌尿外科病区",
    "妇产科病区",
    "内分泌科病区",
)

#: 离院方式取值域。2/3 触发「拟接收机构名称与代码必填」（结算清单字段规范 §3 硬规则）。
#: 代码语义按院内映射表填，换院区换表即可，代码本身是合成值。
DISCHARGE_WAYS = (
    ("治愈", "1", False),
    ("好转", "1", False),
    ("未愈", "1", False),
    ("转出到其他医疗机构", "2", True),
    ("转院", "3", True),
)

#: 入院病情四取值（规范未给判定算子，产品侧标「经验推断」）。
ADMISSION_CONDITIONS = ("无", "有", "入院前已有", "非本次入院")

RECEIVING_ORGS = (
    ("示例第一人民医院", "001234"),
    ("示例中心医院", "005678"),
    ("示例县域医共体总院", "009012"),
)

#: 超长备注：触发适配层的字段截断与留痕。
LONG_NOTE_PREFIX = "追加说明：本例为合成压力语料，用于验证超长字段截断与留痕行为，"

#: 口径冲突用例里，结算清单主诊断与首页主要诊断取不同值。
SETTLEMENT_DIAGNOSIS_OVERRIDES = {
    "急性阑尾炎伴弥漫性腹膜炎": "急性胆囊炎",
    "肺炎，未特指": "慢性阻塞性肺疾病",
    "2 型糖尿病": "高血压 3 级（极高危）",
    "肾结石": "泌尿道感染",
    "胃溃疡": "上消化道出血",
}

STRESS_NOTE = "压力集样本：只用于鲁棒性与吞吐验证，不参与 precision / recall 统计。"


# --------------------------------------------------------------------------
# 病例模型
# --------------------------------------------------------------------------


@dataclass
class SyntheticCase:
    """一份合成住院病历包的全部内容（写盘前的中间态）。"""

    index: int
    case_id: str
    inpatient_no: str
    case_no: str
    encoding: str
    department: str
    gender: str
    age: int
    admission_time: str
    discharge_time: str
    los_days: int
    diagnoses: list[dict[str, Any]] = field(default_factory=list)
    operations: list[dict[str, Any]] = field(default_factory=list)
    discharge_way: str = "治愈"
    discharge_way_code: str = "1"
    receiving_org: tuple[str, str] | None = None
    symptoms: str = ""
    settlement_diagnosis: str = ""
    defects: list[str] = field(default_factory=list)

    @property
    def has_operation(self) -> bool:
        return bool(self.operations)


def build_case(index: int, seed: int) -> SyntheticCase:
    """按序号造一份病例。

    随机源是 ``Random(f"{seed}:{index}")``：每份病例彼此独立，改总数不会打乱
    已生成病例的内容，重跑同 seed 必然得到同一份。
    """
    rng = random.Random(f"{seed}:{index}")
    encoding = ENCODINGS[index % len(ENCODINGS)]

    # 形态缺陷按序号分配，保证覆盖到每一种且分布均匀。
    defects: list[str] = []
    if index % 5 == 2:
        defects.append("脏行")
    if index % 11 == 3:
        defects.append("缺列")
    if index % 4 == 1:
        defects.append("空入院病情栏")
    if index % 6 == 4:
        defects.append("超长字段")
    if index % 7 == 5:
        defects.append("空诊断栏")

    admit = datetime(2026, 1, 5, 8, 30) + timedelta(days=rng.randrange(0, 240), hours=rng.randrange(0, 12))
    los = rng.randrange(1, 22)
    discharge = admit + timedelta(days=los, hours=rng.randrange(1, 10), minutes=rng.choice([5, 15, 25, 40]))
    # 住院号是权威主键；时间落在 2026 年内，避免出现「未来日期」这类假数据破绽。
    admit = admit.replace(minute=rng.choice([0, 5, 10, 15, 20, 30, 40, 50]))

    gender = rng.choice(("男", "女"))
    age = rng.randrange(19, 89)
    department = rng.choice(DEPARTMENTS)

    # 主要诊断 + 1~3 条其他诊断
    primary_name, primary_code = rng.choice(DIAGNOSES)
    diagnoses = [
        {
            "type": "主要诊断",
            "name": primary_name,
            "code": primary_code,
            "condition": rng.choice(ADMISSION_CONDITIONS),
        }
    ]
    for _ in range(rng.randrange(1, 4)):
        name, code = rng.choice(DIAGNOSES)
        if any(d["name"] == name for d in diagnoses):
            continue
        diagnoses.append(
            {
                "type": "其他诊断",
                "name": name,
                "code": code,
                "condition": rng.choice(ADMISSION_CONDITIONS),
            }
        )

    # 手术：约 1/4 的病例没有手术（主手术应当 absent，不得臆造）
    operations: list[dict[str, Any]] = []
    if index % 4 != 3:
        op_count = rng.randrange(1, 3)
        for op_index in range(op_count):
            name, code = rng.choice(OPERATIONS)
            if any(o["name"] == name for o in operations):
                continue
            operations.append(
                {
                    "name": name,
                    "code": code,
                    "date": (admit + timedelta(days=rng.randrange(0, max(los, 1)))).strftime("%Y-%m-%d"),
                    "primary": "1" if op_index == 0 else "2",
                }
            )

    way_text, way_code, needs_org = rng.choice(DISCHARGE_WAYS)
    receiving = rng.choice(RECEIVING_ORGS) if needs_org else None

    symptoms = rng.choice(
        (
            "腹痛伴恶心、呕吐",
            "咳嗽、咳痰 3 天",
            "胸痛、胸闷 2 小时",
            "头晕、肢体麻木",
            "发热 2 天",
            "腰痛伴血尿",
            "呼吸困难加重 1 天",
        )
    )

    settlement_diagnosis = ""
    if index % 9 == 5:
        settlement_diagnosis = SETTLEMENT_DIAGNOSIS_OVERRIDES.get(primary_name, "")

    seq = index + 1
    return SyntheticCase(
        index=index,
        case_id=f"SYNTH-CASE-{seq:04d}",
        inpatient_no=f"住院号示例-{seq:04d}",
        case_no=f"病案号示例-{seq:04d}",
        encoding=encoding,
        department=department,
        gender=gender,
        age=age,
        admission_time=admit.strftime("%Y-%m-%d %H:%M"),
        discharge_time=discharge.strftime("%Y-%m-%d %H:%M"),
        los_days=los,
        diagnoses=diagnoses,
        operations=operations,
        discharge_way=way_text,
        discharge_way_code=way_code,
        receiving_org=receiving,
        symptoms=symptoms,
        settlement_diagnosis=settlement_diagnosis,
        defects=defects,
    )


# --------------------------------------------------------------------------
# 写盘
# --------------------------------------------------------------------------


def build_discharge_record(case: SyntheticCase) -> str:
    """出院记录正文（各形态缺陷之外的常规内容）。"""
    diag_lines = "\n".join(f"{i + 1}. {d['name']}" for i, d in enumerate(case.diagnoses))
    op_lines = "\n".join(f"{o['name']}   {o['date']}" for o in case.operations) or "本次住院无手术操作。"
    org_line = f"拟接收机构：{case.receiving_org[0]}（{case.receiving_org[1]}）" if case.receiving_org else "无"
    settlement_line = (
        f"（附医保结算清单主要诊断：{case.settlement_diagnosis}）" if case.settlement_diagnosis else ""
    )
    # GB18030 病例额外带两个 GBK 装不下的字：GBK 下解码必失败，编码探测才测得到。
    rare = RARE_CHARS + (GB18030_ONLY_CHARS if case.encoding == "gb18030" else "")

    return f"""住院病案·出院记录

病案号：{case.case_no}
住院号：{case.inpatient_no}
姓名：示例患者（脱敏合成样例）
科室：{case.department}
性别：{case.gender}　年龄：{case.age}岁
入院时间：{case.admission_time}
出院时间：{case.discharge_time}
实际住院天数：{case.los_days} 天

一、入院情况
患者因{case.symptoms}入院。入院查体：体温 37.6℃，脉搏 88 次/分，
神志清楚，对光反射灵敏。血常规示白细胞计数 9.8×10^9/L，中性粒细胞比例 0.72。
既往体健，否认肝炎、结核等传染病史。否认药物、食物过敏史。

二、诊疗经过
入院后予完善相关检查，予对症支持治疗。{case.discharge_way}出院，
带药出院并嘱门诊复诊。本例为合成压力语料，不含任何真实患者信息。
生僻字校验位：{rare}。{settlement_line}

三、出院诊断
{diag_lines}

四、离院方式
{case.discharge_way}
{org_line}

五、手术操作
{op_lines}

六、备注
本例用于离线验证与规模压测。
"""


def build_structured_rows(case: SyntheticCase) -> tuple[list[str], list[list[Any]]]:
    """结构化导出表的列与数据行（按形态缺陷裁剪）。"""
    columns = list(HEADERS)
    if "缺列" in case.defects:
        # 缺「诊断名称」：主表必备列缺失 → 适配层把该来源整源判 failed。
        columns.remove("诊断名称")

    def value_at(name: str, value: Any) -> Any:
        """缺列时该列整体不出现在表里，行内位置同步前移。"""
        return value if name in columns else None

    rows: list[list[Any]] = []
    for diag in case.diagnoses:
        condition = diag["condition"]
        if "空入院病情栏" in case.defects and diag["type"] == "其他诊断":
            condition = None
        rows.append(
            [
                value_at("住院号", case.inpatient_no),
                value_at("病案号", case.case_no),
                value_at("入院时间", case.admission_time),
                value_at("出院时间", case.discharge_time),
                value_at("诊断类型", diag["type"]),
                value_at("诊断名称", diag["name"]),
                value_at("诊断代码", diag["code"]),
                value_at("入院病情", condition),
                value_at("手术名称", None),
                value_at("手术代码", None),
                value_at("手术日期", None),
                value_at("主要标识", None),
                value_at("备注", None),
            ]
        )

    for op in case.operations:
        rows.append(
            [
                value_at("住院号", case.inpatient_no),
                value_at("病案号", case.case_no),
                value_at("入院时间", case.admission_time),
                value_at("出院时间", case.discharge_time),
                value_at("诊断类型", None),
                value_at("诊断名称", None),
                value_at("诊断代码", None),
                value_at("入院病情", None),
                value_at("手术名称", op["name"]),
                value_at("手术代码", op["code"]),
                value_at("手术日期", op["date"]),
                value_at("主要标识", op["primary"]),
                value_at("备注", LONG_NOTE_PREFIX + "详见病程记录。" * 90 if "超长字段" in case.defects else None),
            ]
        )

    if "空诊断栏" in case.defects:
        # 诊断名称留空的一行：内容列全是占位值 → 适配层按脏行跳过并计数。
        rows.append(
            [
                value_at("住院号", case.inpatient_no),
                value_at("病案号", case.case_no),
                value_at("入院时间", case.admission_time),
                value_at("出院时间", case.discharge_time),
                value_at("诊断类型", "其他诊断"),
                value_at("诊断名称", ""),
                value_at("诊断代码", ""),
                value_at("入院病情", None),
                value_at("手术名称", None),
                value_at("手术代码", None),
                value_at("手术日期", None),
                value_at("主要标识", None),
                value_at("备注", None),
            ]
        )

    if "脏行" in case.defects:
        rows.append(
            [
                value_at("住院号", case.inpatient_no),
                value_at("病案号", case.case_no),
                value_at("入院时间", case.admission_time),
                value_at("出院时间", case.discharge_time),
                value_at("诊断类型", "其他诊断"),
                value_at("诊断名称", "NULL"),
                value_at("诊断代码", "NULL"),
                value_at("入院病情", None),
                value_at("手术名称", None),
                value_at("手术代码", None),
                value_at("手术日期", None),
                value_at("主要标识", None),
                value_at("备注", None),
            ]
        )

    return columns, rows


def write_structured_table(path: Path, case: SyntheticCase) -> None:
    """写结构化导出表：多表头 + 合并单元格。"""
    columns, rows = build_structured_rows(case)

    workbook = Workbook()
    workbook.properties.creator = "frontpage-fill synth_case_pack.py"
    workbook.properties.created = FIXED_DT
    workbook.properties.modified = FIXED_DT
    sheet = workbook.active
    sheet.title = "住院病案首页（结构化导出）"

    last_col = len(columns)

    sheet.cell(row=1, column=1, value="住院病案首页 · 结构化导出（合成压力语料）")
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    sheet.cell(row=1, column=1).font = Font(bold=True, size=12)
    sheet.cell(row=1, column=1).alignment = Alignment(horizontal="center")

    # 第 2 行：分组表头（合并）。表头行靠「已知字段名命中数」定位，故不能命中。
    sheet.cell(row=2, column=1, value="住院登记")
    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=4)
    sheet.cell(row=2, column=5, value="出院诊断")
    sheet.merge_cells(start_row=2, start_column=5, end_row=2, end_column=8)
    sheet.cell(row=2, column=9, value="手术操作")
    sheet.merge_cells(start_row=2, start_column=9, end_row=2, end_column=last_col)

    # 第 3 行：字段名表头
    for idx, name in enumerate(columns, start=1):
        sheet.cell(row=3, column=idx, value=name)

    for offset, row in enumerate(rows, start=4):
        for idx, value in enumerate(row, start=1):
            sheet.cell(row=offset, column=idx, value=value)

    for column in "ABCDEFGHIJKLM":
        sheet.column_dimensions[column].width = 20

    workbook.save(path)
    _normalize_xlsx(path)


def _normalize_xlsx(path: Path) -> None:
    """把 xlsx 的 zip 条目时间与文档属性归一，使同 seed 的产物字节一致。

    openpyxl 会把写盘时刻写进 zip 条目头，并在保存时用当前时刻覆盖
    ``dcterms:modified``；两处不归一的话两次运行的 sha256 必然不同，幂等断言
    就成了摆设。
    """
    with zipfile.ZipFile(path) as archive:
        entries = sorted(
            ((info.filename, archive.read(info.filename)) for info in archive.infolist()),
            key=lambda item: item[0],
        )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries:
            if name == "docProps/core.xml":
                payload = _rewrite_core_xml(payload)
            info = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, payload)


#: ``dcterms:modified`` 是 openpyxl 保存时用当前时刻覆盖的，落盘前必须按回来。
_MODIFIED_RE = re.compile(rb"(<dcterms:modified[^>]*>)([^<]*)(</dcterms:modified>)")
FIXED_ISO = b"2026-01-01T00:00:00Z"


def _rewrite_core_xml(data: bytes) -> bytes:
    """把 ``dcterms:modified`` 改成固定时刻，其余原样保留。"""
    return _MODIFIED_RE.sub(lambda match: match.group(1) + FIXED_ISO + match.group(3), data)


def write_case_pack(case_dir: Path, case: SyntheticCase) -> None:
    """写一份病历包目录（出院记录 + 结构化导出表）。"""
    case_dir.mkdir(parents=True, exist_ok=True)
    record = build_discharge_record(case)
    (case_dir / "出院记录.txt").write_bytes(record.encode(case.encoding))
    write_structured_table(case_dir / "住院病案首页_结构化导出.xlsx", case)


# --------------------------------------------------------------------------
# 字段级样本
# --------------------------------------------------------------------------


def _sample(
    sample_id: str,
    case: SyntheticCase,
    field_name: str,
    verdict: str,
    value: str | None,
    source: str,
    *,
    is_negative: bool = False,
    negative_class: str | None = None,
    candidate: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "candidate_value": candidate if candidate is not None else value,
        "candidate_source": source,
        "encoding": case.encoding,
        "case_summary": "合成住院病历包（压力集，非真实院感）",
    }
    if extra:
        payload.update(extra)
    return {
        "sample_id": sample_id,
        "dataset": "stress",
        "generated_by": "synth_case_pack.py",
        "case_id": case.case_id,
        "field_name": field_name,
        "input": payload,
        "expected_verdict": verdict,
        "expected_value": value if verdict == "filled" else None,
        "is_negative": is_negative,
        "negative_class": negative_class,
        "note": STRESS_NOTE,
    }


def build_field_samples(case: SyntheticCase, start_index: int) -> list[dict[str, Any]]:
    """为一份病例产出 20 条字段级样本。

    负样本覆盖四类：应判不出（来源中确无）、字段缺失（栏位空着）、
    应判错（候选取错值）、口径冲突（结算清单主诊断 ≠ 首页主诊断）。
    """
    samples: list[dict[str, Any]] = []
    seq = start_index
    primary = case.diagnoses[0]
    others = [d for d in case.diagnoses if d["type"] == "其他诊断"]
    primary_op = case.operations[0] if case.operations else None
    other_ops = case.operations[1:]

    def nid() -> str:
        nonlocal seq
        seq += 1
        return f"STRESS-{seq:05d}"

    # —— 住院登记 ——
    samples.append(_sample(nid(), case, "住院号", "filled", case.inpatient_no, "住院登记"))
    samples.append(_sample(nid(), case, "病案号", "filled", case.case_no, "住院登记"))
    samples.append(_sample(nid(), case, "入院时间", "filled", case.admission_time, "住院登记"))
    samples.append(_sample(nid(), case, "出院时间", "filled", case.discharge_time, "住院登记"))
    samples.append(_sample(nid(), case, "实际住院天数", "filled", str(case.los_days), "住院登记"))
    samples.append(_sample(nid(), case, "科室", "filled", case.department, "住院登记"))
    samples.append(_sample(nid(), case, "性别", "filled", case.gender, "住院登记"))
    samples.append(_sample(nid(), case, "年龄", "filled", str(case.age), "住院登记"))

    # —— 主要诊断：口径冲突与取错值两类负样本 ——
    if case.settlement_diagnosis:
        samples.append(
            _sample(
                nid(),
                case,
                "主要诊断",
                "manual",
                None,
                "出院记录 + 医保结算清单",
                is_negative=True,
                negative_class="口径冲突",
                candidate=case.settlement_diagnosis,
                extra={
                    "homepage_diagnosis": primary["name"],
                    "settlement_diagnosis": case.settlement_diagnosis,
                    "conflict_reason": "结算清单主诊断口径不得回填首页主诊断",
                },
            )
        )
    elif case.index % 13 == 7:
        wrong = next((d[0] for d in DIAGNOSES if d[0] != primary["name"]), DIAGNOSES[1][0])
        samples.append(
            _sample(
                nid(),
                case,
                "主要诊断",
                "manual",
                None,
                "出院记录",
                is_negative=True,
                negative_class="应判错",
                candidate=wrong,
                extra={"correct_diagnosis": primary["name"], "conflict_reason": "候选取值与出院记录诊断不符"},
            )
        )
    else:
        samples.append(_sample(nid(), case, "主要诊断", "filled", primary["name"], "出院记录"))

    samples.append(_sample(nid(), case, "主要诊断代码", "filled", primary["code"], "结构化来源"))

    # —— 其他诊断 ——
    if others:
        samples.append(_sample(nid(), case, "其他诊断", "filled", others[0]["name"], "出院记录"))
        samples.append(_sample(nid(), case, "其他诊断代码", "filled", others[0]["code"], "结构化来源"))
    else:
        samples.append(
            _sample(
                nid(),
                case,
                "其他诊断",
                "absent",
                None,
                "出院记录",
                is_negative=True,
                negative_class="应判不出",
                extra={"absent_reason": "本次住院出院诊断仅一条主要诊断"},
            )
        )
        samples.append(
            _sample(
                nid(),
                case,
                "其他诊断代码",
                "absent",
                None,
                "结构化来源",
                is_negative=True,
                negative_class="应判不出",
                extra={"absent_reason": "本次住院出院诊断仅一条主要诊断"},
            )
        )

    # —— 手术 ——
    if primary_op:
        samples.append(_sample(nid(), case, "主要手术", "filled", primary_op["name"], "手术记录"))
        samples.append(_sample(nid(), case, "主要手术代码", "filled", primary_op["code"], "结构化来源"))
        samples.append(
            _sample(
                nid(),
                case,
                "手术日期",
                "filled",
                primary_op["date"],
                "结构化来源",
            )
        )
    else:
        for name, reason in (
            ("主要手术", "本次住院无手术操作记录"),
            ("主要手术代码", "本次住院无手术操作记录"),
            ("手术日期", "本次住院无手术操作记录"),
        ):
            samples.append(
                _sample(
                    nid(),
                    case,
                    name,
                    "absent",
                    None,
                    "结构化来源",
                    is_negative=True,
                    negative_class="应判不出",
                    extra={"absent_reason": reason},
                )
            )

    if other_ops:
        samples.append(_sample(nid(), case, "其他手术", "filled", other_ops[0]["name"], "手术记录"))
    else:
        samples.append(
            _sample(
                nid(),
                case,
                "其他手术",
                "absent",
                None,
                "手术记录",
                is_negative=True,
                negative_class="应判不出",
                extra={"absent_reason": "本次住院仅记录一台手术"},
            )
        )

    # —— 离院方式与拟接收机构（2/3 时拟接收机构必填）——
    samples.append(
        _sample(
            nid(),
            case,
            "离院方式",
            "filled",
            f"{case.discharge_way}（{case.discharge_way_code}）",
            "出院记录",
        )
    )
    if case.receiving_org:
        samples.append(
            _sample(
                nid(),
                case,
                "拟接收机构名称",
                "filled",
                case.receiving_org[0],
                "出院记录",
            )
        )
    else:
        samples.append(
            _sample(
                nid(),
                case,
                "拟接收机构名称",
                "absent",
                None,
                "出院记录",
                is_negative=True,
                negative_class="应判不出",
                extra={"absent_reason": f"离院方式 {case.discharge_way_code} 不触发拟接收机构必填"},
            )
        )

    # —— 入院病情（规范未给算子，标经验推断）——
    condition = primary["condition"]
    if condition is None or condition == "":
        samples.append(
            _sample(
                nid(),
                case,
                "入院病情",
                "absent",
                None,
                "结构化来源",
                is_negative=True,
                negative_class="字段缺失",
                extra={"absent_reason": "入院病情栏留空"},
            )
        )
    else:
        samples.append(
            _sample(
                nid(),
                case,
                "入院病情",
                "manual",
                None,
                "结构化来源",
                is_negative=True,
                negative_class="应判不出",
                candidate=condition,
                extra={
                    "basis_kind": "经验推断",
                    "absent_reason": "规范未给判定算子，须人工确认后方可置值",
                },
            )
        )

    samples.append(_sample(nid(), case, "疾病主要症状", "filled", case.symptoms, "出院记录"))

    return samples


# --------------------------------------------------------------------------
# sha256 清单
# --------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_sha256_manifest(corpus_dir: Path, manifest_path: Path) -> list[tuple[str, str]]:
    """写语料的 sha256 清单（相对路径排序，保证可逐行比对）。"""
    entries: list[tuple[str, str]] = []
    for path in sorted(corpus_dir.rglob("*")):
        if not path.is_file() or path.name == manifest_path.name:
            continue
        entries.append((sha256_file(path), str(path.relative_to(corpus_dir))))
    manifest_path.write_text(
        "".join(f"{digest}  {rel}\n" for digest, rel in entries),
        encoding="utf-8",
    )
    return entries


# --------------------------------------------------------------------------
# 生成主流程
# --------------------------------------------------------------------------


def generate(
    *,
    count: int,
    seed: int,
    corpus_dir: Path,
    stress_file: Path,
    clean: bool = True,
) -> dict[str, Any]:
    """生成语料与字段级样本，返回统计摘要。"""
    if clean and corpus_dir.exists():
        shutil.rmtree(corpus_dir)
    corpus_dir.mkdir(parents=True, exist_ok=True)
    stress_file.parent.mkdir(parents=True, exist_ok=True)

    encoding_counts: dict[str, int] = {enc: 0 for enc in ENCODINGS}
    defect_counts: dict[str, int] = {}
    samples: list[dict[str, Any]] = []
    seq = 0

    for index in range(count):
        case = build_case(index, seed)
        encoding_counts[case.encoding] = encoding_counts.get(case.encoding, 0) + 1
        for defect in case.defects:
            defect_counts[defect] = defect_counts.get(defect, 0) + 1
        write_case_pack(corpus_dir / case.case_id, case)
        samples.extend(build_field_samples(case, seq))
        seq += FIELDS_PER_CASE

    with stress_file.open("w", encoding="utf-8") as handle:
        for sample in samples:
            handle.write(json.dumps(sample, ensure_ascii=False) + "\n")

    manifest_path = corpus_dir / "SHA256SUMS.txt"
    entries = write_sha256_manifest(corpus_dir, manifest_path)

    return {
        "case_pack_count": count,
        "field_sample_count": len(samples),
        "encodings": encoding_counts,
        "defects": defect_counts,
        "artifact_count": len(entries),
        "corpus_dir": str(corpus_dir),
        "stress_file": str(stress_file),
        "seed": seed,
    }


def collect_stats(corpus_dir: Path, stress_file: Path) -> dict[str, Any]:
    """读既有产物统计规模（``--check`` 模式用）。"""
    case_packs = sorted(p for p in corpus_dir.iterdir() if p.is_dir()) if corpus_dir.exists() else []
    encodings: dict[str, int] = {}
    for case_dir in case_packs:
        record = case_dir / "出院记录.txt"
        if not record.exists():
            continue
        raw = record.read_bytes()
        for enc in ENCODINGS:
            try:
                raw.decode(enc)
            except UnicodeDecodeError:
                continue
            else:
                encodings[enc] = encodings.get(enc, 0) + 1
                break
    sample_count = 0
    if stress_file.exists():
        with stress_file.open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    sample_count += 1
    return {
        "case_pack_count": len(case_packs),
        "field_sample_count": sample_count,
        "encodings": encodings,
        "corpus_dir": str(corpus_dir),
        "stress_file": str(stress_file),
    }


def print_scale_report(stats: dict[str, Any], *, source: str = "synthetic") -> bool:
    """打印规模自检；返回是否全部达标。"""
    packs = stats["case_pack_count"]
    samples = stats["field_sample_count"]
    encodings = stats.get("encodings", {})
    pack_ok = packs >= MIN_CASE_PACKS
    sample_ok = samples >= MIN_FIELD_SAMPLES
    encoding_ok = all(encodings.get(enc, 0) > 0 for enc in ENCODINGS)

    print("=== 规模自检 ===")
    print(f"数据来源：{source}")
    print(f"住院病历包：{packs} 份（目标 ≥{MIN_CASE_PACKS}）{'达标' if pack_ok else '未达标'}")
    print(f"字段级样本：{samples} 条（目标 ≥{MIN_FIELD_SAMPLES}）{'达标' if sample_ok else '未达标'}")
    detail = "、".join(f"{enc}={encodings.get(enc, 0)}" for enc in ENCODINGS)
    print(f"编码覆盖：{detail}（目标：三种全覆盖）{'达标' if encoding_ok else '未达标'}")
    if stats.get("defects"):
        detail = "、".join(f"{k}={v}" for k, v in sorted(stats["defects"].items()))
        print(f"形态缺陷覆盖：{detail}")
    return pack_ok and sample_ok and encoding_ok


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成合成住院病历包与字段级压力样本")
    parser.add_argument("--count", type=int, default=320, help="生成的住院病历包份数")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="随机种子（固定即幂等）")
    parser.add_argument("--corpus-dir", default="data/corpus", help="语料输出目录")
    parser.add_argument(
        "--stress-file",
        default="tests/stress/stress_samples.jsonl",
        help="字段级样本输出文件（压力集，不参与通过判定）",
    )
    parser.add_argument("--check", action="store_true", help="只自检既有产物，不重新生成")
    args = parser.parse_args(list(argv) if argv is not None else None)

    corpus_dir = Path(args.corpus_dir)
    stress_file = Path(args.stress_file)

    if args.check:
        stats = collect_stats(corpus_dir, stress_file)
        ok = print_scale_report(stats, source="既有产物")
        return 0 if ok else 1

    stats = generate(
        count=args.count,
        seed=args.seed,
        corpus_dir=corpus_dir,
        stress_file=stress_file,
    )
    print(f"语料已生成：{stats['corpus_dir']}（{stats['artifact_count']} 个文件）")
    print(f"字段级样本：{stats['stress_file']}（{stats['field_sample_count']} 条）")
    ok = print_scale_report(stats, source="synthetic")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
