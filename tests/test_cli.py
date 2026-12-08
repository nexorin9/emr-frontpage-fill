"""运维通道（CLI）子命令的测试：run / replay / export / eval / doctor。

这些子命令是**运维与排障通道**，不是岗位日常入口 —— 编码员日常在桌面窗口里
干活，CLI 用来在窗口之外做「跑一份 / 复盘一单 / 导一批 / 跑回归 / 自检环境」。

测的不只是「命令跑得起来」，还有几条纪律：

1. **doctor 不打印密钥明文** —— 自检日志经常被贴进工单，贴出去就是泄露；
2. **export 的审计行分得清候选态与已确认态** —— 没确认过的事不能写成确认过；
3. **replay 能从轨迹重建候选与出处**，且锚点校验随原文走（原文被改写要报漂移）；
4. **eval 只读人工标注的金标准**，门槛不达标不掩盖；
5. **run 的守门结论不许有假阳性** —— 同一结论的两种写法（结构化来源带编码、
   文书只给结论）不算「两个主要诊断」。
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from frontpage_fill.audit.ledger import AUDIT_COLUMNS
from frontpage_fill.cli import main as cli_main
from frontpage_fill.errors import ErrorCode, ExtractionError

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "case_pack_demo"

#: 假凭据的哨兵值 —— doctor 输出里**不许**出现它们。
SECRET_SENTINELS = {
    "CF_MODEL_API_KEY": "SENTINEL-MODEL-KEY-8f3a",
    "CF_MPI_TOKEN": "SENTINEL-MPI-TOKEN-4b21",
    "CF_MPI_APP_KEY": "SENTINEL-MPI-APPKEY-9c07",
    "CF_HIS_PASSWORD": "SENTINEL-HIS-PASSWORD-1d55",
    "CF_REPORT_TOKEN": "SENTINEL-REPORT-TOKEN-6e92",
}


def _cli_env() -> dict[str, str]:
    """子进程环境：带上 ``src``，并把凭据哨兵清掉（不继承真实环境变量）。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CF_")}
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    for name in SECRET_SENTINELS:
        env.pop(name, None)
    return env


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


# —— 1. run ——


