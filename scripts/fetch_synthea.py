#!/usr/bin/env python3
"""公开数据集获取：Synthea 下载 + sha256 校验 + 来源清单落盘。

**断网降级是设计内的，不是异常。** 院内网、CI 与离线交付环境往往拿不到外网，
脚本必须在公开数据集不可得时照样把语料跑出来，并把降级原因如实写进
``data/MANIFEST.json``（``source=synthetic`` + ``degradation_reason``）。
按设计，本脚本**永远以退出码 0 结束** —— 拿不到公开数据不是构建失败，
把降级原因藏起来才是。

校验口径：

- 若设置了 ``CF_SYNTHEA_SHA256``，下载件的 sha256 必须与之相等，否则丢弃并降级；
- 若未设置，则按「首次信任」记录实测 sha256 并在终端与清单里**显式标注**待固定，
  避免出现「校验通过」却根本没校验的假象。

用法::

    python3 scripts/fetch_synthea.py                 # 下载（或降级）并写 data/MANIFEST.json
    python3 scripts/fetch_synthea.py --verify-only   # 只校验本地已有文件的 sha256
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).parent))

from synth_case_pack import collect_stats  # noqa: E402  （同目录脚本，复用统计口径）

#: 公开 release 地址（Synthea 官方 GitHub Releases）。可用环境变量 ``CF_SYNTHEA_URL`` 覆盖。
DEFAULT_URLS = (
    "https://github.com/synthetichealth/synthea/releases/download/v3.0.0/synthea.jar",
    "https://github.com/synthetichealth/synthea/releases/download/v3.0.0/synthea.zip",
)

#: 许可证口径：代码 Apache-2.0，生成的仿真患者数据 CC0。
LICENSE = "Apache-2.0（代码）/ CC0（生成的仿真患者数据）"
LICENSE_URL = "https://github.com/synthetichealth/synthea/blob/master/LICENSE"

DEFAULT_TIMEOUT = 30
CHUNK = 256 * 1024
USER_AGENT = "frontpage-fill-dataset-fetch/1.0 (+https://github.com/synthetichealth/synthea)"


def default_timeout() -> int:
    """下载超时秒数；``CF_SYNTHEA_TIMEOUT`` 可覆盖（断网演练时调小）。"""
    raw = os.environ.get("CF_SYNTHEA_TIMEOUT", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return DEFAULT_TIMEOUT


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def candidate_urls() -> list[str]:
    """候选下载地址：环境变量优先，否则用内置的公开 release 地址。"""
    raw = os.environ.get("CF_SYNTHEA_URL", "").strip()
    if raw:
        return [item.strip() for item in raw.split(",") if item.strip()]
    return list(DEFAULT_URLS)


def expected_sha256() -> str:
    """期望校验值；未设置则返回空串（走「首次信任」并显式标注）。"""
    return os.environ.get("CF_SYNTHEA_SHA256", "").strip().lower()


def download(url: str, destination: Path, timeout: int) -> str:
    """下载单个地址到 ``destination``，返回实测 sha256。

    只用标准库：取数脚本常在没装项目依赖的机器上跑，urllib 更稳。
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310（固定 https 地址）
        with destination.open("wb") as handle:
            while True:
                chunk = response.read(CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                handle.write(chunk)
    return digest.hexdigest()


def extract_jar(archive_path: Path, target_dir: Path) -> Path | None:
    """把下载件落到 ``target_dir``；release 给的是 zip 时解出里面的 jar。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    if archive_path.suffix.lower() != ".zip":
        target = target_dir / archive_path.name
        shutil.copyfile(archive_path, target)
        return target
    with zipfile.ZipFile(archive_path) as archive:
        for name in archive.namelist():
            if name.lower().endswith("synthea.jar"):
                out = target_dir / "synthea.jar"
                out.write_bytes(archive.read(name))
                return out
    return None


def fetch(timeout: int) -> dict[str, Any]:
    """尝试取到 Synthea；取不到就返回降级结论（不抛异常）。"""
    out_dir = Path("data/synthea")
    out_dir.mkdir(parents=True, exist_ok=True)
    expected = expected_sha256()
    attempts: list[str] = []

    for url in candidate_urls():
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp) / Path(url).name
            try:
                digest = download(url, tmp_path, timeout)
            except (urllib.error.URLError, urllib.error.HTTPError, OSError, TimeoutError) as exc:
                attempts.append(f"{url} → 下载失败：{exc}")
                print(f"[降级] {url} 下载失败：{exc}")
                continue

            if expected and digest != expected:
                attempts.append(f"{url} → sha256 不符（实测 {digest}，期望 {expected}）")
                print(f"[降级] {url} sha256 不符：实测 {digest}，期望 {expected}；已丢弃该下载件")
                continue

            jar_path = extract_jar(tmp_path, out_dir)
            if jar_path is None:
                attempts.append(f"{url} → 解包后未找到 synthea.jar")
                print(f"[降级] {url} 解包后未找到 synthea.jar")
                continue

            final_digest = sha256_file(jar_path)
            return {
                "downloaded": True,
                "url": url,
                "path": str(jar_path),
                "sha256": final_digest,
                "expected_sha256": expected,
                "verification": "pinned" if expected else "tofu",
                "attempts": attempts,
                "degradation_reason": "",
            }

    if attempts:
        reason = "公开数据集下载失败（网络不可达 / 地址失效 / 校验不符）：" + "；".join(attempts)
    else:
        reason = "公开数据集下载失败：无候选地址"

    return {
        "downloaded": False,
        "url": candidate_urls()[0] if candidate_urls() else "",
        "path": "",
        "sha256": "",
        "expected_sha256": expected,
        "verification": "pinned" if expected else "tofu",
        "attempts": attempts,
        "degradation_reason": reason,
    }


def verify_only(path: Path) -> int:
    """只校验本地已有文件。"""
    if not path.exists():
        print(f"[失败] 文件不存在：{path}")
        return 1
    digest = sha256_file(path)
    expected = expected_sha256()
    print(f"文件：{path}")
    print(f"实测 sha256：{digest}")
    if expected:
        if digest == expected:
            print(f"校验通过：与 CF_SYNTHEA_SHA256 一致（{expected}）")
            return 0
        print(f"校验失败：期望 {expected}")
        return 1
    print("未设置 CF_SYNTHEA_SHA256，仅记录实测值（首次信任），建议固定后再纳入版本库")
    return 0


def java_available() -> bool:
    """本机能不能真的跑起来 jar。

    macOS 上 ``/usr/bin/java`` 常常只是个占位桩，没有 JRE 时它会报错退出。
    光看 ``which java`` 会误判，所以真的执行一次 ``java -version``。
    """
    if not shutil.which("java"):
        return False
    try:
        completed = subprocess.run(
            ["java", "-version"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def build_manifest(fetch_result: dict[str, Any], corpus_dir: Path, stress_file: Path) -> dict[str, Any]:
    """组装来源清单。

    两个「来源」要分清，不能混成一个字段：

    - ``corpus_source`` —— 语料**实际**是怎么来的。本轮是本地确定性合成器。
    - ``synthea`` —— 公开数据集的**溯源记录**（地址、校验值、许可证），
      以及它为什么没被用来生成语料。

    写成一句「source=synthea」而语料其实是合成的，就是拿溯源冒充事实。
    """
    stats = collect_stats(corpus_dir, stress_file)

    reasons: list[str] = []
    if not fetch_result["downloaded"]:
        reasons.append(fetch_result["degradation_reason"] or "公开数据集下载失败")
    elif not java_available():
        reasons.append("本机没有可用的 JRE（java -version 失败），无法执行 jar 生成 Synthea CSV")
    reasons.append(
        "Synthea 的编码体系为 ICD-10-CM / SNOMED-CT，与院内 ICD 字典"
        "（ICD-10 1 字母 + 5 数字、ICD-9-CM-3 6 位数字）不同，"
        "其数据只能作规模压测与鲁棒性素材，不得直接进字典校验"
    )

    manifest: dict[str, Any] = {
        "schema": "frontpage-fill/dataset-manifest/1",
        "corpus_source": "synthetic",
        "degradation_reason": "；".join(reasons),
        "notice": "本清单记录语料的来源与校验值。合成语料与公开数据集产物只落 "
        "data/corpus/ 与 tests/stress/，均不参与通过判定；"
        "tests/gold/ 的人工标注是唯一的判定 truth。",
        "synthea": {
            "url": fetch_result["url"],
            "candidate_urls": candidate_urls(),
            "license": LICENSE,
            "license_url": LICENSE_URL,
            "downloaded": fetch_result["downloaded"],
            "path": fetch_result["path"],
            "sha256": fetch_result["sha256"],
            "expected_sha256": fetch_result["expected_sha256"],
            "verification": fetch_result["verification"],
            "attempts": fetch_result["attempts"],
            "java_available": java_available(),
            "usable_for_corpus": False,
            "note": "Synthea 生成的是 ICD-10-CM / SNOMED-CT 编码，与院内 ICD 字典"
            "（ICD-10 1 字母 + 5 数字、ICD-9-CM-3 6 位数字）不是同一编码体系，"
            "只作规模压测与鲁棒性素材，不得直接进字典校验。",
        },
        "corpus": {
            "case_pack_count": stats["case_pack_count"],
            "field_sample_count": stats["field_sample_count"],
            "encodings": stats["encodings"],
            "corpus_dir": str(corpus_dir),
            "stress_file": str(stress_file),
            "participates_in_verdict": False,
        },
    }
    return manifest


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载公开数据集（Synthea）并校验 sha256")
    parser.add_argument("--manifest", default="data/MANIFEST.json", help="来源清单输出路径")
    parser.add_argument("--corpus-dir", default="data/corpus", help="语料目录（用于统计）")
    parser.add_argument("--stress-file", default="tests/stress/stress_samples.jsonl", help="压力集样本路径")
    parser.add_argument("--timeout", type=int, default=default_timeout(), help="单次下载超时秒数")
    parser.add_argument("--verify-only", metavar="PATH", help="只校验本地文件的 sha256，不下载")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.verify_only:
        return verify_only(Path(args.verify_only))

    result = fetch(args.timeout)

    manifest = build_manifest(result, Path(args.corpus_dir), Path(args.stress_file))
    manifest_path = Path(args.manifest)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if result["downloaded"]:
        print(f"[公开数据集] Synthea 已下载：{result['path']}")
        print(f"  来源：{result['url']}")
        print(f"  sha256：{result['sha256']}（校验方式：{result['verification']}）")
        if result["verification"] == "tofu":
            print("  提示：未设置 CF_SYNTHEA_SHA256，本次为首次信任；建议把上面的 sha256 固定后再纳入版本库")
        print(f"  许可证：{LICENSE}")
    else:
        print("[降级] 公开数据集不可得，已回退到本地确定性合成器")
        print(f"  原因：{result['degradation_reason']}")
    print(f"来源清单已写入：{manifest_path}")
    # 降级不是失败：语料照跑，只是来源标成 synthetic。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
