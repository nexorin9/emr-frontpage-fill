#!/usr/bin/env python3
"""生成一份「真实形态」的住院病历包样例（确定性、可重跑）。

样例刻意带上院内现场常见形态：
- 出院记录为 GB18030 编码，含 GBK 之外的多字节字符（仅 GB18030 能解）
- 结构化导出表为多表头 + 合并单元格 + 空入院病情栏 + 脏行 + 超长备注字段

所有标识均为占位样例（住院号示例-001 / 病案号示例-001），不含任何真实患者信息。

用法：python3 scripts/build_demo_fixture.py [--out tests/fixtures/case_pack_demo]
"""

from __future__ import annotations

import argparse
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

DISCHARGE_RECORD = """住院病案·出院记录

病案号：病案号示例-001
住院号：住院号示例-001
姓名：示例患者（脱敏样例）
科室：普通外科病区
性别：男　年龄：47岁
入院时间：2026-03-02 09:20
出院时间：2026-03-11 11:05
实际住院天数：9 天

一、入院情况
患者因急性化脓性阑尾炎急腹症入院。入院查体：体温 39.1℃，脉搏 102 次/分，
右下腹麦氏点压痛、反跳痛阳性，腹肌紧张。血常规示白细胞计数 16.8×10^9/L，
中性粒细胞比例 0.89。既往高血压病史 3 年，长期口服苯磺酸氨氯地平片，
血压控制在 130/80 mmHg 左右。否认糖尿病、冠心病病史。吸烟 20 年，每日 20 支。

二、诊疗经过
入院当日行急诊手术：腹腔镜下阑尾切除术。术中见阑尾化脓穿孔，腹腔内少量脓性渗液，
未发现粪瘘。术后予头孢哌酮他唑巴坦抗感染，予营养支持、补液等对症支持治疗。
患者术后恢复顺利，伤口愈合良好，无腹腔感染、无粘连性肠梗阻、无切口疝等并发症。
术后第 8 天予出院带药，定期门诊复诊。

三、出院诊断
1. 急性化脓性阑尾炎（穿孔性）
2. 急性化脓性腹膜炎
3. 高血压 3 级（极高危）

四、离院方式
治愈

五、手术操作
腹腔镜下阑尾切除术   2026-03-03

六、备注
本样例用于离线验证，含 GB18030 生僻字：髋、疝、蠡、蘡、鼹、郯、鸬、𪚥。
"""

LONG_NOTE = "阑尾周围脓肿并局限性腹膜炎，" * 300  # 超长字段，触发截断留痕

HEADERS = [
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
    "备注",
]


def build_discharge_record(path: Path) -> None:
    path.write_bytes(DISCHARGE_RECORD.encode("gb18030"))


def build_structured_table(path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "住院病案首页（结构化导出）"

    # 第 1 行：标题（合并）
    sheet.cell(row=1, column=1, value="住院病案首页 · 结构化导出（脱敏样例）")
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=11)
    sheet.cell(row=1, column=1).font = Font(bold=True, size=12)
    sheet.cell(row=1, column=1).alignment = Alignment(horizontal="center")

    # 第 2 行：分组表头（合并）
    sheet.cell(row=2, column=1, value="住院登记")
    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=2)
    sheet.cell(row=2, column=3, value="出院诊断")
    sheet.merge_cells(start_row=2, start_column=3, end_row=2, end_column=6)
    sheet.cell(row=2, column=7, value="手术操作")
    sheet.merge_cells(start_row=2, start_column=7, end_row=2, end_column=11)

    # 第 3 行：字段名表头
    for idx, name in enumerate(HEADERS, start=1):
        sheet.cell(row=3, column=idx, value=name)

    rows = [
        # 主要诊断
        ["住院号示例-001", "病案号示例-001", "主要诊断", "急性化脓性阑尾炎（穿孔性）", "K35.9", "有", None, None, None, None, None],
        # 其他诊断
        ["住院号示例-001", "病案号示例-001", "其他诊断", "急性化脓性腹膜炎", "K35.9", "有", None, None, None, None, None],
        # 其他诊断：入院病情栏留空（院内常见漏填）
        ["住院号示例-001", "病案号示例-001", "其他诊断", "高血压 3 级（极高危）", "I10.05", None, None, None, None, None, None],
        # 手术行：主手术标识 = 1；备注为超长字段
        ["住院号示例-001", "病案号示例-001", None, None, None, None, "腹腔镜下阑尾切除术", "47.07", "2026-03-03", "1", LONG_NOTE],
        # 脏行：内容列全是占位垃圾值，应被跳过并计数
        ["住院号示例-001", "病案号示例-001", "其他诊断", "NULL", "NULL", None, None, None, None, None, None],
    ]
    for offset, row in enumerate(rows, start=4):
        for idx, value in enumerate(row, start=1):
            sheet.cell(row=offset, column=idx, value=value)

    # 末尾追加一条完全空行（脏行）
    sheet.cell(row=4 + len(rows), column=1, value=None)

    widths = {"A": 16, "B": 16, "C": 12, "D": 30, "E": 12, "F": 12, "G": 24, "H": 12, "I": 14, "J": 10, "K": 40}
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width

    workbook.save(path)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成住院病历包样例")
    parser.add_argument("--out", default="tests/fixtures/case_pack_demo")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    build_discharge_record(out_dir / "出院记录.txt")
    build_structured_table(out_dir / "住院病案首页_结构化导出.xlsx")
    print(f"样例病历包已生成：{out_dir}")
    for path in sorted(out_dir.iterdir()):
        print(f"  - {path.name}（{path.stat().st_size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
