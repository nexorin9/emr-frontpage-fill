"""数据地基自检：规模、编码覆盖、幂等、与金标准的物理分开、断网降级。

三条硬约束在这里被钉住：

1. **规模**：≥300 份住院病历包、≥5000 条字段级样本，UTF-8 / GBK / GB18030 三种编码全覆盖。
2. **幂等**：固定 seed 再跑一遍，产物的 sha256 清单与样本文件逐字节相同。
3. **物理分开**：生成数据只进 ``tests/stress/`` 与 ``data/corpus/``，
   与 ``tests/gold/`` 不得有任何交集（文件名、case_id、sample_id 三层都查）。

另外守住**断网降级**：公开数据集拿不到时脚本仍须以退出码 0 结束，
并把降级原因写进来源清单 —— 拿不到数据不是构建失败，把降级藏起来才是。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from fetch_synthea import build_manifest, fetch  # noqa: E402
from synth_case_pack import (  # noqa: E402
    DEFAULT_SEED,
    ENCODINGS,
    MIN_CASE_PACKS,
    MIN_FIELD_SAMPLES,
    generate,
)

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from gold_loader import GOLD_DIR, load_annotations, load_stress_samples  # noqa: E402

CORPUS_DIR = PROJECT_ROOT / "data" / "corpus"
STRESS_FILE = PROJECT_ROOT / "tests" / "stress" / "stress_samples.jsonl"
MANIFEST_FILE = PROJECT_ROOT / "data" / "MANIFEST.json"

DATA_SUFFIXES = {".json", ".jsonl", ".csv", ".xlsx", ".txt"}


@pytest.fixture(scope="module")
def small_batch(tmp_path_factory) -> tuple[Path, Path, dict]:
    """现造一小批语料（12 份），供形态类断言用。

    不依赖 ``data/corpus/``：那目录在 ``.gitignore`` 里，发布出去的仓库没有它，
    形态断言不能因此就没人跑。
    """
    tmp = tmp_path_factory.mktemp("baseline")
    corpus = tmp / "corpus"
    stress = tmp / "stress_samples.jsonl"
    stats = generate(count=12, seed=DEFAULT_SEED, corpus_dir=corpus, stress_file=stress)
    return corpus, stress, stats


# ---------------------------------------------------------------- 规模


def test_corpus_scale_meets_targets():
    """语料规模达门槛：≥300 份病历包、≥5000 条字段级样本。

    ``data/corpus/`` 在 ``.gitignore`` 里（体积大、可重建），仓库里没有时跳过，
    但跳过的必须是「没生成」这一种情况，不能是「规模不达标」。
    """
    if not CORPUS_DIR.exists():
        pytest.skip("语料尚未生成；跑 `bash scripts/run_all.sh` 生成后再验规模")

    packs = [p for p in CORPUS_DIR.iterdir() if p.is_dir()]
    assert len(packs) >= MIN_CASE_PACKS, f"住院病历包只有 {len(packs)} 份，少于 {MIN_CASE_PACKS}"

    samples = load_stress_samples()
    assert len(samples) >= MIN_FIELD_SAMPLES, f"字段级样本只有 {len(samples)} 条，少于 {MIN_FIELD_SAMPLES}"


def test_committed_stress_samples_meet_field_target():
    """入库的 ``tests/stress/stress_samples.jsonl`` 本身就要够 5000 条。"""
    samples = load_stress_samples()
    assert len(samples) >= MIN_FIELD_SAMPLES, f"字段级样本只有 {len(samples)} 条，少于 {MIN_FIELD_SAMPLES}"


def test_small_batch_produces_twenty_samples_per_case(small_batch):
    """每份病历包产出 20 条字段级样本（12 × 20 = 240），这是 ≥5000 的来源。"""
    _, stress, stats = small_batch
    assert stats["field_sample_count"] == 12 * 20
    records = [json.loads(line) for line in stress.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == stats["field_sample_count"]


# ---------------------------------------------------------------- 编码覆盖


def test_corpus_covers_three_encodings(small_batch):
    """UTF-8 / GBK / GB18030 三种编码都要出现，且都要真的可解码。"""
    corpus, _, stats = small_batch
    for encoding in ENCODINGS:
        assert stats["encodings"].get(encoding, 0) > 0, f"语料里没有 {encoding} 编码的病例"

    # 逐个文件复核：GB18030 病例在 GBK 下必须解码失败（否则编码探测测不到差异）
    gb18030_packs = 0
    for case_dir in sorted(p for p in corpus.iterdir() if p.is_dir()):
        raw = (case_dir / "出院记录.txt").read_bytes()
        try:
            raw.decode("utf-8")
            continue  # 这是 UTF-8 病例
        except UnicodeDecodeError:
            pass
        try:
            raw.decode("gbk")
        except UnicodeDecodeError:
            gb18030_packs += 1
            raw.decode("gb18030")  # GB18030 必须能解
    assert gb18030_packs > 0, "没有一份病例在 GBK 下解不开 —— 编码覆盖是假的"


def test_gb18030_only_characters_are_present(small_batch):
    """GBK 装不下的生僻字确实落在 GB18030 病例里。"""
    corpus, _, _ = small_batch
    found = False
    for case_dir in sorted(p for p in corpus.iterdir() if p.is_dir()):
        raw = (case_dir / "出院记录.txt").read_bytes()
        try:
            raw.decode("utf-8")
            continue  # 这是 UTF-8 病例
        except UnicodeDecodeError:
            pass
        try:
            raw.decode("gbk")
            continue  # 这是 GBK 病例
        except UnicodeDecodeError:
            pass
        text = raw.decode("gb18030")  # 只剩 GB18030 病例能走到这里
        if "𪚥" in text or "䶮" in text:
            found = True
            break
    assert found, "GB18030 病例里没有 GBK 装不下的生僻字，编码探测测不到真实差异"


# ---------------------------------------------------------------- 幂等


def test_same_seed_produces_identical_artifacts(tmp_path):
    """固定 seed → 逐字节相同的产物。"""
    first = tmp_path / "a"
    second = tmp_path / "b"
    for root in (first, second):
        generate(
            count=6,
            seed=DEFAULT_SEED,
            corpus_dir=root / "corpus",
            stress_file=root / "stress.jsonl",
        )
    assert (first / "corpus" / "SHA256SUMS.txt").read_text(encoding="utf-8") == (
        second / "corpus" / "SHA256SUMS.txt"
    ).read_text(encoding="utf-8")
    assert (first / "stress.jsonl").read_bytes() == (second / "stress.jsonl").read_bytes()


def test_different_seed_produces_different_artifacts(tmp_path):
    """换 seed 必须换语料 —— 否则说明生成器根本没在用种子。"""
    first = tmp_path / "a"
    second = tmp_path / "b"
    generate(count=6, seed=DEFAULT_SEED, corpus_dir=first / "corpus", stress_file=first / "stress.jsonl")
    generate(count=6, seed=DEFAULT_SEED + 1, corpus_dir=second / "corpus", stress_file=second / "stress.jsonl")
    assert (first / "corpus" / "SHA256SUMS.txt").read_text(encoding="utf-8") != (
        second / "corpus" / "SHA256SUMS.txt"
    ).read_text(encoding="utf-8")


# ---------------------------------------------------------------- 真实形态


def test_generated_packs_exercise_adapter_failure_and_dirty_row_paths(small_batch):
    """语料要真的把适配器的失败路径与脏行路径跑出来，不是摆着好看。"""
    corpus, _, _ = small_batch
    missing_column_failures = 0
    skipped_rows = 0
    for case_dir in sorted(p for p in corpus.iterdir() if p.is_dir()):
        package = load_case_pack(case_dir)
        for result in package.failed_sources():
            if result.error_code == "E1003" and result.missing_columns:
                missing_column_failures += 1
        skipped_rows += sum(table.skipped_rows for table in package.tables)

    assert missing_column_failures > 0, "没有一份病历包触发「缺列 → 整源 failed」"
    assert skipped_rows > 0, "没有一份病历包含脏行 —— 脏行跳过与计数这条路径没被覆盖"


def test_generated_packs_carry_all_three_encodings_through_the_adapter(small_batch):
    """三种编码的病例都要能被适配层读成同一套内部结构。"""
    corpus, _, _ = small_batch
    seen: set[str] = set()
    for case_dir in sorted(p for p in corpus.iterdir() if p.is_dir()):
        package = load_case_pack(case_dir)
        assert package.documents, f"{case_dir.name} 没有读到文书"
        seen.add(package.documents[0].encoding)
    assert len(seen) >= 2, f"适配层只识别出 {seen} 一种编码"


# ---------------------------------------------------------------- 与金标准物理分开


def test_generated_data_never_lands_in_gold(small_batch):
    """生成数据不得出现在 ``tests/gold/``；两目录的文件名、case_id、sample_id 都要不撞。"""
    _, stress, _ = small_batch
    gold_files = {p.name for p in GOLD_DIR.iterdir() if p.is_file() and p.suffix in DATA_SUFFIXES}
    stress_files = {p.name for p in stress.parent.iterdir() if p.is_file() and p.suffix in DATA_SUFFIXES}
    assert not (gold_files & stress_files), f"压力集与金标准出现了同名数据文件：{gold_files & stress_files}"

    annotations = load_annotations()
    gold_case_ids = {a["case_id"] for a in annotations}
    gold_sample_ids = {a.get("sample_id") for a in annotations if a.get("sample_id")}

    records = [json.loads(line) for line in stress.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert records, "压力集是空的"
    assert not (gold_case_ids & {r["case_id"] for r in records}), "压力集混进了金标准的 case_id"
    assert not (gold_sample_ids & {r["sample_id"] for r in records}), "压力集样本编号与金标准撞号"


def test_stress_samples_declare_they_do_not_participate_in_verdict():
    """每条压力集样本都要写明「不参与通过判定」，且标了生成来源。"""
    for sample in load_stress_samples():
        assert sample.get("dataset") == "stress", f"{sample.get('sample_id')} 未标 dataset=stress"
        assert sample.get("generated_by"), f"{sample.get('sample_id')} 未标生成来源"
        assert "不参与" in sample.get("note", ""), f"{sample.get('sample_id')} 未声明不参与通过判定"


# ---------------------------------------------------------------- 断网降级


def test_fetch_degrades_gracefully_when_download_fails(monkeypatch):
    """下载失败 → 降级结论 + 明确原因 + 退出码仍为 0。"""
    import fetch_synthea

    def _boom(url: str, destination: Path, timeout: int) -> str:
        raise OSError("模拟断网")

    monkeypatch.setattr(fetch_synthea, "download", _boom)
    result = fetch_synthea.fetch(timeout=1)

    assert result["downloaded"] is False
    assert result["degradation_reason"], "降级时必须给出原因"
    assert "模拟断网" in result["degradation_reason"]


def test_manifest_marks_degradation_and_keeps_corpus_source_honest(tmp_path):
    """来源清单：语料来源与公开数据集溯源分开写，降级原因不能空着。"""
    manifest = build_manifest(
        {
            "downloaded": False,
            "url": "https://example.invalid/synthea.jar",
            "path": "",
            "sha256": "",
            "expected_sha256": "",
            "verification": "tofu",
            "attempts": ["模拟失败"],
            "degradation_reason": "模拟失败",
        },
        tmp_path / "corpus",
        tmp_path / "stress.jsonl",
    )
    assert manifest["corpus_source"] == "synthetic"
    assert manifest["degradation_reason"]
    assert manifest["synthea"]["downloaded"] is False
    assert manifest["synthea"]["usable_for_corpus"] is False
    assert manifest["synthea"]["license"]
    assert manifest["corpus"]["participates_in_verdict"] is False


def test_fetch_script_exits_zero_when_network_is_unavailable(tmp_path):
    """脚本级：断网时退出码必须是 0（降级不是失败）。"""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CF_SYNTHEA_URL": "http://127.0.0.1:9/synthea.jar",  # 必然连不通
        "CF_SYNTHEA_TIMEOUT": "2",
    }
    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "fetch_synthea.py"),
            "--manifest",
            str(tmp_path / "MANIFEST.json"),
            "--timeout",
            "2",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, f"降级时退出码应为 0，实际 {completed.returncode}\n{completed.stderr}"
    manifest = json.loads((tmp_path / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["corpus_source"] == "synthetic"
    assert manifest["degradation_reason"]
    assert manifest["synthea"]["downloaded"] is False


def test_manifest_on_disk_records_provenance_when_present():
    """若 ``data/MANIFEST.json`` 已生成，它必须记全来源、校验值与许可证。"""
    if not MANIFEST_FILE.exists():
        pytest.skip("来源清单尚未生成；跑 `bash scripts/run_all.sh` 后再验")
    manifest = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))
    assert manifest["corpus_source"] in {"synthetic", "synthea"}
    assert manifest["synthea"]["license"]
    assert manifest["synthea"]["license_url"]
    assert manifest["synthea"]["candidate_urls"]
    if manifest["synthea"]["downloaded"]:
        assert len(manifest["synthea"]["sha256"]) == 64, "下载成功却没记 sha256"
        assert manifest["synthea"]["path"].endswith(".jar")