def test_run_writes_candidates_guard_report_and_trace(tmp_path, capsys):
    """运维跑单：候选 CSV + 守门报告 + 取材轨迹三样都落盘。"""
    out_dir = tmp_path / "run"
    code = cli_main(
        ["run", "--case", str(FIXTURE_DIR), "--out", str(out_dir), "--operator", "李编码员"]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err

    candidates = out_dir / "frontpage-candidates.csv"
    guard = out_dir / "guard-report.json"
    trace = out_dir / "frontpage-run.json"
    assert candidates.exists() and guard.exists() and trace.exists()

    rows = _read_csv_rows(candidates)
    assert rows, "候选 CSV 不得为空行"
    assert {row["字段名"] for row in rows} >= {"主要诊断", "主要手术"}

    report = json.loads(guard.read_text(encoding="utf-8"))
    assert report["operator"] == "李编码员"
    assert report["ok"] is True, f"样例病历包不该有硬违规：{report['violations']}"
    assert report["violations"] == []
    # 守门逐条规则结论都在报告里（R2 / R3 / R8 / R12 / R13 / R5）。
    assert {item["rule_id"] for item in report["outcomes"]} >= {"R2", "R3", "R8"}

    document = json.loads(trace.read_text(encoding="utf-8"))
    assert document["converged"] is True
    assert document["candidates"], "轨迹里必须留候选，复盘靠它重建"
    assert document["case"]["inpatient_no"] == "住院号示例-001"


def test_run_guard_has_no_false_positive_on_same_conclusion(tmp_path, capsys):
    """同一结论的两种写法（文书只给结论 / 结构化来源挂编码）不算两个主要诊断。

    这是接线运维通道时撞出来的真缺陷：R2 / R3 按原文去重，把
    「急性化脓性阑尾炎（穿孔性）」与「急性化脓性阑尾炎（穿孔性）（K35.9）」
    当成两个取值，于是把一份填得对的首页误判成「有两个主要诊断」。
    """
    out_dir = tmp_path / "run2"
    assert cli_main(["run", "--case", str(FIXTURE_DIR), "--out", str(out_dir)]) == 0
    capsys.readouterr()

    report = json.loads((out_dir / "guard-report.json").read_text(encoding="utf-8"))
    r2 = next(item for item in report["outcomes"] if item["rule_id"] == "R2")
    r3 = next(item for item in report["outcomes"] if item["rule_id"] == "R3")
    assert r2["status"] == "pass", r2["message"]
    assert r3["status"] == "pass", r3["message"]
    assert r2["context"]["count"] == 1
    assert r3["context"]["count"] == 1


def test_run_reports_not_converged_with_exit_code_3(tmp_path, capsys):
    """编排未收敛：退出码 3，且缺口字段清单要打出来（不是静默退出）。

    造法：出院诊断表缺「诊断名称」列 → 该来源整源 failed → 主要诊断落
    **failed**（不是 absent）→ 缺口且阻塞 → 不收敛。
    """
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "出院诊断.csv").write_text(
        "诊断类型,诊断代码\n主要诊断,K35.9\n", encoding="utf-8"
    )
    code = cli_main(["run", "--case", str(broken), "--out", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 3, captured.out + captured.err
    assert "未收敛" in captured.out
    assert "缺口字段" in captured.out
    assert "主要诊断" in captured.out


# —— 2. replay ——


def test_replay_rebuilds_candidates_and_evidence(tmp_path, capsys):
    """复盘：从轨迹 JSON 重建字段候选与出处，输出可读复盘文本。"""
    out_dir = tmp_path / "run"
    assert cli_main(["run", "--case", str(FIXTURE_DIR), "--out", str(out_dir)]) == 0
    capsys.readouterr()

    replay_dir = tmp_path / "replay"
    code = cli_main(["replay", "--trace", str(out_dir / "frontpage-run.json"), "--out", str(replay_dir)])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err

    # 复盘文本里能看到：栏名、取值、出处定位、原文句、锚点校验结论。
    assert "主要诊断" in captured.out
    assert "急性化脓性阑尾炎（穿孔性）" in captured.out
    assert "第 25 行" in captured.out
    assert "锚点校验：verified" in captured.out

    report = json.loads((replay_dir / "replay-report.json").read_text(encoding="utf-8"))
    assert report["kind"] == "candidates"
    assert report["inpatient_no"] == "住院号示例-001"
    names = {item["field_name"] for item in report["candidates"]}
    assert "主要诊断" in names
    anchored = [item for item in report["candidates"] if item["evidence"]]
    assert anchored, "复盘必须重建出处锚点"
    # 文书那条候选的锚点：出院记录第 25 行、字符 472-485、原文句逐字相等。
    doc_anchor = next(
        item
        for item in anchored
        if item["evidence"]["doc_id"].endswith("出院记录.txt")
        and item["field_name"] == "主要诊断"
    )
    assert doc_anchor["evidence"]["line_no"] == 25
    assert doc_anchor["evidence"]["char_start"] == 472
    assert doc_anchor["evidence"]["char_end"] == 485
    assert doc_anchor["evidence"]["quote"] == "急性化脓性阑尾炎（穿孔性）"
    assert (replay_dir / "replay-report.txt").exists()


def test_replay_from_audit_trace_batch(tmp_path, capsys):
    """复盘也能吃「可审计轨迹批次」：里面有工具调用与同批的审计行。"""
    out_dir = tmp_path / "run"
    assert cli_main(["run", "--case", str(FIXTURE_DIR), "--out", str(out_dir)]) == 0
    capsys.readouterr()

    batches = list(out_dir.glob("trace-*-v1.json"))
    assert batches, "轨迹批次应落一份"
    replay_dir = tmp_path / "replay2"
    code = cli_main(["replay", "--trace", str(batches[0]), "--out", str(replay_dir)])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert "工具调用" in captured.out

    report = json.loads((replay_dir / "replay-report.json").read_text(encoding="utf-8"))
    assert report["kind"] == "audit"
    assert report["tool_calls"], "轨迹批次的工具调用留痕应被重建"


def test_replay_rejects_broken_trace_file(tmp_path, capsys):
    """轨迹文件结构不认得：显式报错（E3102），不静默给一份空复盘。

    底座抛 ``ExtractionError``（带错误码），CLI 把它变成退出码 2 + 错误行 ——
    排障的人看得见是哪一码，不必猜。
    """
    from frontpage_fill.ops.replay import load_replay_source

    broken = tmp_path / "broken-trace.json"
    broken.write_text(json.dumps({"hello": "world"}), encoding="utf-8")

    with pytest.raises(ExtractionError) as excinfo:
        load_replay_source(broken)
    assert excinfo.value.code is ErrorCode.TRACE_REPLAY_INVALID

    code = cli_main(["replay", "--trace", str(broken), "--out", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 2
    assert "E3102" in captured.err


# —— 3. export ——


def test_export_writes_three_artifacts(tmp_path, capsys):
    """导出三件套：填报表 xlsx + 审计行 csv + 轨迹 JSON。"""
    out_dir = tmp_path / "run"
    assert cli_main(["run", "--case", str(FIXTURE_DIR), "--out", str(out_dir)]) == 0
    capsys.readouterr()

    export_dir = tmp_path / "export"
    code = cli_main(
        ["export", "--trace", str(out_dir / "frontpage-run.json"), "--out", str(export_dir)]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err

    xlsx = list(export_dir.glob("*-填报表.xlsx"))
    csvs = list(export_dir.glob("*-审计行.csv"))
    traces = list(export_dir.glob("*-轨迹.json"))
    assert len(xlsx) == 1 and len(csvs) == 1 and len(traces) == 1
    # 文件名带住院号与提交版本（与幂等键同源）。
    assert "住院号示例-001" in xlsx[0].name and "v1" in xlsx[0].name

    rows = _read_csv_rows(csvs[0])
    assert list(rows[0].keys()) == AUDIT_COLUMNS
    assert rows, "审计行不得为空"
    assert {row["字段名"] for row in rows} >= {"主要诊断", "主要手术"}

    # 未确认时导出的是**候选态**：动作写明「未确认（候选态）」，确认人留空。
    for row in rows:
        assert row["动作"] == "未确认（候选态）"
        assert row["确认人"] == ""
        assert row["确认时间"] == ""
    assert "候选态" in captured.out

    from openpyxl import load_workbook

    sheet = load_workbook(xlsx[0]).active
    assert sheet.title == "病案首页填报表"
    headers = [cell.value for cell in sheet[1]]
    assert headers[:5] == ["字段名", "取值", "取值状态", "确认状态", "出处文书"]
    assert sheet.freeze_panes == "A2", "表头要冻结（往下翻时列名一直看得见）"
    # 一栏一行：行数 = 表头 + 栏数。
    assert sheet.max_row == 1 + len(rows)


def test_export_uses_confirmed_audit_rows_when_provided(tmp_path, capsys):
    """给了确认台账就导台账原样：确认人与确认时间都在。"""
    out_dir = tmp_path / "run"
    assert cli_main(["run", "--case", str(FIXTURE_DIR), "--out", str(out_dir)]) == 0
    capsys.readouterr()

    audit_csv = tmp_path / "audit.csv"
    with audit_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=AUDIT_COLUMNS)
        writer.writeheader()
        writer.writerow(
            {
                "字段名": "主要诊断",
                "取值状态": "filled",
                "失败类型": "",
                "动作": "采纳",
                "候选值": "急性化脓性阑尾炎（穿孔性）",
                "最终值": "急性化脓性阑尾炎（穿孔性）",
                "出处文书": "出院记录",
                "出处定位": "出院记录（出院记录.txt）第 25 行 字符 472-485",
                "原文句": "急性化脓性阑尾炎（穿孔性）",
                "依据": "国卫办医发〔2016〕24号",
                "模型调用": "doc_extract",
                "确认人": "李编码员",
                "确认时间": "2026-12-08 09:30:00",
                "变更原因": "",
            }
        )

    export_dir = tmp_path / "export2"
    code = cli_main(
        [
            "export",
            "--trace",
            str(out_dir / "frontpage-run.json"),
            "--audit",
            str(audit_csv),
            "--out",
            str(export_dir),
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err

    rows = _read_csv_rows(list(export_dir.glob("*-审计行.csv"))[0])
    assert len(rows) == 1
    assert rows[0]["确认人"] == "李编码员"
    assert rows[0]["动作"] == "采纳"
    assert "人工确认台账" in captured.out


def test_export_requires_a_source(tmp_path, capsys):
    """既没 --trace 也没 --case：参数错误退出码 2，不是静默导出空表。"""
    code = cli_main(["export", "--out", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 2
    assert "--trace" in captured.err


def test_export_from_case_runs_extraction_first(tmp_path, capsys):
    """--case 入口：现跑一份再导（不必先跑 run）。"""
    export_dir = tmp_path / "export3"
    code = cli_main(["export", "--case", str(FIXTURE_DIR), "--out", str(export_dir)])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert list(export_dir.glob("*-填报表.xlsx"))
    assert list(export_dir.glob("*-审计行.csv"))
    assert list(export_dir.glob("*-轨迹.json"))


# —— 4. eval ——


def test_eval_reports_thresholds_and_writes_report(tmp_path, capsys):
    """金标准回归：三个数 + 门槛结论 + 报告落盘。"""
    code = cli_main(["eval", "--out", str(tmp_path / "reports")])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert "precision" in captured.out and "recall" in captured.out and "拒判率" in captured.out

    report = json.loads((tmp_path / "reports" / "gold-matrix.json").read_text(encoding="utf-8"))
    tool = report["tool_level"]
    assert tool["precision"] >= 0.90, tool
    assert tool["recall"] >= 0.85, tool
    assert (tmp_path / "reports" / "gold-matrix.md").exists()
    # 只读人工标注的金标准，不掺生成集。
    assert report["gold_source"].endswith("tests/gold/annotations.jsonl")


# —— 5. doctor ——


def test_doctor_reports_config_without_printing_secrets(tmp_path, capsys, monkeypatch):
    """doctor：凭据位只报「有没有配」，**不报明文**。"""
    for name in list(os.environ):
        if name.startswith("CF_"):
            monkeypatch.delenv(name, raising=False)
    for name, value in SECRET_SENTINELS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CF_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("CF_MODEL_NAME", "院内自建模型")
    monkeypatch.setenv("CF_MPI_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("CF_HOME", str(tmp_path / "home"))

    code = cli_main(["doctor"])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err

    for name, secret in SECRET_SENTINELS.items():
        assert secret not in captured.out, f"{name} 的明文出现在了自检输出里"
    assert "已配置" in captured.out
    assert "凭据位（不显示）" in captured.out
    # 端点只显示主机:端口，不显示路径与查询串。
    assert "127.0.0.1:9" in captured.out
    assert "/v1" not in captured.out


def test_doctor_reports_missing_required_variables(tmp_path, capsys, monkeypatch):
    """必填项缺失：退出码 5，且把缺哪几项点名。"""
    for name in list(os.environ):
        if name.startswith("CF_"):
            monkeypatch.delenv(name, raising=False)

    code = cli_main(["doctor"])
    captured = capsys.readouterr()
    assert code == 5, captured.out
    assert "缺失" in captured.out
    assert "CF_MODEL_BASE_URL" in captured.out
    assert "CF_MPI_TOKEN" in captured.out


def test_doctor_json_output_is_machine_readable(tmp_path, capsys, monkeypatch):
    """doctor --json：给脚本消费的结构化结论。"""
    for name in list(os.environ):
        if name.startswith("CF_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CF_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("CF_MODEL_API_KEY", SECRET_SENTINELS["CF_MODEL_API_KEY"])
    monkeypatch.setenv("CF_MODEL_NAME", "院内自建模型")

    code = cli_main(["doctor", "--json"])
    captured = capsys.readouterr()
    assert code == 5, "还缺 MPI 三项，应当报缺失"
    report = json.loads(captured.out)
    assert report["required_total"] >= 6
    assert "CF_MODEL_BASE_URL" not in report["missing_required"]
    assert SECRET_SENTINELS["CF_MODEL_API_KEY"] not in captured.out


def test_doctor_via_module_entrypoint_does_not_leak(tmp_path):
    """真跑 ``python -m frontpage_fill.cli doctor``：退出码与不泄密都要成立。"""
    env = _cli_env()
    env["CF_MODEL_BASE_URL"] = "http://127.0.0.1:9/v1"
    env["CF_MODEL_API_KEY"] = SECRET_SENTINELS["CF_MODEL_API_KEY"]
    env["CF_MODEL_NAME"] = "院内自建模型"
    env["CF_MPI_BASE_URL"] = "http://127.0.0.1:9"
    env["CF_MPI_TOKEN"] = SECRET_SENTINELS["CF_MPI_TOKEN"]
    env["CF_MPI_APP_KEY"] = SECRET_SENTINELS["CF_MPI_APP_KEY"]
    env["CF_HOME"] = str(tmp_path / "home")

    result = subprocess.run(
        [sys.executable, "-m", "frontpage_fill.cli", "doctor"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for secret in SECRET_SENTINELS.values():
        assert secret not in result.stdout
        assert secret not in result.stderr


# —— 6. 入站形态选择：三种取数形态都能从运维通道复现 ——


def test_run_with_file_source_is_unchanged(tmp_path, capsys):
    """默认形态（文件投递）行为不变：候选 CSV + 守门报告 + 轨迹三样都落。"""
    out_dir = tmp_path / "file-run"
    code = cli_main(["run", "--case", str(FIXTURE_DIR), "--out", str(out_dir)])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert "入站形态：文件投递" in captured.out
    assert (out_dir / "frontpage-candidates.csv").exists()
    assert (out_dir / "guard-report.json").exists()
    assert (out_dir / "frontpage-run.json").exists()


def test_run_with_his_source_produces_same_case_pack(tmp_path, capsys, monkeypatch):
    """``--source his``：从 HIS 只读视图取同一份病历包，走同一条编排路径。

    取数形态换的是「从哪里取」，不是「怎么编排」：三条路取回来的都是同一个
    ``CasePackage``，下游候选、守门、轨迹完全同构（conformance 测试逐字段钉住）。
    """
    sys.path.insert(0, str(Path(__file__).parent))
    from his_fixture import INPATIENT_NO, build_his_db, dsn_for

    db = build_his_db(tmp_path / "his_view.db", variant="ok")
    monkeypatch.setenv("CF_HIS_DSN", dsn_for(db))
    monkeypatch.setenv("CF_HIS_USER", "只读账号")
    monkeypatch.setenv("CF_HIS_PASSWORD", "只读口令")

    out_dir = tmp_path / "his-run"
    code = cli_main(
        [
            "run",
            "--source",
            "his",
            "--inpatient-no",
            INPATIENT_NO,
            "--out",
            str(out_dir),
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert "入站形态：HIS 只读视图" in captured.out
    assert INPATIENT_NO in captured.out

    rows = _read_csv_rows(out_dir / "frontpage-candidates.csv")
    assert rows
    # HIS 视图这一路不承载自由文书：文书抽取落 absent（来源中确无），
    # 结构化来源落 filled。**一条 failed 都没有** —— 查不到与查挂了是两回事。
    assert "failed" not in {row["状态"] for row in rows}
    assert {row["来源工具"] for row in rows} == {"doc_extract", "structured_source"}
    filled = [row for row in rows if row["状态"] == "filled"]
    assert {row["来源工具"] for row in filled} == {"structured_source"}
    primary = next(
        row
        for row in filled
        if row["字段名"] == "主要诊断" and row["来源工具"] == "structured_source"
    )
    assert primary["候选值"] == "急性化脓性阑尾炎（穿孔性）（K35.9）"
    # 病案号由 HIS 住院登记给出 —— 权威主键来自 HIS，不是文件里带的。
    report = json.loads((out_dir / "guard-report.json").read_text(encoding="utf-8"))
    assert report["inpatient_no"] == INPATIENT_NO


def test_run_with_report_source_produces_same_case_pack(tmp_path, capsys, monkeypatch):
    """``--source report``：从 LIS/PACS 报告接口取同一份病历包。

    这一路只承载报告正文（无结构化来源、无住院登记），因此主要诊断落
    ``absent``（来源中确无）而**不是** ``failed`` —— 报告接口没查到与查询
    挂了是两回事，三态不能混。

    退出码是 **7**（守门硬违规），不是 0：这一路取回来的东西按首页规则确实
    不合格 —— R2「主要诊断唯一」在 0 个主要诊断时报硬违规（这与「取材失败」
    不同：失败落到 R2 是 ``indeterminate``，判不了而不是判不合格）。这一路
    本来就取不到首页必备项，守门据实报出来，正是运维通道要的效果。
    """
    sys.path.insert(0, str(Path(__file__).parent))
    from conformance_support import (
        base_url_of,
        default_responder,
        report_env,
        start_report_server,
        stop_report_server,
    )

    server, _ = start_report_server(default_responder())
    try:
        for name, value in report_env(base_url_of(server)).items():
            monkeypatch.setenv(name, value)
        out_dir = tmp_path / "report-run"
        code = cli_main(
            [
                "run",
                "--source",
                "report",
                "--inpatient-no",
                "住院号示例-001",
                "--out",
                str(out_dir),
            ]
        )
        captured = capsys.readouterr()
        assert code == 7, captured.out + captured.err
        assert "入站形态：LIS/PACS 报告接口" in captured.out

        rows = _read_csv_rows(out_dir / "frontpage-candidates.csv")
        assert rows
        # 这一路没有诊断来源 → absent，且**一条 failed 都没有**。
        assert {row["状态"] for row in rows} <= {"filled", "absent"}
        assert "failed" not in {row["状态"] for row in rows}

        # 守门据实报：R2 硬违规，且原因写明是「来源中确无」而不是「取材失败」。
        report = json.loads((out_dir / "guard-report.json").read_text(encoding="utf-8"))
        r2 = next(item for item in report["outcomes"] if item["rule_id"] == "R2")
        assert r2["status"] == "violation", r2
        assert "来源中确无" in r2["message"], r2["message"]
        assert "取材失败" not in r2["message"], r2["message"]
        assert report["violations"], "有硬违规时守门报告必须列出"
    finally:
        stop_report_server(server)


def test_run_source_requires_the_matching_argument(tmp_path, capsys):
    """形态与参数不配套：显式报错退出码 2，不静默拿空包继续跑。

    「参数没给」与「来源里确无」是两种完全不同的现场，混起来会把排障引到
    错误的方向上。
    """
    code = cli_main(["run", "--source", "his", "--out", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 2
    assert "E1105" in captured.err
    assert "--inpatient-no" in captured.err

    code = cli_main(["run", "--source", "file", "--out", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 2
    assert "E1001" in captured.err
    assert "--case" in captured.err


def test_run_rejects_unknown_source(tmp_path, capsys):
    """未知形态：argparse 直接拒（choices 生效），不猜。"""
    with pytest.raises(SystemExit) as excinfo:
        cli_main(["run", "--source", "carrier-pigeon", "--out", str(tmp_path / "out")])
    assert excinfo.value.code == 2


def test_all_three_sources_converge_to_same_internal_structure(tmp_path, monkeypatch):
    """三种形态取回来的病历包是**同一个内部结构**（逐字段相等）。

    这是「换形态换的是素材来源，不是业务逻辑」的根据：同一份数据走三路，
    顶层字段名、结构化内容、报告正文都相等 —— 编排层因此可以完全无视形态。
    """
    sys.path.insert(0, str(Path(__file__).parent))
    from conformance_support import (
        base_url_of,
        collect_three_routes,
        default_responder,
        project,
        report_env,
        start_report_server,
        stop_report_server,
        structure_signature,
    )

    server, _ = start_report_server(default_responder())
    try:
        for name, value in report_env(base_url_of(server)).items():
            monkeypatch.setenv(name, value)
        routes = collect_three_routes(tmp_path / "routes")
        file_package, his_package, report_package = (
            routes["file_drop"],
            routes["his_view"],
            routes["report_api"],
        )

        # 同一结构：字段名签名一致（不比包装，只比结构）。
        #
        # 比法按**同类元素**比，不做三路整份签名的相等：HIS 只读视图这一路
        # 不承载自由文书（文书是结构化字段），报告接口这一路不承载结构化来源
        # —— 某一路没带的那类元素，其字段名由另一路的同类元素担保
        # （见 ``conformance_support.structure_signature`` 的口径，
        # 同一口径在 ``tests/test_conformance.py`` 里逐条钉住）。
        file_sig = structure_signature(file_package)
        his_sig = structure_signature(his_package)
        report_sig = structure_signature(report_package)

        # 顶层字段名：三路完全一致（内部结构不因取数形态而变）。
        assert file_sig["package_fields"] == his_sig["package_fields"]
        assert file_sig["package_fields"] == report_sig["package_fields"]

        # 结构化来源：文件投递与 HIS 只读视图两路都带，字段名必须一致。
        assert file_sig["table_fields"] == his_sig["table_fields"]
        assert file_sig["table_fields"], "两路都带了结构化来源，字段名不该为空"

        # 自由文书：文件投递与报告接口两路都带，字段名必须一致。
        assert file_sig["document_fields"] == report_sig["document_fields"]
        assert file_sig["document_fields"], "两路都带了文书，字段名不该为空"

        # 来源结果：三路都带，字段名必须一致。
        assert file_sig["source_result_fields"] == his_sig["source_result_fields"]
        assert his_sig["source_result_fields"] == report_sig["source_result_fields"]

        # 同一内容：投影掉表名 / doc_id 等包装后，三路取到的业务内容逐字段相等。
        file_view = project(file_package)
        his_view = project(his_package)
        report_view = project(report_package)

        # 住院登记：住院号三路一致 —— 权威主键每一路都带着（绑定靠它）。
        assert file_view["registration"]["住院号"] == his_view["registration"]["住院号"]
        assert file_view["registration"]["住院号"] == report_view["registration"]["住院号"]
        # 病案号 / 入院时间 / 出院时间由**住院登记**给出，报告接口这一路不承载
        # 住院登记 → 这三项是空值（来源中确无），不是取材失败。
        for key in ("病案号", "入院时间", "出院时间"):
            assert file_view["registration"][key] == his_view["registration"][key], key
            assert report_view["registration"][key] == "", key

        # 诊断 / 手术 / 医嘱：HIS 视图这一路与文件投递这一路逐条相等。
        for key in ("diagnoses", "operations", "orders"):
            assert file_view[key] == his_view[key], key
        # 报告接口这一路不承载结构化来源 → 空（来源中确无）。
        for key in ("diagnoses", "operations", "orders"):
            assert report_view[key] == [], key

        # 报告正文：文件投递这一路与报告接口这一路逐字相等。
        assert file_view["documents"] == report_view["documents"]
        # 带检查号的报告条目只有报告接口这一路有（文件投递那路把正文作文书收）。
        assert file_view["reports"] == {}
        assert report_view["reports"] and set(report_view["reports"]) == {
            "EX-P-001",
            "EX-L-001",
            "EX-I-001",
        }
    finally:
        stop_report_server(server)


# —— 7. doctor 覆盖产品真正读到的配置位 ——


def test_doctor_reports_external_table_positions(tmp_path, capsys, monkeypatch):
    """外置表（字典表 / 规则表 / 模板表 / 映射表）也要自检。

    表读不动却没人在自检里看出来，是最难查的一类现场故障：表读不动时报的是
    E2101 / E1109 / E2401 / E2501，而失败发生在**取材途中**，报错的人往往
    不知道是环境没配好。
    """
    for name in list(os.environ):
        if name.startswith("CF_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CF_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("CF_MODEL_API_KEY", SECRET_SENTINELS["CF_MODEL_API_KEY"])
    monkeypatch.setenv("CF_MODEL_NAME", "院内自建模型")
    monkeypatch.setenv("CF_MPI_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("CF_MPI_TOKEN", SECRET_SENTINELS["CF_MPI_TOKEN"])
    monkeypatch.setenv("CF_MPI_APP_KEY", SECRET_SENTINELS["CF_MPI_APP_KEY"])

    # 一份**存在的**表 + 一份**不存在的**表 + 一份**不是文件**的路径。
    good = tmp_path / "icd.json"
    good.write_text("{}", encoding="utf-8")
    missing = tmp_path / "missing.json"
    not_a_file = tmp_path / "a-directory"
    not_a_file.mkdir()
    monkeypatch.setenv("CF_ICD_DICTIONARY", str(good))
    monkeypatch.setenv("CF_FRONTPAGE_TEMPLATE", str(missing))
    monkeypatch.setenv("CF_ADAPTER_FIELD_MAP", str(not_a_file))

    code = cli_main(["doctor"])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert "CF_ICD_DICTIONARY" in captured.out
    assert "可读" in captured.out
    assert "文件不存在" in captured.out
    assert "不是文件" in captured.out
    # 未配置的表要说清会退回随包默认表，而不是让人猜。
    assert "CF_ICD_BUSINESS_RULES" in captured.out
    assert "将用随包默认表" in captured.out


def test_doctor_flags_missing_icd_dictionary_as_default_table(tmp_path, capsys, monkeypatch):
    """ICD 字典表没配：自检要说清「用的是随包默认表」，别让人以为在用全量库。

    随包默认表只覆盖样例病历包里的 3 个编码 —— 不点破这一句，编码员会以为
    查不到就是「医院没这个编码」。
    """
    for name in list(os.environ):
        if name.startswith("CF_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CF_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("CF_MODEL_API_KEY", SECRET_SENTINELS["CF_MODEL_API_KEY"])
    monkeypatch.setenv("CF_MODEL_NAME", "院内自建模型")
    monkeypatch.setenv("CF_MPI_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("CF_MPI_TOKEN", SECRET_SENTINELS["CF_MPI_TOKEN"])
    monkeypatch.setenv("CF_MPI_APP_KEY", SECRET_SENTINELS["CF_MPI_APP_KEY"])

    code = cli_main(["doctor"])
    captured = capsys.readouterr()
    assert code == 0
    assert "CF_ICD_DICTIONARY" in captured.out
    assert "将用随包默认表" in captured.out
    assert "3 个编码" in captured.out


def test_doctor_still_prints_no_secret_for_external_tables(tmp_path, capsys, monkeypatch):
    """新增的外置表配置位也不许带出凭据明文。"""
    for name in list(os.environ):
        if name.startswith("CF_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CF_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("CF_MODEL_API_KEY", SECRET_SENTINELS["CF_MODEL_API_KEY"])
    monkeypatch.setenv("CF_MODEL_NAME", "院内自建模型")
    monkeypatch.setenv("CF_MPI_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("CF_MPI_TOKEN", SECRET_SENTINELS["CF_MPI_TOKEN"])
    monkeypatch.setenv("CF_MPI_APP_KEY", SECRET_SENTINELS["CF_MPI_APP_KEY"])
    # 表路径里带一个像口令的片段 —— 路径是要显示的（排障要知道读的是哪张表），
    # 但凭据位的明文一个都不能出现。
    monkeypatch.setenv("CF_ICD_DICTIONARY", str(tmp_path / "dictionary.json"))

    code = cli_main(["doctor"])
    captured = capsys.readouterr()
    assert code == 0
    for secret in SECRET_SENTINELS.values():
        assert secret not in captured.out
