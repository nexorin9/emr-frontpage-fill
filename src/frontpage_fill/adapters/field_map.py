"""取数字段名映射表（外置可更新）。

换院区要改的是**名字**，不是逻辑：

- HIS 只读视图叫什么（``V_HIS_ADMISSION`` → ``V_ADM_2024``）；
- 导出表的列叫什么（``诊断名称`` → ``DIAG_NAME``）；
- 报告接口的字段叫什么（``exam_no`` → ``checkNo``）。

这三样都不是判断口径，只是「这份数据在本院叫什么」。写死在代码里，等于每次换院区
都要改代码、发版、重跑测试。放进一份可更新的映射表，换院区只改表。

**映射表不是通行证**：只有表里声明过的名字才认。院内改了列名却没在表里登记，
照样报 ``E1003``（字段改名）—— 静默接受一个没登记的名字，等于把一次可见的
格式变更伪装成「一切正常」，信息科再也查不出是哪一列变了。

映射表真源：``field_map.default.json``（随包发布）。院区要改写时用环境变量
``CF_ADAPTER_FIELD_MAP`` 指向自己的表；**不设该变量就用随包的默认表**。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..errors import ErrorCode, ExtractionError

#: 院区映射表的环境变量位（指向本院自己的 JSON 映射表）。
ENV_FIELD_MAP = "CF_ADAPTER_FIELD_MAP"

#: 随包发布的默认映射表（默认院区用规范列名，不声明别名）。
DEFAULT_FIELD_MAP_PATH = Path(__file__).with_name("field_map.default.json")


@dataclass(frozen=True)
class ViewSpec:
    """一个 HIS 只读视图的取数契约。

    ``columns`` 是（内部列名, 库内列名）对照：内部列名沿用全产品统一的中文列名，
    库内列名由映射表决定 —— 换院区改映射表，不改代码。

    ``required`` / ``optional`` 与取材工具 ``tools/structured_source.py`` 的
    ``SOURCE_SPECS`` **逐项一致**：必备列缺任一 → 该来源整源 failed；
    可选列缺 → 对应首页字段不产出，不算整源失败。

    过滤列（``key_column``，默认住院号）是按住院号取数的必要条件，独立于
    取材工具的必备列：工具认的是「这一类来源要哪些字段」，视图认的是
    「这一行是谁的」，两件事分开写，缺哪一类就报哪一类。
    """

    name: str
    view: str
    required: tuple[str, ...]
    optional: tuple[str, ...]
    columns: tuple[tuple[str, str], ...]
    key_column: str = "住院号"

    @property
    def required_all(self) -> tuple[str, ...]:
        """视图必备列 = 工具必备列 + 过滤列（去重保序）。"""
        merged: list[str] = []
        for name in (*self.required, self.key_column):
            if name not in merged:
                merged.append(name)
        return tuple(merged)

    def db_column(self, internal: str) -> str:
        for internal_name, db_name in self.columns:
            if internal_name == internal:
                return db_name
        return internal

    def internal_of(self, db_name: str) -> Optional[str]:
        for internal_name, mapped in self.columns:
            if mapped == db_name:
                return internal_name
        return None


@dataclass(frozen=True)
class FieldMap:
    """一份院区映射表。

    - ``views``：HIS 只读视图契约（视图名 + 列名对照 + 必备/可选列）；
    - ``aliases``：规范列名 → 院内别名（文件投递的导出表头认这些别名）；
    - ``report_fields``：规范字段名 → 对端字段名候选（报告接口回包认这些名字）。
    """

    version: str = ""
    campus: str = ""
    views: tuple[ViewSpec, ...] = ()
    aliases: tuple[tuple[str, tuple[str, ...]], ...] = ()
    report_fields: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def view_specs(self) -> tuple[ViewSpec, ...]:
        return self.views

    def view_by_name(self, name: str) -> Optional[ViewSpec]:
        for spec in self.views:
            if spec.name == name:
                return spec
        return None

    def alias_map(self) -> dict[str, tuple[str, ...]]:
        """规范列名 → 院内别名。"""
        return dict(self.aliases)

    def report_field_map(self) -> dict[str, tuple[str, ...]]:
        """规范字段名 → 对端字段名候选。"""
        return dict(self.report_fields)

    def describe(self) -> str:
        return f"{self.campus or '未命名院区'}（映射表版本 {self.version or '未标'}）"


# —— 解析 ——


def _invalid(message: str, **context: Any) -> ExtractionError:
    return ExtractionError(ErrorCode.FIELD_MAP_INVALID, message, **context)


def _string_list(value: Any, *, section: str, source: str) -> tuple[str, ...]:
    """一段字符串列表（保序、去重、保非空）。"""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _invalid(
            f"映射表「{section}」必须是数组",
            path=source,
            section=section,
            got=type(value).__name__,
        )
    names: list[str] = []
    for item in value:
        text = str(item).strip()
        if not text:
            raise _invalid(
                f"映射表「{section}」含空名字",
                path=source,
                section=section,
            )
        if text not in names:
            names.append(text)
    return tuple(names)


def _parse_view(item: Any, index: int, source: str) -> ViewSpec:
    """一段视图契约。字段缺失或自相矛盾一律显式报错，不静默套默认值。"""
    where = f"views[{index}]"
    if not isinstance(item, dict):
        raise _invalid(
            f"映射表「{where}」必须是对象",
            path=source,
            section=where,
            got=type(item).__name__,
        )
    name = str(item.get("name", "")).strip()
    view = str(item.get("view", "")).strip()
    if not name:
        raise _invalid(f"映射表「{where}」缺 name（来源名）", path=source, section=where)
    if not view:
        raise _invalid(f"映射表「{where}」缺 view（库内视图名）", path=source, section=where)

    raw_columns = item.get("columns")
    if not isinstance(raw_columns, dict) or not raw_columns:
        raise _invalid(
            f"映射表「{where}」缺 columns（内部列名 → 库内列名）",
            path=source,
            section=where,
        )
    columns: list[tuple[str, str]] = []
    seen_db: dict[str, str] = {}
    for internal, db_name in raw_columns.items():
        internal_name = str(internal).strip()
        db = str(db_name).strip()
        if not internal_name or not db:
            raise _invalid(
                f"映射表「{where}」的列名映射有空项",
                path=source,
                section=where,
            )
        if db in seen_db:
            raise _invalid(
                f"映射表「{where}」里两个内部列映射到同一个库内列「{db}」",
                path=source,
                section=where,
                column=db,
            )
        seen_db[db] = internal_name
        columns.append((internal_name, db))

    if "required" not in item or "optional" not in item:
        raise _invalid(
            f"映射表「{where}」缺 required / optional（必备列与可选列必须显式声明）",
            path=source,
            section=where,
        )
    required = _string_list(item.get("required"), section=f"{where}.required", source=source)
    optional = _string_list(item.get("optional"), section=f"{where}.optional", source=source)

    internal_names = {internal for internal, _ in columns}
    unknown = [name for name in (*required, *optional) if name not in internal_names]
    if unknown:
        raise _invalid(
            f"映射表「{where}」声明了 columns 里没有的列：{'、'.join(unknown)}",
            path=source,
            section=where,
        )
    overlap = [name for name in required if name in optional]
    if overlap:
        raise _invalid(
            f"映射表「{where}」里列既是必备又是可选：{'、'.join(overlap)}",
            path=source,
            section=where,
        )

    key_column = str(item.get("key_column", "住院号")).strip() or "住院号"
    if key_column not in internal_names:
        raise _invalid(
            f"映射表「{where}」的 key_column「{key_column}」不在 columns 里",
            path=source,
            section=where,
        )
    return ViewSpec(
        name=name,
        view=view,
        required=required,
        optional=optional,
        columns=tuple(columns),
        key_column=key_column,
    )


def _parse_aliases(value: Any, section: str, source: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """一段别名表（规范名 → 别名列表）。"""
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise _invalid(
            f"映射表「{section}」必须是对象",
            path=source,
            section=section,
            got=type(value).__name__,
        )
    result: list[tuple[str, tuple[str, ...]]] = []
    for canonical, names in value.items():
        key = str(canonical).strip()
        if not key:
            raise _invalid(f"映射表「{section}」含空的规范名", path=source, section=section)
        aliases = _string_list(names, section=f"{section}.{key}", source=source)
        if not aliases:
            raise _invalid(
                f"映射表「{section}.{key}」别名列表为空（声明了就必须有用）",
                path=source,
                section=f"{section}.{key}",
            )
        result.append((key, aliases))
    return tuple(result)


def parse_field_map(data: Any, *, source: str = "") -> FieldMap:
    """把映射表原始内容转成 ``FieldMap``；结构不对一律显式报错。"""
    if not isinstance(data, dict):
        raise _invalid(
            "映射表顶层必须是对象",
            path=source,
            got=type(data).__name__,
        )
    raw_views = data.get("views")
    if not isinstance(raw_views, list) or not raw_views:
        raise _invalid(
            "映射表缺 views（至少要有一个视图契约）",
            path=source,
        )
    views = tuple(_parse_view(item, index, source) for index, item in enumerate(raw_views))

    names = [spec.name for spec in views]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise _invalid(
            f"映射表里来源名重复：{'、'.join(duplicates)}",
            path=source,
        )

    return FieldMap(
        version=str(data.get("version", "")).strip(),
        campus=str(data.get("campus", "")).strip(),
        views=views,
        aliases=_parse_aliases(data.get("aliases"), "aliases", source),
        report_fields=_parse_aliases(data.get("report_fields"), "report_fields", source),
    )


def load_field_map(path: Path | str) -> FieldMap:
    """读一份映射表文件。读不动或结构不对都显式报错，不静默退回默认表。"""
    target = Path(path)
    if not target.exists():
        raise _invalid(
            "字段名映射表不存在",
            path=str(target),
            variable=ENV_FIELD_MAP,
        )
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as err:
        raise _invalid(
            "字段名映射表读不动",
            path=str(target),
            detail=str(err),
        ) from None
    try:
        data = json.loads(raw)
    except ValueError as err:
        raise _invalid(
            "字段名映射表不是合法 JSON",
            path=str(target),
            detail=str(err),
        ) from None
    return parse_field_map(data, source=str(target))


@lru_cache(maxsize=1)
def default_field_map() -> FieldMap:
    """随包的默认映射表（默认院区：视图名与规范列名同名，不声明别名）。"""
    return load_field_map(DEFAULT_FIELD_MAP_PATH)


def field_map_from_env(env: Optional[Mapping[str, str]] = None) -> FieldMap:
    """按环境变量取映射表：设了 ``CF_ADAPTER_FIELD_MAP`` 就读那份，否则用默认表。

    映射表坏了就报错 —— 静默退回默认表会把「本院列名不同」变成一批莫名其妙的
    字段改名，信息科拿到的是一堆 E1003，根本看不出是自己的映射表没配。
    """
    source = os.environ if env is None else env
    path = str(source.get(ENV_FIELD_MAP, "") or "").strip()
    if not path:
        return default_field_map()
    return load_field_map(path)
