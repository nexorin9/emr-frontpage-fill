"""取数适配层①：EMR 病历包文件投递。

病案室收到的电子病历包 = 结构化 xlsx/csv + 文书 txt/docx。院内真实形态逐类落成可测行为：
多表头、合并单元格、GB18030 生僻字、脏行、缺列、超长字段、空诊断栏。

统一契约见 ``adapters/base.py``，本模块的落点：

1. **同一产出**：``fetch()`` → ``CasePackage``，与 HIS 只读视图 / 报告接口逐字段可比。
2. **缺列 → 整源 failed**：带缺失列名，**不从残缺文件推断任何值**。
3. **编码读不动 → 该文件来源 failed**（E1002），其余文件继续取材：
   一份出不了院记录不能把整包拖死，但也不能当成「来源中确无」——那是两回事。
4. **空栏 ≠ 空值**：列存在但整列为空 → 记 ``empty_columns``，取值侧落 absent（来源中确无）。
5. **脏行跳过并计数**、**超长字段截断并留痕**（原文长度 + 截断后长度都记）。

表头认法：多表头靠「已知字段名命中数最多的那一行」定位；表头单元格里带分组前缀
（如「出院诊断·诊断名称」）会归一到规范列名，别名记在表备注里，便于回查原始导出。

来源分两类，必备列各按各的来（口径与取材工具 ``tools/structured_source.py`` 一致，
由 ``tests/test_adapter_file_drop.py`` 的对齐用例守住）：

- **专属表**（住院登记 / 出院诊断 / 手术操作 / 医嘱执行）：缺该来源的必备列 → 整源 failed。
  病案室常把四类来源拆成四个文件投递，各按各的必备列判，不能拿「首页导出表」的
  必备列去卡一张只有住院登记三列的表。
- **共享表 / 未识别表**（住院病案首页导出表等）：按主表必备列判 —— 缺任一列即整源 failed。
"""

from __future__ import annotations

import codecs
import csv
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence
from xml.etree import ElementTree

from ..doc_types import DOC_TYPE_KEYWORDS as _DOC_TYPE_KEYWORDS
from ..doc_types import doc_type_for as _doc_type_for
from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Document, StructuredTable, cell_text
from .base import (
    BaseAdapter,
    failure_result,
    filled_result,
    missing_columns,
    missing_columns_result,
)
from .field_map import FieldMap, field_map_from_env

# —— 表头列名 ——

#: 规范列名（已知字段名）。表头命中数最多的那一行即表头行。
KNOWN_COLUMNS = frozenset(
    {
        "住院号",
        "病案号",
        "姓名",
        "性别",
        "年龄",
        "出生日期",
        "民族",
        "职业",
        "血型",
        "科室",
        "科别",
        "病区",
        "入院时间",
        "出院时间",
        "实际住院天数",
        "入院方式",
        "诊断类型",
        "诊断名称",
        "诊断代码",
        "入院病情",
        "手术名称",
        "手术代码",
        "手术日期",
        "主要标识",
        "麻醉方式",
        "离院方式",
        "拟接收机构名称",
        "拟接收机构代码",
        "医嘱内容",
        "医嘱类别",
        "执行时间",
        "执行状态",
        "备注",
    }
)

#: 分组前缀。表头写成「出院诊断·诊断名称」时，剥掉前缀归一到规范列名。
GROUP_WORDS = (
    "住院登记",
    "出院诊断",
    "手术操作",
    "手术及操作",
    "医嘱执行",
    "基本信息",
    "患者信息",
    "住院诊疗信息",
    "诊疗信息",
    "离院信息",
)

#: 表头归一时剥离的装饰符（分隔符与包裹符号）。
_HEADER_STRIP_CHARS = " \t\r\n　·•-_/\\|:：()（）【】[]"

#: 尾部括注（如「诊断名称（必填）」）在归一前先剥掉。
_TRAILING_NOTE_RE = re.compile(r"[（(][^）)]*[）)]\s*$")


@dataclass(frozen=True)
class SourceKind:
    """一类结构化来源的识别口径与必备列。

    ``preferred_names`` 是**专属表**的表名特征；``required_columns`` 缺任一列 →
    该来源整源 failed（字段改名），不从残缺文件推断任何值。
    """

    kind: str
    title: str
    preferred_names: tuple[str, ...]
    required_columns: tuple[str, ...]
    optional_columns: tuple[str, ...]


