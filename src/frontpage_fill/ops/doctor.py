"""环境与连通性自检（doctor 子命令的底座）。

自检要解决的是现场最常见的那类问题：**「跑不起来」到底卡在哪** —— 是环境变量
没配、还是端点连不上、还是本机台账目录没权限。

一条纪律贯穿本模块：**只报「有没有配」，不报「配的是什么」**。凭据位
（API key / 令牌 / 口令 / 应用标识）的明文一律不进输出 —— 自检日志经常被
贴进工单、贴进微信群，贴出去的就是泄露。因此：

- 凭据位：只显示「已配置 / 未配置」；
- 端点：只显示 **主机:端口**（不含路径、账号、查询串）与可达性；
- 本机目录：显示展开后的路径与可写性。

端点可达性用**一次 TCP 连接**判定（不开 HTTP 请求）：自检不该在院内网里
替业务系统发请求，只确认「这台机器上那个端口有没有人接」。
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

#: 变量种类：
#: - ``endpoint`` —— 端点地址（显示主机:端口 + 可达性，不显示路径与凭据）
#: - ``secret``   —— 凭据位（只显示有没有配）
#: - ``path``     —— 本机路径（显示展开后的路径与可写性）
#: - ``table``    —— 院内可换的外置表文件（显示路径 + 读得动读不动）
KIND_ENDPOINT = "endpoint"
KIND_SECRET = "secret"
KIND_PATH = "path"
KIND_TABLE = "table"


@dataclass(frozen=True)
class EnvVarSpec:
    """一个配置位的自检口径。"""

    name: str
    kind: str = KIND_SECRET
    required: bool = False
    note: str = ""


#: 配置组（组名 → 组内变量）。必填口径与各模块的 ``REQUIRED_ENV_VARS`` 一致。
CONFIG_GROUPS: tuple[tuple[str, tuple[EnvVarSpec, ...]], ...] = (
    (
        "模型网关（统一对话补全协议）",
        (
            EnvVarSpec("CF_MODEL_BASE_URL", KIND_ENDPOINT, required=True),
            EnvVarSpec("CF_MODEL_API_KEY", KIND_SECRET, required=True),
            EnvVarSpec("CF_MODEL_NAME", KIND_SECRET, required=True),
        ),
    ),
    (
        "出站 · 病案平台首页提交",
        (
            EnvVarSpec("CF_MPI_BASE_URL", KIND_ENDPOINT, required=True),
            EnvVarSpec("CF_MPI_TOKEN", KIND_SECRET, required=True),
            EnvVarSpec("CF_MPI_APP_KEY", KIND_SECRET, required=True),
        ),
    ),
    (
        "入站 · HIS 只读视图",
        (
            EnvVarSpec("CF_HIS_DSN", KIND_ENDPOINT),
            EnvVarSpec("CF_HIS_USER", KIND_SECRET),
            EnvVarSpec("CF_HIS_PASSWORD", KIND_SECRET),
        ),
    ),
    (
        "入站 · LIS / PACS 报告接口",
        (
            EnvVarSpec("CF_REPORT_BASE_URL", KIND_ENDPOINT),
            EnvVarSpec("CF_REPORT_TOKEN", KIND_SECRET),
        ),
    ),
    (
        "本机作业台账",
        (
            EnvVarSpec("CF_HOME", KIND_PATH),
        ),
    ),
    (
        "院内可换的外置表（不设则用随包默认表）",
        (
            EnvVarSpec(
                "CF_ICD_DICTIONARY",
                KIND_TABLE,
                note="本院 ICD 字典表；不设则只覆盖样例的 3 个编码",
            ),
            EnvVarSpec(
                "CF_ICD_BUSINESS_RULES",
                KIND_TABLE,
                note="编码业务校验规则表（守门第三层）",
            ),
            EnvVarSpec(
                "CF_FRONTPAGE_TEMPLATE",
                KIND_TABLE,
                note="院内首页模板表（必填栏集合的唯一真源）",
            ),
            EnvVarSpec(
                "CF_OTHER_DIAGNOSIS_TIERS",
                KIND_TABLE,
                note="其他诊断归类对照表（并发症 / 合并症）",
            ),
            EnvVarSpec(
                "CF_ADAPTER_FIELD_MAP",
                KIND_TABLE,
                note="字段名映射表（换院区改表不改代码）",
            ),
        ),
    ),
)


@dataclass
class DoctorReport:
    """自检结论。"""

    groups: list[dict[str, Any]] = field(default_factory=list)
    missing_required: list[str] = field(default_factory=list)
    required_total: int = 0
    configured_required: int = 0

    @property
    def ok(self) -> bool:
        """必填项齐备即通过（连通性探测结果另见输出，不决定退出码）。"""
        return not self.missing_required

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "required_total": self.required_total,
            "configured_required": self.configured_required,
            "missing_required": list(self.missing_required),
            "groups": [dict(group) for group in self.groups],
        }

    def render(self) -> str:
        """人可读的自检报告（**不含任何凭据明文**）。"""
        lines = ["环境与连通性自检（凭据位只报「有没有配」，不报明文）"]
        for group in self.groups:
            lines.append(f"—— {group['group']} ——")
            for item in group["items"]:
                mark = "已配置" if item["configured"] else "未配置"
                if item["required"] and not item["configured"]:
                    mark = "未配置（必填）"
                detail = ""
                if item["kind"] == KIND_ENDPOINT:
                    if item["configured"]:
                        detail = f"端点 {item['endpoint']}　{item['reachability']}"
                    else:
                        detail = "未配置，端点不可达"
                elif item["kind"] == KIND_PATH:
                    detail = (
                        f"目录 {item['path']}　{item['writability']}"
                        if item["configured"]
                        else "未配置，将落到用户家目录下的默认位置"
                    )
                elif item["kind"] == KIND_TABLE:
                    detail = (
                        f"表 {item['path']}　{item['readability']}"
                        if item["configured"]
                        else "未配置，将用随包默认表"
                    )
                else:
                    detail = "凭据位（不显示）" if item["kind"] == KIND_SECRET else "（不显示）"
                note = f"　{item['note']}" if item.get("note") else ""
                lines.append(f"  [{mark}] {item['name']:<22}{detail}{note}")
        lines.append(
            f"小结：必填项 {self.required_total} 项，已配置 {self.configured_required} 项，"
            f"缺失 {len(self.missing_required)} 项"
        )
        if self.missing_required:
            lines.append("缺失项：" + "、".join(self.missing_required))
        return "\n".join(lines)


def _host_port(raw: str) -> tuple[str, Optional[int]]:
    """从端点串里取主机与端口（取不到就交白卷，不猜）。"""
    text = str(raw or "").strip()
    if not text:
        return "", None
    candidate = text if "//" in text else "//" + text
    try:
        split = urlsplit(candidate)
        host = split.hostname or ""
        port = split.port
    except ValueError:
        return "", None
    if not host:
        head = text.split("/", 1)[0]
        if ":" in head:
            name, _, port_text = head.partition(":")
            host = name
            try:
                port = int(port_text)
            except ValueError:
                port = None
        else:
            host = head
    if port is None:
        port = {"http": 80, "https": 443}.get(split.scheme.lower())
    return host, port


def probe_endpoint(raw: str, *, timeout: float = 1.5) -> tuple[str, str]:
    """端点可达性（一次 TCP 连接，不发业务请求）。

    返回 ``(显示串, 状态)``：显示串只有 ``主机:端口``；状态取值
    「可达 / 不可达（原因）/ 未指定端口，跳过探测」。
    """
    host, port = _host_port(raw)
    if not host:
        return "", "未配置"
    display = f"{host}:{port}" if port else host
    if port is None:
        return display, "未指定端口，跳过探测"
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return display, "可达"
    except OSError as err:
        return display, f"不可达（{type(err).__name__}）"


def _home_path() -> Path:
    raw = os.environ.get("CF_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".frontpage_fill"


def check_env(
    env: Optional[Mapping[str, str]] = None,
    *,
    timeout: float = 1.5,
) -> DoctorReport:
    """跑一遍环境与连通性自检。"""
    source: Mapping[str, str] = os.environ if env is None else env
    report = DoctorReport()

    for group_name, specs in CONFIG_GROUPS:
        items: list[dict[str, Any]] = []
        for spec in specs:
            raw = str(source.get(spec.name, "") or "").strip()
            configured = bool(raw)
            item: dict[str, Any] = {
                "name": spec.name,
                "kind": spec.kind,
                "required": bool(spec.required),
                "configured": configured,
                "note": spec.note,
            }
            if spec.required:
                report.required_total += 1
                if configured:
                    report.configured_required += 1
                else:
                    report.missing_required.append(spec.name)
            if spec.kind == KIND_ENDPOINT:
                display, reachability = probe_endpoint(raw, timeout=timeout) if configured else ("", "未配置")
                item["endpoint"] = display
                item["reachability"] = reachability
            elif spec.kind == KIND_PATH:
                path = _home_path() if configured else Path.home() / ".frontpage_fill"
                item["path"] = str(path)
                item["writability"] = _writability(path)
            elif spec.kind == KIND_TABLE:
                path = Path(raw).expanduser() if configured else Path()
                item["path"] = str(path) if configured else ""
                item["readability"] = _readability(path) if configured else "未配置"
            items.append(item)
        report.groups.append({"group": group_name, "items": items})

    return report


def _writability(path: Path) -> str:
    """目录可写性（目录不存在时看它的父目录能不能建）。"""
    target = path
    while not target.exists() and target != target.parent:
        target = target.parent
    if not target.exists():
        return "目录不可用"
    if not target.is_dir():
        return "不是目录"
    return "可写" if os.access(target, os.W_OK) else "不可写"


def _readability(path: Path) -> str:
    """外置表文件读得动读不动。

    自检只到「读得动」这一层：**读得动不等于内容对**。内容对不对由各自的
    加载器负责（读不动报 E2101 / E1109 / E2401 / E2501，表结构不对另有
    错误码），自检不重复实现那些判断，只回答「这个路径能打开吗」——
    表读不动却没人在自检里看出来，是最难查的一类现场故障。
    """
    if not path.exists():
        return "文件不存在"
    if not path.is_file():
        return "不是文件"
    try:
        with path.open("rb") as handle:
            handle.read(1)
    except OSError as err:
        return f"读不动（{type(err).__name__}）"
    return "可读"


__all__ = [
    "CONFIG_GROUPS",
    "KIND_ENDPOINT",
    "KIND_PATH",
    "KIND_SECRET",
    "KIND_TABLE",
    "DoctorReport",
    "EnvVarSpec",
    "check_env",
    "probe_endpoint",
]