SOURCE_KINDS: tuple[SourceKind, ...] = (
    SourceKind(
        kind="registration",
        title="住院登记",
        preferred_names=("住院登记", "入院登记", "住院登记信息"),
        required_columns=("住院号", "入院时间", "出院时间"),
        optional_columns=("病案号", "性别", "年龄", "科室"),
    ),
    SourceKind(
        kind="diagnosis",
        title="出院诊断",
        preferred_names=("出院诊断", "入院诊断", "诊断明细"),
        required_columns=("诊断类型", "诊断名称"),
        optional_columns=("诊断代码", "入院病情"),
    ),
    SourceKind(
        kind="operation",
        title="手术操作",
        preferred_names=("手术操作", "手术明细", "手术记录"),
        required_columns=("手术名称",),
        optional_columns=("手术代码", "手术日期", "主要标识", "麻醉方式"),
    ),
    SourceKind(
        kind="order_execution",
        title="医嘱执行",
        preferred_names=("医嘱执行", "医嘱明细", "医嘱记录"),
        required_columns=("医嘱内容",),
        optional_columns=(
            "医嘱类别",
            "执行时间",
            "执行状态",
            "主要标识",
            "麻醉方式",
            "手术名称",
            "手术代码",
            "手术日期",
        ),
    ),
)

#: 共享表（住院病案首页导出表）与未识别表的主表必备列。
SHARED_REQUIRED_COLUMNS = ("住院号", "诊断类型", "诊断名称")

#: 共享表的表名特征（首页导出表本身分栏承载住院登记 / 出院诊断 / 手术操作三块）。
SHARED_TABLE_NAMES = ("住院病案首页", "病案首页", "首页导出", "结构化导出")

# —— 解析参数 ——

#: 字段最大长度，超出截断并留痕（原文长度与截断后长度都记）。
MAX_FIELD_LEN = 2000

#: 表头扫描范围：多表头往往在文件头几行内。
HEADER_SCAN_ROWS = 20

#: 脏行里的占位垃圾值。
GARBAGE_VALUES = {"", "NULL", "null", "None", "NONE", "-", "—", "N/A", "NA", "#N/A", "#REF!"}

#: CSV 分隔符候选（院内导出常见：逗号 / 制表符 / 分号 / 竖线）。
CSV_DELIMITERS = (",", "\t", ";", "|")

DOC_TYPE_KEYWORDS = _DOC_TYPE_KEYWORDS

TEXT_SUFFIXES = {".txt", ".md", ".text"}
DOCX_SUFFIXES = {".docx"}
LEGACY_DOC_SUFFIXES = {".doc"}
TABLE_SUFFIXES = {".xlsx", ".csv", ".tsv"}

#: docx 主体所在的 OOXML 部件与命名空间。
DOCX_PART = "word/document.xml"
DOCX_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


# —— 表名 → 来源与必备列 ——


def source_kind_of(table_name: str) -> Optional[SourceKind]:
    """按表名认专属来源；认不出返回 ``None``（共享表 / 未识别表）。"""
    for kind in SOURCE_KINDS:
        if any(name in table_name for name in kind.preferred_names):
            return kind
    return None


def required_columns_for(table_name: str) -> tuple[str, ...]:
    """这张表按哪套必备列判。

    专属表按该来源的必备列；共享表与未识别表按主表必备列。

    **医保结算清单不按首页导出表判**：清单是 190 多项的独立表单，字段名与
    首页导出表完全不同（``疾病名称_主要诊断`` 之类），拿首页必备列去卡它，
    只会得到一句「缺列」的假失败。清单自身的口径由口径护栏
    （``tools/guardrail.py``）负责核对，这里不替它定必备列。
    """
    kind = source_kind_of(table_name)
    if kind is not None:
        return kind.required_columns
    if is_settlement_list_table(table_name):
        return ()
    return SHARED_REQUIRED_COLUMNS


def is_settlement_list_table(table_name: str) -> bool:
    """这张表是不是医保结算清单导出（口径护栏的来源识别口径）。"""
    from ..tools.guardrail import is_settlement_list_source

    return is_settlement_list_source(table_name)


def is_shared_table(table_name: str) -> bool:
    """是否首页导出表（分栏承载多类来源）。"""
    return any(marker in table_name for marker in SHARED_TABLE_NAMES)


# —— 表头归一 ——


def canonical_column(raw: Any, aliases: Optional[Mapping[str, Sequence[str]]] = None) -> str:
    """表头单元格 → 规范列名。

    归四件事：去空白与包裹符号、剥掉尾部括注（「（必填）」）、剥掉分组前缀
    （「出院诊断·诊断名称」→ ``诊断名称``）、查院区别名表（``DIAG_NAME`` →
    ``诊断名称``）。认不出的列名保留原样（去首尾空白），不猜、不改写 ——
    猜错一个列名，后面整源判 failed 的理由就全错了。

    ``aliases`` 是**院区映射表里声明过的别名**（规范列名 → 院内别名列表）。
    只有声明过的才认：院内改了列名却没在映射表登记，照样报缺列（字段改名），
    静默接受一个没登记的名字等于把一次可见的格式变更伪装成「一切正常」。
    """
    text = "" if raw is None else str(raw).strip().lstrip("﻿")
    if not text:
        return ""
    compact = re.sub(r"[\s　]+", "", text)
    compact = _TRAILING_NOTE_RE.sub("", compact)
    if compact in KNOWN_COLUMNS:
        return compact
    for group in GROUP_WORDS:
        if compact.startswith(group):
            rest = compact[len(group) :].lstrip("".join(_HEADER_STRIP_CHARS))
            if rest in KNOWN_COLUMNS:
                return rest
            alias = _alias_of(rest, aliases)
            if alias:
                return alias
    alias = _alias_of(compact, aliases)
    if alias:
        return alias
    return text


def _alias_of(text: str, aliases: Optional[Mapping[str, Sequence[str]]]) -> str:
    """查院区别名表：命中返回规范列名，未命中返回空串。"""
    if not aliases or not text:
        return ""
    for canonical, names in aliases.items():
        if text in names:
            return canonical
    return ""


# —— 编码 ——


def detect_encoding(raw: bytes) -> tuple[str, str]:
    """编码自动探测：utf-8 → gbk → gb18030；探测失败抛 E1002。

    顺序有讲究：**先 gbk 后 gb18030**。GB18030 是 GBK 的超集，两者对 GBK 内容的
    解码结果完全一致，但标签不同；先试 gbk 能把「这就是 GBK」和「这必须靠
    GB18030 才解得开」区分开（GBK 装不下的生僻字，如 U+2A6A5，gbk 解码会直接报错）。

    **BOM 单独处理**：院内 Excel 导出的 CSV 常带 UTF-8 BOM，按纯 utf-8 解码首列表头
    会变成「\\ufeff住院号」，列名对不上就会被误判成缺列 —— 「文件里有 BOM」不等于
    「这一列没取到」。
    """
    if b"\x00" in raw:
        raise ExtractionError(ErrorCode.ENCODING_UNSUPPORTED, "文件含空字节，疑似二进制内容")
    if raw.startswith(codecs.BOM_UTF8):
        return "utf-8-sig", raw.decode("utf-8-sig")
    for encoding in ("utf-8", "gbk", "gb18030"):
        try:
            return encoding, raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ExtractionError(
        ErrorCode.ENCODING_UNSUPPORTED,
        "无法识别文件编码（utf-8 / gbk / gb18030 均失败）",
    )


# —— 文书类型 ——

#: 文书类型识别口径放在 ``frontpage_fill.doc_types``：取数适配层用它认文件，
#: 取材工具（``tools/doc_extract.py``）用同一套口径把「读不动的来源」反查回
#: 「这一类文书」，把来源失败透传成字段级 failed。两处口径必须一致。
doc_type_for = _doc_type_for


# —— 适配器 ——


class FileDropAdapter(BaseAdapter):
    """EMR 病历包文件投递取数适配器。

    产出与 HIS 只读视图路径同一个 ``CasePackage``（见 ``adapters/base.py`` 的统一契约），
    三种取数形态的产出可在 conformance 测试里逐字段比对。
    """

    name = "file_drop"
    source_kind = "file_drop"

    def __init__(
        self,
        *,
        field_map: Optional[FieldMap] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        #: 院区别名表（规范列名 → 院内别名）。换院区改映射表，不改本模块代码。
        #: 没显式给表时按环境变量 ``CF_ADAPTER_FIELD_MAP`` 取，再取不到用随包默认表。
        self._field_map = field_map or field_map_from_env(env)
        self._aliases: dict[str, tuple[str, ...]] = self._field_map.alias_map()
        if self._aliases:
            unknown = [
                canonical
                for canonical in self._aliases
                if canonical not in KNOWN_COLUMNS
            ]
            if unknown:
                raise ExtractionError(
                    ErrorCode.FIELD_MAP_INVALID,
                    "字段名映射表里的别名指向未知规范列名",
                    unknown=unknown,
                    campus=self._field_map.campus,
                )

    def fetch(self, **params: Any) -> CasePackage:
        """读一份住院病历包目录（或单个文件），产出统一内部结构。"""
        case_path = params.get("case_path") or params.get("path")
        if not case_path:
            raise ExtractionError(
                ErrorCode.FILE_NOT_FOUND,
                "文件投递取数缺少病历包路径（case_path）",
            )
        root = Path(case_path)
        if not root.exists():
            raise ExtractionError(ErrorCode.FILE_NOT_FOUND, "病历包路径不存在", path=str(root))
        if root.is_file():
            files = [root]
        else:
            files = sorted(p for p in root.iterdir() if p.is_file())

        package = CasePackage(source_kind=self.source_kind)
        for path in files:
            self._load_file(package, path)

        if not package.documents and not package.tables:
            self._raise_empty(package, root)
        _fill_registration(package)
        return package

    # —— 单文件分发 ——

    def _load_file(self, package: CasePackage, path: Path) -> None:
        """按扩展名分发到文书 / 结构化表；读不动的来源落 failed，不拖垮整包。"""
        suffix = path.suffix.lower()
        if suffix in TEXT_SUFFIXES:
            self._load_text(package, path)
        elif suffix in DOCX_SUFFIXES:
            self._load_docx(package, path)
        elif suffix in LEGACY_DOC_SUFFIXES:
            self._fail(
                package,
                path.name,
                ErrorCode.ENCODING_UNSUPPORTED.value,
                "旧版二进制 .doc 读不动，请让信息科另存为 .docx 后重新投递",
            )
        elif suffix in TABLE_SUFFIXES:
            self._load_table(package, path)
        else:
            package.warnings.append(f"跳过未识别的文件类型：{path.name}（不在 xlsx/csv/txt/docx 之列）")

    # —— 自由文书 ——

    def _load_text(self, package: CasePackage, path: Path) -> None:
        try:
            encoding, text = detect_encoding(path.read_bytes())
        except ExtractionError as err:
            self._fail(package, path.name, err.code.value, err.message)
            return
        package.documents.append(
            Document(
                doc_type=doc_type_for(path.name),
                doc_id=path.name,
                text=text,
                encoding=encoding,
            )
        )

    def _load_docx(self, package: CasePackage, path: Path) -> None:
        """读 docx 文书：解 zip 取 ``word/document.xml``，按段落抽文本。

        不引第三方依赖：docx 就是一个 zip + OOXML，正文文本都在 ``w:t`` 节点里。
        """
        try:
            text = read_docx_text(path)
        except ExtractionError as err:
            self._fail(package, path.name, err.code.value, err.message)
            return
        package.documents.append(
            Document(
                doc_type=doc_type_for(path.name),
                doc_id=path.name,
                text=text,
                encoding="utf-8",
            )
        )

    # —— 结构化来源 ——

    def _load_table(self, package: CasePackage, path: Path) -> None:
        if path.suffix.lower() in {".csv", ".tsv"}:
            self._load_csv(package, path)
            return
        self._load_xlsx(package, path)

    def _load_csv(self, package: CasePackage, path: Path) -> None:
        try:
            encoding, text = detect_encoding(path.read_bytes())
        except ExtractionError as err:
            self._fail(package, path.name, err.code.value, err.message)
            return
        delimiter = sniff_delimiter(text)
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        table = _build_table(path.name, path.name, rows, self._aliases)
        package.tables.append(table)
        # 用 record 而不是裸 append：失败来源必须同时留告警痕迹（统一契约见
        # adapters/base.py「失败不静默」）。裸 append 会让缺列来源只查得到
        # source_results、在 warnings 里查不到 —— 轨迹读起来像「什么都没发生」。
        self.record(package, _table_source_result(table))

    def _load_xlsx(self, package: CasePackage, path: Path) -> None:
        try:
            from openpyxl import load_workbook
        except ImportError as err:  # pragma: no cover - 依赖缺失
            raise ExtractionError(ErrorCode.FILE_NOT_FOUND, "缺少 openpyxl 依赖", path=str(path)) from err
        try:
            workbook = load_workbook(path, data_only=True, read_only=False)
        except Exception as err:
            self._fail(
                package,
                path.name,
                ErrorCode.ENCODING_UNSUPPORTED.value,
                f"xlsx 读不动（损坏 / 加密 / 格式不符）：{type(err).__name__}",
            )
            return
        try:
            for sheet in workbook.worksheets:
                grid = [list(row) for row in sheet.iter_rows(values_only=True)]
                if not _has_content(grid):
                    continue  # 空 sheet：不是来源，也不是失败
                merged = _expand_merged(sheet, grid)
                table = _build_table(sheet.title, path.name, merged, self._aliases)
                package.tables.append(table)
                self.record(package, _table_source_result(table))
        finally:
            workbook.close()

    # —— 失败登记 ——

    def _fail(self, package: CasePackage, source_name: str, code: str, message: str) -> None:
        """登记一个失败来源：整源 failed + 错误码，其余来源继续取材。"""
        self.record(package, failure_result(source_name, code, message))

    def _raise_empty(self, package: CasePackage, root: Path) -> None:
        """包里一个可读来源都没有 → 整单级失败。

        有失败来源时，把**第一个真实的失败原因**抛出去（编码读不动 / 文件损坏），
        而不是笼统报「包里没有来源」——后者会把信息科引到错的方向。
        """
        failed = package.failed_sources()
        if failed:
            first = failed[0]
            raise ExtractionError(
                ErrorCode(first.error_code or ErrorCode.EMPTY_SOURCE.value),
                f"病历包内没有可用的来源：{first.message}",
                path=str(root),
                failed_sources=[item.source_name for item in failed],
            )
        raise ExtractionError(ErrorCode.EMPTY_SOURCE, "病历包内没有可识别的来源文件", path=str(root))


def read_docx_text(path: Path) -> str:
    """读 docx 正文文本（按段落分行）。

    docx = zip + OOXML：正文段落是 ``w:p``，段落内文本在 ``w:t``。
    """
    try:
        with zipfile.ZipFile(path) as archive:
            payload = archive.read(DOCX_PART)
    except KeyError as err:
        raise ExtractionError(
            ErrorCode.ENCODING_UNSUPPORTED,
            "docx 读不动：缺少正文部件 word/document.xml（文件损坏或不是 docx）",
            path=str(path),
        ) from err
    except zipfile.BadZipFile as err:
        raise ExtractionError(
            ErrorCode.ENCODING_UNSUPPORTED,
            "docx 读不动：不是有效的 zip 包（文件损坏）",
            path=str(path),
        ) from err
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError as err:
        raise ExtractionError(
            ErrorCode.ENCODING_UNSUPPORTED,
            "docx 读不动：正文 XML 解析失败",
            path=str(path),
            detail=str(err),
        ) from err
    lines: list[str] = []
    for paragraph in root.iter(f"{DOCX_NS}p"):
        lines.append("".join(node.text or "" for node in paragraph.iter(f"{DOCX_NS}t")))
    return "\n".join(lines)


def sniff_delimiter(text: str) -> str:
    """嗅探 CSV 分隔符（逗号 / 制表符 / 分号 / 竖线）。

    院内导出的表不一定是逗号分隔：用 Excel 另存为 CSV 时选「制表符」很常见，
    按逗号去切会把整行读成一列，表头一个都认不出来。
    """
    lines = [line for line in text.splitlines() if line.strip()][:HEADER_SCAN_ROWS]
    best = ","
    best_count = 0
    for candidate in CSV_DELIMITERS:
        count = sum(line.count(candidate) for line in lines)
        if count > best_count:
            best, best_count = candidate, count
    return best


# —— 表构建 ——


def _table_source_result(table: StructuredTable) -> SourceResult:
    """把一张结构化来源表的成败折成统一的来源结果对象。

    缺列 → 整源 failed 并带缺失列名（共用适配层统一契约，见 ``adapters/base.py``）。
    """
    if table.status == "filled":
        return filled_result(table.name, row_count=len(table.rows))
    return missing_columns_result(table.name, table.missing_columns)


def _has_content(grid: list[list[Any]]) -> bool:
    """网格里有没有非空单元格。"""
    for row in grid:
        for cell in row:
            if cell is not None and str(cell).strip():
                return True
    return False


def _expand_merged(sheet: Any, grid: list[list[Any]]) -> list[list[Any]]:
    """展开合并单元格：把左上角的值回填到整个合并区。

    院内导出表的分组表头（「住院登记」横跨四列）是合并的，数据区的住院号列也常
    合并。不展开的话，合并区里除左上角外的格子全是空，取值会整片漏掉。

    **只填空格**：合并区里若已有值（纵向合并压到字段名表头时会出现），以原值为准。
    合并区是 Excel 的存储形态（只存左上角），把已有值冲掉等于用分组名改写字段名，
    后面的列名对不上会被误判成缺列。
    """
    for merged_range in sheet.merged_cells.ranges:
        min_col, min_row, max_col, max_row = merged_range.bounds
        if min_row - 1 >= len(grid):
            continue
        source = grid[min_row - 1][min_col - 1]
        for row_idx in range(min_row - 1, min_row - 1 + (max_row - min_row + 1)):
            while len(grid[row_idx]) <= min_col - 1:
                grid[row_idx].append(None)
            for col_idx in range(min_col - 1, min_col - 1 + (max_col - min_col + 1)):
                while len(grid[row_idx]) <= col_idx:
                    grid[row_idx].append(None)
                if grid[row_idx][col_idx] is None:
                    grid[row_idx][col_idx] = source
    return grid


def _build_table(
    table_name: str,
    doc_id: str,
    grid: list[list[Any]],
    aliases: Optional[Mapping[str, Sequence[str]]] = None,
) -> StructuredTable:
    """定位表头行 → 归一列名 → 取数据行（脏行跳过并计数）。"""
    required = required_columns_for(table_name)
    header_index = _find_header_row(grid, aliases)
    if header_index is None:
        table = StructuredTable(name=table_name, doc_id=doc_id, status="failed")
        table.missing_columns = list(required)
        table.notes.append(
            "未找到可识别的表头行（前 20 行里已知字段名命中数不足 2 个）"
        )
        return table

    columns, alias_notes = _resolve_columns(grid[header_index], aliases)
    missing = missing_columns(columns, required)
    table = StructuredTable(name=table_name, doc_id=doc_id, columns=columns)
    table.notes.extend(alias_notes)
    if missing:
        table.status = "failed"
        table.missing_columns = missing
        table.notes.append(f"缺列：{'、'.join(missing)}；不从残缺文件推断任何值")
        return table

    seen_values: dict[str, bool] = {column: False for column in columns}
    data_rows = 0
    for offset, raw_row in enumerate(grid[header_index + 1 :], start=header_index + 2):
        row = {columns[idx]: raw_row[idx] if idx < len(raw_row) else None for idx in range(len(columns))}
        data_rows += 1
        for column in columns:
            if not seen_values[column] and cell_text(row.get(column)):
                seen_values[column] = True
        if _is_dirty_row(row, columns):
            table.skipped_rows += 1
            continue
        truncated = _truncate_long_fields(row, table, offset)
        meta: dict[str, Any] = {"table_name": table_name, "doc_id": doc_id, "row_no": offset}
        if truncated:
            meta["truncated"] = truncated
        row["__meta__"] = meta
        table.rows.append(row)

    if data_rows:
        table.empty_columns = _empty_columns(columns, seen_values)
    return table


def _resolve_columns(
    header_row: list[Any],
    aliases: Optional[Mapping[str, Sequence[str]]] = None,
) -> tuple[list[str], list[str]]:
    """表头行 → 规范列名列表 + 归一留痕。

    空列名补位（``未命名列N``），同名列加后缀，避免后一列把前一列覆盖掉。
    """
    columns: list[str] = []
    notes: list[str] = []
    seen: dict[str, int] = {}
    for idx, cell in enumerate(header_row):
        raw = "" if cell is None else str(cell).strip()
        canonical = canonical_column(cell, aliases)
        if canonical and canonical != raw:
            notes.append(f"列名归一：{raw} → {canonical}")
        if not canonical:
            canonical = f"未命名列{idx + 1}"
        if canonical in seen:
            seen[canonical] += 1
            columns.append(f"{canonical}_{seen[canonical]}")
        else:
            seen[canonical] = 0
            columns.append(canonical)
    return columns, notes


def _find_header_row(
    grid: list[list[Any]],
    aliases: Optional[Mapping[str, Sequence[str]]] = None,
) -> Optional[int]:
    """表头行 = 已知字段名命中数最多的行。

    院内导出表前面常压着标题行与分组表头行（合并单元格），它们命中的都是
    分组词而不是字段名，命中数自然低于真正的字段名行。
    """
    best_index = None
    best_score = 0
    for idx, row in enumerate(grid[:HEADER_SCAN_ROWS]):
        score = 0
        for cell in row:
            if cell is None:
                continue
            if canonical_column(cell, aliases) in KNOWN_COLUMNS:
                score += 1
        if score > best_score:
            best_score = score
            best_index = idx
    if best_score < 2:
        return None
    return best_index


def _is_dirty_row(row: dict[str, Any], columns: list[str]) -> bool:
    """脏行判定：内容列全是占位垃圾值，或整行为空（跳过并计数）。"""
    content_columns = [c for c in ("诊断名称", "手术名称") if c in columns]
    if content_columns:
        values = [str(row.get(col) or "").strip() for col in content_columns]
        if all(value in GARBAGE_VALUES for value in values):
            return True
    key_columns = [c for c in ("住院号", "诊断名称", "手术名称", "病案号") if c in columns]
    if not key_columns:
        key_columns = columns
    return all(str(row.get(col) or "").strip() in GARBAGE_VALUES for col in key_columns)


def _truncate_long_fields(
    row: dict[str, Any],
    table: StructuredTable,
    row_no: int,
) -> dict[str, dict[str, int]]:
    """超长字段截断并留痕（原文长度与截断后长度都记）。

    返回逐字段的截断轨迹，挂到该行的 ``__meta__`` 上 —— 审计与复盘要能回答
    「这一栏被截掉多少」，光在表备注里写一句等于没留痕。
    """
    truncated: dict[str, dict[str, int]] = {}
    for key, value in list(row.items()):
        if key == "__meta__" or not isinstance(value, str):
            continue
        if len(value) > MAX_FIELD_LEN:
            truncated[key] = {"original_len": len(value), "kept_len": MAX_FIELD_LEN}
            table.notes.append(
                f"第 {row_no} 行字段「{key}」超长（原文 {len(value)} 字符）已截断至 {MAX_FIELD_LEN}"
            )
            row[key] = value[:MAX_FIELD_LEN]
    return truncated


def _empty_columns(columns: list[str], seen_values: dict[str, bool]) -> list[str]:
    """整列为空的列名（列在，但一个值都没有）。

    这是「来源中确无」与「取材失败」的分界依据：列存在且全空 = 查过了、确无；
    列都没取到（缺列）= 失败。两者混用会把一次可见的故障写成「本来就没有」。

    口径取**所有数据行**（含被当成脏行跳过的那些）：那些行里的值是空的，
    空就是空 —— 它们同样能证明这一栏整个没填。
    """
    return [
        column
        for column in columns
        if not column.startswith("未命名列") and not seen_values.get(column, False)
    ]


# —— 住院登记 ——


def _fill_registration(package: CasePackage) -> None:
    """从结构化来源取住院号 / 病案号 / 入出院时间；取不到则留空并记警告。

    住院登记专属表优先：病案室投递的包里若同时有住院登记表与首页导出表，
    住院号与入出院时间以登记表为准（它才是住院登记的权威来源）。
    """
    tables = [t for t in package.tables if t.status == "filled" and t.rows]
    dedicated = [t for t in tables if source_kind_of(t.name) is not None]
    for table in dedicated + tables:
        row = table.rows[0]
        package.inpatient_no = package.inpatient_no or str(row.get("住院号") or "").strip()
        package.case_no = package.case_no or str(row.get("病案号") or "").strip()
        package.admission_time = package.admission_time or str(row.get("入院时间") or "").strip()
        package.discharge_time = package.discharge_time or str(row.get("出院时间") or "").strip()
        if package.inpatient_no:
            return
    if not package.inpatient_no:
        package.warnings.append("结构化来源中未取到住院号，住院登记信息留空")


# —— 对外入口 ——


def load_case_pack(
    case_path: Path | str,
    *,
    field_map: Optional[FieldMap] = None,
    env: Optional[Mapping[str, str]] = None,
) -> CasePackage:
    """读一份住院病历包目录（或单个文件），产出统一内部结构。"""
    return FileDropAdapter(field_map=field_map, env=env).fetch(case_path=case_path)
