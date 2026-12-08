"""主窗口：三栏版面 + 四态 + 导出 + 托盘接线。

左：病历包列表 · 中：字段表格 + 确认条 · 右：出处面板。

演进轨迹：

* 任务 3 交付**灰度骨架**；
* 任务 13 接上真实候选值与三选一确认；
* 任务 43 补上**桌面常驻形态**的第二根支柱 —— 托盘 + 后台线程池取材 +
  主屏四态（满数据 / 空 / 错 / 加载）+ 三件套导出；
* 任务 44 把四态从「写给人看的文字」升级成**能动手的组件**：
  三态各配图标库图标与可点动作（空态能真的导入、错态能真的重试 /
  切确定性方案 / 人工处理），字段表**超 200 行分页**，并补齐键盘可达性；
* 任务 47 接上**最后一米** —— 「提交首页」按钮走已有的端到端提交链路：
  逐栏确认齐备才启用，点击后走真实出站（凭据从环境变量读），
  回执三态分别落状态栏 / 错态 / 托盘待重投提醒。

**四态是这一层的主角**，因为桌面常驻意味着界面会长时间停在某一种态上：

* **空态** —— 还没导入病历包：给下一步动作（真的能点开目录选择器）；
* **加载态** —— 取材在后台线程池里跑：给阶段进度，窗口不卡、不白屏；
* **错态** —— 取材跑不动或模型不可达：给**错误码 + 恢复路径**
  （重试取材 / 切确定性方案 / 人工处理），不把整屏清空；
* **满数据** —— 候选已就绪：逐条确认。

**阶段只由后台信号推进**（``ui/worker.py``）：后台线程只发信号，主线程才改
界面。托盘与状态栏读同一份阶段（``state/order_state.STAGE_CHAIN``），
不会出现「托盘说取材中、状态栏说已就绪」这种两处口径。

版面纪律（uis/UI_BASELINE.md）：

* 一屏一个主角：同一时刻只有一个 primary 按钮 ——
  未导入病历包时是「导入病历包」，导入后转为「确认本字段」；
* 三栏用 ``QSplitter``，宽度由布局与最小宽度约束决定，不写死像素；
  1024×768 下三栏不塌、不横向溢出。
* 颜色、字号、间距一律走令牌，本文件不出现裸色值与裸字号。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional, Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QPushButton,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from ..adapters.file_drop import load_case_pack
from ..confirm import CHOICE_LABELS, ConfirmationGate
from ..errors import ErrorCode
from ..export import ExportArtifacts, export_bundle
from ..guard import GuardReport
from ..models import CasePackage, Document, FieldCandidate
from ..ops.submit_flow import (
    EXIT_GUARD_BLOCKED,
    EXIT_NOT_CONVERGED,
    EXIT_OK,
    EXIT_PENDING_ACK,
    EXIT_PENDING_FIELDS,
    EXIT_REJECTED,
    EXIT_SUBMIT_ERROR,
    SubmitFlowResult,
)
from ..state.order_state import STAGE_CHAIN
from ..tristate import format_stats
from .confirm_bar import ConfirmBar, ConfirmRequest
from .evidence_panel import EvidencePanel
from .field_table import FieldTable
from .motion import fade_in
from .pagination import Pager
from .states import EmptyBanner, ErrorBanner, LoadingBanner
from .submit_action import SubmitReadiness, assess_readiness, guard_report_for, instructions_from_gate
from .submit_worker import SubmitController, SubmitRequest
from .tray import StageTray
from .worker import ExtractionController, ExtractionOutcome

#: 整单阶段链（与 ``state/order_state.STAGE_CHAIN`` 同一份口径）。
STAGES = list(STAGE_CHAIN)

#: 主屏四态。
STATE_EMPTY = "empty"
STATE_LOADING = "loading"
STATE_ERROR = "error"
STATE_READY = "ready"

#: 错态的三条恢复路径（错态必须给出下一步动作，不能只说「失败了」）。
RECOVERY_HINTS: tuple[str, ...] = (
    "重试取材：来源读不动、编码不对或字段改名时，先修来源再重跑一遍",
    "切确定性方案：模型不可达时只取来源能确定的栏目，其余留空并说明",
    "人工处理：口径冲突或需要临床判断的栏目，交编码员逐条裁定",
)

#: 「切确定性方案」用的工具白名单：只跑不调模型的取材工具。
#: 明确写出来是为了让这一档**可验证** —— 白名单外的工具压根不会被派发，
#: 模型不可达时不会再去撞一次注定失败的调用。
DETERMINISTIC_TOOLS: tuple[str, ...] = (
    "structured_source",
    "doc_extract",
    "icd_mapping",
    "guardrail",
    "consistency",
)

#: 三件套与回执的落盘目录（``CF_OUT_DIR`` 可改；默认 ``out/``，相对当前工作目录）。
ENV_OUT_DIR = "CF_OUT_DIR"
DEFAULT_OUT_DIR = Path("out")


def out_dir() -> Path:
    """产物落盘目录。

    默认 ``out/``（相对当前工作目录）；``CF_OUT_DIR`` 可把它指到别处 ——
    编码机上的产物目录常有本机约定（共享盘、桌面目录），不必改代码。
    """
    raw = os.environ.get(ENV_OUT_DIR, "").strip()
    return Path(raw) if raw else DEFAULT_OUT_DIR


class MainWindow(QMainWindow):
    """病案首页智能填报主窗口。"""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("MainWindow")
        self.setWindowTitle("病案首页智能填报")
        self.resize(1280, 800)
        self.setMinimumSize(1024, 680)
        # 病历包可以直接从资源管理器拖进来（头部副标题就是这么写的）。
        self.setAcceptDrops(True)

        self._package: Optional[CasePackage] = None
        self._candidates: list[FieldCandidate] = []
        self._gate = ConfirmationGate()
        self._outcome: Optional[ExtractionOutcome] = None
        self._trace: dict[str, Any] = {}
        self._state = STATE_EMPTY
        self._controller = ExtractionController()
        # 提交侧状态：病历包路径（链路要按路径重取一次）、提交版本（幂等键的
        # 第二段）、后台提交控制器、最后一次提交结果。
        self._case_path: Optional[Path] = None
        self._submit_version = 1
        self._submit_controller = SubmitController()
        self._last_submit_result: Optional[SubmitFlowResult] = None

        self._build_header()
        self._build_body()
        self._build_status_bar()
        self._build_tray()
        self._build_shortcuts()

        self._controller.stage_changed.connect(self.set_stage)
        self._controller.finished_ok.connect(self._on_extraction_ok)
        self._controller.finished_err.connect(self._on_extraction_err)
        self._submit_controller.finished_ok.connect(self._on_submit_ok)
        self._submit_controller.finished_err.connect(self._on_submit_err)

        self.set_stage("received")
        self.set_body_state(STATE_EMPTY)

    # -------------------------------------------------------------- 版面
    def _build_header(self) -> None:
        """头部：标题 + 一句说明 + 操作区。每屏只留一个 primary。"""
        header = QFrame()
        header.setProperty("variant", "card")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(20, 14, 20, 14)
        layout.setSpacing(16)

        text_box = QVBoxLayout()
        text_box.setSpacing(4)
        title = QLabel("住院病案首页填报")
        title.setProperty("role", "title")
        subtitle = QLabel("把住院病历包拖进窗口，逐条核对候选值与出处，再提交到病案平台。")
        subtitle.setProperty("role", "hint")
        text_box.addWidget(title)
        text_box.addWidget(subtitle)
        layout.addLayout(text_box)
        layout.addStretch(1)

        self._import_button = QPushButton("导入病历包")
        self._import_button.setProperty("variant", "primary")
        self._import_button.setToolTip("选择一个住院病历包目录")
        layout.addWidget(self._import_button)

        self._export_button = QPushButton("导出三件套")
        self._export_button.setProperty("variant", "ghost")
        self._export_button.setEnabled(False)
        self._export_button.setToolTip(
            "导出病案首页填报表 xlsx、逐字段审计行 csv 与取材轨迹 JSON"
        )
        layout.addWidget(self._export_button)

        self._submit_button = QPushButton("提交首页")
        self._submit_button.setEnabled(False)
        self._submit_button.setToolTip("还没导入住院病历包：没有可提交的首页字段。")
        layout.addWidget(self._submit_button)

        self._export_button.clicked.connect(self.export_bundle_to_default_dir)
        self._import_button.clicked.connect(self.pick_case_pack)
        self._submit_button.clicked.connect(self.submit_frontpage)
        self._header = header

    def _build_shortcuts(self) -> None:
        """键盘可达：常用动作不必鼠标点。

        三个快捷键都对应**已经在界面上的按钮**，不新增隐藏功能：
        ``Ctrl+O`` 导入、``Ctrl+E`` 导出、``F5`` 重跑取材。
        """
        self._shortcut_import = QShortcut(QKeySequence.Open, self)
        self._shortcut_import.activated.connect(self.pick_case_pack)
        self._shortcut_export = QShortcut(QKeySequence("Ctrl+E"), self)
        self._shortcut_export.activated.connect(self.export_bundle_to_default_dir)
        self._shortcut_retry = QShortcut(QKeySequence.Refresh, self)
        self._shortcut_retry.activated.connect(self.retry_extraction)

    def _build_body(self) -> None:
        """三栏主体：病历包列表 / 字段表格 / 出处面板。"""
        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("MainSplitter")
        splitter.setChildrenCollapsible(False)

        self._case_list_panel = self._build_case_list_panel()
        self._field_table_panel = self._build_field_table_panel()
        self._evidence_panel = EvidencePanel()

        splitter.addWidget(self._case_list_panel)
        splitter.addWidget(self._field_table_panel)
        splitter.addWidget(self._evidence_panel)

        # 三栏宽度比例 1 : 3 : 2；最小宽度保证 1024 宽下不塌
        self._case_list_panel.setMinimumWidth(180)
        self._field_table_panel.setMinimumWidth(420)
        self._evidence_panel.setMinimumWidth(260)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 2)
        splitter.setSizes([240, 640, 400])

        self._splitter = splitter

        # 头部与三栏同属一个中央容器：上方标题条，下方主体
        central = QWidget()
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(16, 16, 16, 12)
        central_layout.setSpacing(12)
        central_layout.addWidget(self._header)
        central_layout.addWidget(splitter, 1)
        self.setCentralWidget(central)
        fade_in(self._evidence_panel)

    def _build_case_list_panel(self) -> QFrame:
        """左栏：待处理的住院病历包列表。"""
        panel = QFrame()
        panel.setObjectName("CaseListPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)

        title = QLabel("病历包")
        title.setProperty("role", "section")
        layout.addWidget(title)

        # 空态：给出下一步动作，不留一张空白列表
        self._case_empty_frame = QFrame()
        self._case_empty_frame.setProperty("state", "empty")
        empty_layout = QVBoxLayout(self._case_empty_frame)
        empty_layout.setContentsMargins(12, 12, 12, 12)
        empty_layout.setSpacing(6)
        empty_title = QLabel("尚未导入住院病历包")
        empty_title.setProperty("role", "section")
        empty_title.setWordWrap(True)
        empty_hint = QLabel("点「导入病历包」，或把病历包目录拖进窗口。")
        empty_hint.setProperty("role", "hint")
        empty_hint.setWordWrap(True)
        empty_layout.addWidget(empty_title)
        empty_layout.addWidget(empty_hint)
        empty_layout.addStretch(1)
        layout.addWidget(self._case_empty_frame, 1)

        self._case_list = QListWidget()
        self._case_list.setObjectName("CaseList")
        self._case_list.setToolTip("待编码的住院病历包")
        self._case_list.setVisible(False)
        layout.addWidget(self._case_list, 1)

        return panel

    def _build_field_table_panel(self) -> QFrame:
        """中栏：首页字段候选表格 + 状态横幅 + 工具条 + 分页条。"""
        panel = QFrame()
        panel.setObjectName("FieldTablePanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)

        title = QLabel("首页字段")
        title.setProperty("role", "section")
        layout.addWidget(title)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(12)
        self._pending_only = QCheckBox("只看未确认字段")
        self._pending_only.setEnabled(True)
        self._pending_only.setToolTip("只看还没确认的字段，便于逐条清空")
        toolbar.addWidget(self._pending_only)
        self._coverage_label = QLabel("覆盖字段 0 / 44")
        self._coverage_label.setProperty("role", "hint")
        toolbar.addWidget(self._coverage_label)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)

        # 四态横幅：空 / 加载 / 错 —— 同一时刻只亮一个。
        # 表格本身始终在场（它在满数据态才有内容），三态横幅只占顶部一条，
        # 这样三栏宽度不因状态切换而变（1024 宽下不会突然塌）。
        self._empty_banner = EmptyBanner()
        self._loading_banner = LoadingBanner()
        self._error_banner = ErrorBanner()
        for banner in (self._empty_banner, self._loading_banner, self._error_banner):
            layout.addWidget(banner)

        # 旧引用别名（任务 43 的三态横幅现在是 states.py 里的组件，名字保持不变）。
        self._empty_frame = self._empty_banner
        self._loading_frame = self._loading_banner
        self._error_frame = self._error_banner
        self._loading_stage_label = self._loading_banner.stage_label
        self._error_title = self._error_banner.title_label
        self._error_message = self._error_banner.detail_label

        self._field_table = FieldTable()
        layout.addWidget(self._field_table, 1)

        # 分页条：候选超过 200 行才露出来（uis/UI_BASELINE.md 的表格门槛）。
        self._pager = Pager()
        self._pager.setVisible(False)
        layout.addWidget(self._pager)

        # 三选一确认条：选中一行后在上方表格下逐条确认
        self._confirm_bar = ConfirmBar()
        layout.addWidget(self._confirm_bar)

        self._field_table.field_selected.connect(self._on_field_selected)
        self._field_table.page_changed.connect(self._on_page_changed)
        self._field_table.rows_changed.connect(self._refresh_pager)
        self._confirm_bar.submitted.connect(self._on_confirm_request)
        self._pending_only.toggled.connect(self._on_pending_only_toggled)
        self._empty_banner.import_requested.connect(self.pick_case_pack)
        self._error_banner.recovery_requested.connect(self._on_recovery_requested)
        self._pager.page_changed.connect(self._field_table.set_page)
        return panel

    def _on_page_changed(self, page_index: int) -> None:
        """翻页后同步分页条与状态栏（页码是给人看的，不能只存在模型里）。"""
        self._pager.set_state(
            page_index, self._field_table.page_count(), self._field_table.total_rows()
        )
        self._status_left.setText(
            f"第 {page_index + 1} / {self._field_table.page_count()} 页 · "
            f"共 {self._field_table.total_rows()} 条"
        )

    def _refresh_pager(self) -> None:
        """按当前行数决定分页条露不露、停在哪一页。"""
        needs = self._field_table.needs_pager()
        self._pager.set_visible_pages(needs)
        self._pager.set_state(
            self._field_table.page_index(),
            self._field_table.page_count(),
            self._field_table.total_rows(),
        )

    def _build_empty_frame(self) -> QFrame:
        """空态横幅：没导入病历包时，给下一步动作。

        任务 44 起由 ``ui/states.py`` 的 ``EmptyBanner`` 承担（带图标与可点动作），
        这里保留一层薄封装，旧的调用方（截图脚本、测试）不必改。
        """
        return self._empty_banner

    def _build_loading_frame(self) -> QFrame:
        """加载态横幅：取材在后台线程池里跑，给阶段进度。"""
        return self._loading_banner

    def _build_error_frame(self) -> QFrame:
        """错态横幅：给错误码 + 恢复路径（不只说「失败了」）。"""
        return self._error_banner

    def _build_status_bar(self) -> None:
        """底部状态栏：住院号 / 阶段进度 / 待确认计数。"""
        status = QStatusBar()
        status.setObjectName("MainStatusBar")
        self._status_left = QLabel("待导入住院病历包")
        self._stage_label = QLabel("")
        self._stage_label.setProperty("role", "hint")
        status.addWidget(self._status_left, 1)
        status.addPermanentWidget(self._stage_label)
        self.setStatusBar(status)

    def _build_tray(self) -> None:
        """托盘：阶段进度可见 + 待重投提醒（无系统托盘时只保留内部状态）。"""
        self._tray = StageTray(self)
        self._tray.open_requested.connect(self._on_tray_open_requested)
        self._tray.replay_requested.connect(self._on_tray_replay_requested)

    # -------------------------------------------------------------- 骨架接口
    def set_stage(self, stage: str, detail: str = "") -> None:
        """状态栏与托盘显示当前阶段（阶段链取值见 ``STAGES``）。"""
        index = STAGES.index(stage) if stage in STAGES else 0
        chain = " › ".join(STAGES[: index + 1])
        suffix = f" · {detail}" if detail else ""
        self._stage_label.setText(f"阶段：{chain}{suffix}")
        self._status_left.setText(detail or "待导入住院病历包")
        self._tray.set_stage(stage, detail)
        # 加载态的阶段文案跟着真实阶段走：横幅、状态栏、托盘三处同一口径。
        # 不跟的话，横幅会停在「received」而状态栏已经走到「extracting」——
        # 同一屏两处阶段说法不一致，等于没有阶段进度。
        if self._state == STATE_LOADING:
            self._loading_banner.set_stage(stage, detail)

    def set_case_count(self, count: int) -> None:
        """左栏病历包数量（骨架阶段只更新文案，不接真实列表）。"""
        self._status_left.setText(f"待编码病历包 {count} 份" if count else "待导入住院病历包")

    def set_cases(self, labels: list[str]) -> None:
        """左栏病历包列表（骨架阶段供截图与测试注入）。"""
        self._case_list.clear()
        self._case_list.addItems(labels)
        has_cases = bool(labels)
        self._case_list.setVisible(has_cases)
        self._case_empty_frame.setVisible(not has_cases)
        self._case_list_panel.setProperty("state", "ready" if has_cases else "empty")
        style = self._case_list_panel.style()
        style.unpolish(self._case_list_panel)
        style.polish(self._case_list_panel)

    def set_field_rows(self, rows: list[list[str]]) -> None:
        """中栏字段候选行（骨架阶段供截图与测试注入）。"""
        self._field_table.set_rows(rows)
        self._refresh_pager()
        self.set_body_state(STATE_READY if rows else STATE_EMPTY)

    def set_coverage(self, filled: int, total: int) -> None:
        """覆盖率文案（接线候选值后由任务 13 真实统计）。"""
        self._coverage_label.setText(f"覆盖字段 {filled} / {total}")

    # -------------------------------------------------------------- 四态
    def set_body_state(self, state: str) -> None:
        """切主屏形态（空 / 加载 / 错 / 满数据）。

        三条纪律：

        1. 同一时刻只有一个横幅可见 —— 两个横幅同时亮等于没告诉人发生什么；
        2. 字段表格**始终在场**（它在满数据态才有内容），切态不改变三栏宽度；
        3. 切到满数据态才启用「导出三件套」：没有候选时导出只会产出一堆空行。
        """
        self._state = state
        self._empty_banner.setVisible(state == STATE_EMPTY)
        self._loading_banner.setVisible(state == STATE_LOADING)
        self._error_banner.setVisible(state == STATE_ERROR)
        self._field_table_panel.setProperty("state", state)
        style = self._field_table_panel.style()
        style.unpolish(self._field_table_panel)
        style.polish(self._field_table_panel)
        self._export_button.setEnabled(state == STATE_READY)

    @property
    def body_state(self) -> str:
        """当前主屏形态（``empty`` / ``loading`` / ``error`` / ``ready``）。"""
        return self._state

    def set_loading(self, stage: str = "extracting", detail: str = "") -> None:
        """切加载态：给阶段进度（阶段与托盘同源）。"""
        self._loading_banner.set_stage(stage, detail)
        self.set_body_state(STATE_LOADING)
        self.set_stage(stage, detail)

    def set_error(self, error_code: str, message: str, detail: str = "", title: str = "") -> None:
        """切错态：给错误码 + 原因 + 三条恢复路径。

        ``title`` 可覆盖默认标题 —— 默认标题写的是「取材未完成」，
        而提交被平台拒收时该说的是「平台拒收」，两件事不能共用一句话。
        """
        self._error_banner.set_error(error_code, message, title=title)
        self.set_body_state(STATE_ERROR)
        if detail:
            self._status_left.setText(detail)
        elif error_code:
            self._status_left.setText(f"取材未完成（错误码 {error_code}）")
        else:
            self._status_left.setText("取材未完成")

    # -------------------------------------------------------------- 真实候选接线
    def load_candidates(
        self,
        candidates: Sequence[FieldCandidate],
        *,
        package: Optional[CasePackage] = None,
        gate: Optional[ConfirmationGate] = None,
        trace: Optional[dict[str, Any]] = None,
    ) -> None:
        """把取材产出的候选值接进主屏。

        三件事同时发生：表格换成真实候选、确认闸门接管候选、主按钮让位给
        「确认本字段」（一屏一个主角：同一时刻只有一个 primary 按钮可用）。
        """
        self._candidates = list(candidates)
        self._package = package
        if trace is not None:
            self._trace = dict(trace)
        document_ids = {doc.doc_id for doc in package.documents} if package else set()
        if gate is not None:
            self._gate = gate
        else:
            self._gate = ConfirmationGate(document_ids=document_ids)
        self._gate.load(self._candidates)

        self._field_table.set_candidates(
            self._candidates,
            self._gate.records(),
            document_ids=self._gate.document_ids,
        )
        self._sync_primary_owner()
        self._refresh_pager()
        # 阶段先落、统计后落：``set_stage`` 在没有详情时会把状态栏左栏写成
        # 「待导入住院病历包」，若排在统计之后，刚导入好的病历包又被说成没导入。
        self.set_stage("candidates_ready")
        self._refresh_stats()
        self.set_body_state(STATE_READY if self._candidates else STATE_EMPTY)
        self._refresh_submit_button()

    def _sync_primary_owner(self) -> None:
        """一屏一个主角：主按钮的位置随工作阶段让位。

        没导入病历包时，「导入病历包」是主按钮；导入之后它降为 ghost，
        主按钮让给确认条里的「确认本字段」—— 否则一屏两个 primary，
        人不知道该先点哪个。
        """
        has_candidates = bool(self._candidates)
        variant = "ghost" if has_candidates else "primary"
        if self._import_button.property("variant") != variant:
            self._import_button.setProperty("variant", variant)
            style = self._import_button.style()
            style.unpolish(self._import_button)
            style.polish(self._import_button)

    def _on_field_selected(self, field_name: str) -> None:
        """选中一行：出处面板给出出处，确认条给出可做的动作。"""
        if not field_name:
            self._evidence_panel.set_evidence(None)
            self._confirm_bar.set_target("", None)
            return
        candidate = self._gate.primary_candidate(field_name)
        evidence = candidate.evidence if candidate else None
        document = self._document_for(evidence.doc_id) if evidence else None
        self._evidence_panel.set_evidence(
            evidence,
            document,
            status=candidate.status.value if candidate else "",
            failure_cause=candidate.failure_cause.value if candidate and candidate.failure_cause else "",
            basis=candidate.basis if candidate else "",
            basis_kind=candidate.basis_kind if candidate else "明文",
            field_name=field_name,
        )
        self._confirm_bar.set_target(field_name, candidate)

    def _on_confirm_request(self, request: ConfirmRequest) -> None:
        """确认条提交：走确认闸门，成功更新表格，失败把原因说清楚。"""
        try:
            record = self._gate.confirm(
                request.field_name,
                request.choice,
                value=request.value or None,
                reason=request.reason,
                confirmed_by=request.confirmed_by,
            )
        except Exception as exc:  # 守卫拒掉的非法确认：说清原因，不静默
            self._confirm_bar.show_error(str(exc))
            return

        self._field_table.update_confirmation(
            record.field_name,
            CHOICE_LABELS[record.choice],
            record.confirmed_by,
            record.confirmed_at,
        )
        self._confirm_bar.show_success(
            f"已确认：{record.field_name} · {CHOICE_LABELS[record.choice]}"
        )
        self._refresh_stats()
        # 确认一条就重新判一次能不能提交：按钮的可用状态是**逐栏推进**的，
        # 不是「导入完就亮」。
        self._refresh_submit_button()

    def _on_pending_only_toggled(self, checked: bool) -> None:
        self._field_table.set_pending_only(checked)
        self._refresh_pager()

    # -------------------------------------------------------------- 导入与恢复
    def pick_case_pack(self) -> Optional[str]:
        """空态的下一步动作：选一个住院病历包目录并开始取材。

        选目录而不是选文件：病历包是「一个目录里一堆文书 + 结构化导出表」，
        选文件会让人以为只能导一个 xlsx。

        选完就把包丢进后台线程池（``start_extraction``），界面切加载态。
        返回选中的目录；取消则返回 ``None``（**不报错**：取消不是错误）。
        """
        directory = QFileDialog.getExistingDirectory(
            self,
            "选择住院病历包目录",
            str(Path.cwd()),
            QFileDialog.ShowDirsOnly,
        )
        if not directory:
            return None
        self.open_case_pack(directory)
        return directory

    def open_case_pack(self, path: "str | Path") -> bool:
        """打开一份病历包（目录）并开始取材。

        包读不动时**显式报错**（给错误码与恢复路径），不静默留在空态 ——
        空态说「还没导入」，错态说「导入了但读不动」，两件事不能混。
        """
        directory = Path(path)
        try:
            package = load_case_pack(directory)
        except Exception as exc:
            code = getattr(getattr(exc, "code", None), "value", "") or "E1004"
            self.set_error(code, f"病历包读不动：{exc}")
            return False
        # 病历包路径记下来：提交链路按路径重取一次（同一份包、同一套取材口径）。
        self._case_path = directory
        self._submit_version = 1
        self.set_cases([package.inpatient_no or directory.name])
        self.start_extraction(package)
        return True

    def retry_extraction(self) -> bool:
        """重跑取材（错态的「重试取材」与 F5 快捷键都走这里）。

        没有可重跑的包时回到导入动作 —— 重试一个不存在的包没有意义。
        """
        if self._package is None:
            self.pick_case_pack()
            return False
        self.start_extraction(self._package)
        return True

    def _on_recovery_requested(self, action: str) -> None:
        """错态的三条恢复路径。

        * ``retry`` —— 原样重跑一遍取材；
        * ``deterministic`` —— **切确定性方案**：只跑不调模型的取材工具，
          模型不可达的那几栏留空并说明，不去撞注定失败的调用；
        * ``manual`` —— 交人工裁定：本单留在原地，状态栏说明要人处理，
          **不自动推进任何业务状态**。
        """
        if action == "retry":
            self.retry_extraction()
            return
        if action == "deterministic":
            self._run_deterministic_extraction()
            return
        if action == "manual":
            # 先切阶段（阶段会改状态栏文案），再写说明 —— 顺序反了说明会被覆盖。
            self.set_stage("confirming", "人工处理中")
            self._status_left.setText("已标记为人工处理：请逐条裁定后再提交，本单状态未推进。")
            return
        self._status_left.setText(f"未知的恢复动作：{action}")

    def _run_deterministic_extraction(self) -> None:
        """切确定性方案重跑（只跑不调模型的工具）。"""
        from ..agent.registry import build_default_registry

        if self._package is None:
            self.pick_case_pack()
            return
        self.set_loading("extracting", "切确定性方案：只跑不调模型的取材工具")
        try:
            registry = build_default_registry(whitelist=DETERMINISTIC_TOOLS)
        except Exception as exc:  # 白名单坏了要看得见
            self.set_error("E2001", f"确定性方案注册表构建失败：{exc}")
            return
        self._controller.start(self._package, registry=registry)

    # -------------------------------------------------------------- 拖放导入
    def dragEnterEvent(self, event: Any) -> None:  # noqa: N802 - Qt 命名
        """拖进来的目录若带住院病历包特征就接收，否则不接收。"""
        if self._dropped_case_dir(event):
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event: Any) -> None:  # noqa: N802 - Qt 命名
        """放下目录 → 打开病历包。"""
        directory = self._dropped_case_dir(event)
        if not directory:
            self.set_error("E1004", "放进来的不是住院病历包目录（需要一个装着文书与结构化导出表的目录）。")
            return
        event.acceptProposedAction()
        self.open_case_pack(directory)

    @staticmethod
    def _dropped_case_dir(event: Any) -> Optional[Path]:
        """从拖放事件里取病历包目录；取不到就返回 ``None``。"""
        mime = event.mimeData()
        if not mime.hasUrls():
            return None
        for url in mime.urls():
            if url.isLocalFile():
                path = Path(url.toLocalFile())
                if path.is_dir():
                    return path
        return None

    def _refresh_stats(self) -> None:
        """统计口径：**覆盖率按取到值计，失败率按 failed 计，不混算**。

        文案与 CLI 摘要共用 ``tristate.format_stats``，两处口径不会写成两套。
        """
        stats = self._gate.stats()
        self._coverage_label.setText(format_stats(stats))
        self._status_left.setText(
            f"住院号 {self._package.inpatient_no}" if self._package and self._package.inpatient_no
            else "待导入住院病历包"
        )

    def _document_for(self, doc_id: str) -> Optional[Document]:
        """按文书标识取原文（回跳原文用）。"""
        if self._package is None:
            return None
        for document in self._package.documents:
            if document.doc_id == doc_id:
                return document
        return None

    # -------------------------------------------------------------- 后台取材
    def start_extraction(self, case: CasePackage) -> None:
        """把一份病历包丢进后台线程池取材。

        界面立刻切加载态并返回；取材结果由信号驱动回到主线程。
        """
        self.set_loading("received", f"收到住院病历包 · 住院号 {case.inpatient_no or '（未取到）'}")
        self._controller.start(case)

    def _on_extraction_ok(self, payload: object) -> None:
        """后台取材完成：候选入表 + 轨迹留存。"""
        outcome = payload if isinstance(payload, ExtractionOutcome) else None
        if outcome is None:
            self.set_error("E2002", "后台取材没有返回结果，请重跑一遍。")
            return
        self._outcome = outcome
        self.load_candidates(
            outcome.candidates,
            package=outcome.package,
            trace=outcome.trace,
        )
        if not outcome.converged:
            # 未收敛不是「什么都没取到」：已取到的候选照常给，缺口说清楚。
            gap = "、".join(outcome.gap_fields) or "（未列）"
            blocked = "、".join(outcome.blocked_fields)
            detail = f"未收敛，缺口字段：{gap}"
            if blocked:
                detail += f"；其中被取材失败卡住：{blocked}"
            self._status_left.setText(detail)
        if outcome.degraded:
            self._tray.set_stage("extracting", outcome.degradation_reason)

    def _on_extraction_err(self, error_code: str, message: str) -> None:
        """后台取材失败：错态 + 错误码 + 恢复路径。"""
        self.set_error(error_code, message)

    # -------------------------------------------------------------- 三件套导出
    def export_bundle_to_default_dir(self) -> Optional[ExportArtifacts]:
        """导出三件套到 ``out/``（界面上的「导出三件套」按钮）。"""
        return self.export_bundle_to(out_dir())

    def export_bundle_to(self, out_dir: "str | Path") -> Optional[ExportArtifacts]:
        """导出三件套：填报表 xlsx + 审计行 csv + 轨迹 JSON。

        审计行**取自确认闸门的台账**：确认过的字段带确认人与确认时间，
        没确认的字段按候选态导出（动作列写「未确认（候选态）」，确认人留空）
        —— 没确认过的事不能写成确认过。

        导出失败**不静默**：把原因显示在状态栏上，并返回 ``None``。
        """
        if not self._candidates:
            self._status_left.setText("没有可导出的候选：请先导入病历包并跑取材。")
            return None

        audit_rows = self._gate.audit.rows()
        try:
            artifacts = export_bundle(
                candidates=self._candidates,
                trace_document=self._trace,
                out_dir=out_dir,
                inpatient_no=self._package.inpatient_no if self._package else "",
                case_no=self._package.case_no if self._package else "",
                submit_version=1,
                audit_rows=audit_rows or None,
            )
        except Exception as exc:
            self._status_left.setText(f"导出失败：{exc}")
            return None

        self._status_left.setText(
            f"三件套已导出：填报表 {artifacts.field_count} 栏、审计行 {artifacts.audit_rows} 行"
            f"（{artifacts.xlsx_path.parent}）"
        )
        return artifacts

    # -------------------------------------------------------------- 提交首页
    def _operator_name(self) -> str:
        """提交人：优先取确认条里填的姓名，没填就取已确认记录里的确认人。

        没有责任人的「已提交」不可追溯 —— 所以两处都空时**不给提交**，
        按钮上会写明缺什么。
        """
        name = self._confirm_bar.operator_name
        if name:
            return name
        for record in self._gate.records():
            if record.confirmed_by:
                return record.confirmed_by
        return ""

    def _guard_report(self) -> GuardReport:
        """按当前候选集跑一遍守门（与提交链路同一套规则、同一份口径）。"""
        return guard_report_for(self._candidates)

    def submit_readiness(self) -> SubmitReadiness:
        """当前能不能提交，以及为什么（按钮的可用状态由此决定）。"""
        return assess_readiness(
            self._gate,
            guard_report=self._guard_report(),
            operator=self._operator_name(),
        )

    def _refresh_submit_button(self) -> None:
        """把「能不能提交」刷到按钮上：能用就亮，不能用就**说清为什么**。"""
        readiness = self.submit_readiness()
        self._submit_button.setEnabled(readiness.ready)
        self._submit_button.setToolTip(readiness.reason)

    def submit_frontpage(self) -> Optional[SubmitFlowResult]:
        """「提交首页」按钮：走已有的端到端提交链路（后台线程，界面不卡）。

        界面**不另写一份提交逻辑**：报文裁剪、幂等键、回执解析与四类错误语义
        都在 ``outbound/mpi_submit``，整条链路在 ``ops/submit_flow``。
        这里只负责把窗口里的逐栏确认翻译成指令，并按回执三态更新界面。
        """
        readiness = self.submit_readiness()
        if not readiness.ready:
            self._status_left.setText(f"不能提交：{readiness.reason}")
            return None
        if self._case_path is None or self._package is None:
            self.set_error(
                ErrorCode.FILE_NOT_FOUND.value,
                "不知道这份病历包是从哪儿读进来的：请重新导入病历包再提交。",
            )
            return None

        request = SubmitRequest(
            case_path=self._case_path,
            out_dir=out_dir(),
            operator=self._operator_name(),
            instructions=tuple(instructions_from_gate(self._gate)),
            submit_version=int(self._submit_version),
        )
        self.set_stage("submitting", f"提交中：住院号 {self._package.inpatient_no}")
        self._status_left.setText(f"正在提交住院号 {self._package.inpatient_no} …")
        self._submit_controller.start(request)
        return None

    def _on_submit_ok(self, payload: object) -> None:
        """提交有结果了：按回执三态落地。

        * ``accepted`` —— 状态栏给回执号与病案号，整单态 submitted/accepted；
        * ``rejected`` —— 错态给**平台原样的回执错误码**（不改写、不归并）；
        * ``pending_ack`` —— 托盘亮起待重投提醒（超时不是拒收）。
        """
        result = payload if isinstance(payload, SubmitFlowResult) else None
        if result is None:
            self.set_error(
                ErrorCode.TOOL_FAILED.value,
                "后台提交没有返回结果，请重试一次（重试用同一把幂等键，不会重复提交）。",
            )
            return
        self._last_submit_result = result
        code = int(result.exit_code)

        if code == EXIT_OK:
            receipt = result.submit_result
            receipt_no = receipt.receipt_no if receipt else ""
            self.set_stage("submitted", f"回执号 {receipt_no}")
            self._status_left.setText(
                f"提交成功：回执号 {receipt_no} · 病案号 {result.case_no or '（未取到）'}"
                f" · 整单态 {result.order_state}"
            )
            self._submit_button.setEnabled(False)
            self._submit_button.setToolTip(
                "本单已提交：同一把幂等键重投不会在平台上产生第二份首页。"
            )
            return

        if code == EXIT_REJECTED:
            receipt = result.submit_result
            error_code = (receipt.error_code if receipt else "") or "MPI-REJECTED"
            message = (receipt.error_message if receipt else "") or "平台拒收，未给出原因"
            # 平台拒收过的幂等键**不得复用**（台账会判 E2602 冲突）：
            # 改完字段后按新版本重提。
            self._submit_version += 1
            self.set_error(
                error_code,
                f"{message}（改完字段后按 v{self._submit_version} 重提）",
                title=f"平台拒收 · 错误码 {error_code}",
            )
            self._refresh_submit_button()
            return

        if code == EXIT_PENDING_ACK:
            receipt = result.submit_result
            detail = (receipt.error_message if receipt else "") or "提交超时，平台回执未到"
            self.notify_pending_ack(result.inpatient_no, detail)
            self._status_left.setText(
                f"平台状态未知（待重投）：{detail} —— 同一把幂等键重投，不会产生第二份首页。"
            )
            self._refresh_submit_button()
            return

        # 守门拦下 / 未确认栏位 / 取材未收敛 / 提交过程出错：都说清为什么。
        self.set_error(
            self._blocked_code(result),
            result.blocked_reason or "提交未成行。",
            title="提交未成行",
        )
        self._refresh_submit_button()

    def _on_submit_err(self, error_code: str, message: str) -> None:
        """后台提交抛错：错态 + 错误码（状态不被误推进）。"""
        self.set_error(error_code, message, title="提交未成行")

    @staticmethod
    def _blocked_code(result: SubmitFlowResult) -> str:
        """被拦下时给个能定位的错误码（守门规则号 / 链路错误码）。"""
        if result.guard_report is not None and result.guard_report.violations:
            return result.guard_report.violations[0].rule_id
        if result.exit_code == EXIT_PENDING_FIELDS:
            return ErrorCode.STATE_PRECONDITION_FAILED.value
        if result.exit_code == EXIT_NOT_CONVERGED:
            return ErrorCode.NOT_CONVERGED.value
        text = result.blocked_reason or ""
        if text.startswith("[") and "]" in text:
            return text[1 : text.index("]")]
        return ErrorCode.TOOL_FAILED.value

    def _on_tray_replay_requested(self, inpatient_no: str) -> None:
        """托盘点「重投待确认提交」：用**同一把幂等键**再发一次。

        超时只说明「我们没收到回执」，不说明「平台没收到」。重投走同一把键，
        平台侧按键去重，因此不会在平台上落两份首页。
        """
        if not inpatient_no:
            return
        self.submit_frontpage()

    # -------------------------------------------------------------- 托盘
    def _on_tray_open_requested(self) -> None:
        """托盘点「打开主窗口」：把窗口拉回来。"""
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def notify_pending_ack(self, inpatient_no: str, detail: str = "") -> None:
        """提交超时：托盘亮起待重投提醒（超时不是失败，别混成拒收）。"""
        self._tray.notify_pending_ack(inpatient_no, detail)

    # -------------------------------------------------------------- 属性
    @property
    def field_table(self) -> FieldTable:
        return self._field_table

    @property
    def evidence_panel(self) -> EvidencePanel:
        return self._evidence_panel

    @property
    def confirm_bar(self) -> ConfirmBar:
        return self._confirm_bar

    @property
    def confirmation_gate(self) -> ConfirmationGate:
        return self._gate

    @property
    def case_list(self) -> QListWidget:
        return self._case_list

    @property
    def splitter(self) -> QSplitter:
        return self._splitter

    @property
    def tray(self) -> StageTray:
        return self._tray

    @property
    def empty_banner(self) -> EmptyBanner:
        return self._empty_banner

    @property
    def loading_banner(self) -> LoadingBanner:
        return self._loading_banner

    @property
    def error_banner(self) -> ErrorBanner:
        return self._error_banner

    @property
    def pager(self) -> Pager:
        return self._pager

    @property
    def import_button(self) -> QPushButton:
        return self._import_button

    @property
    def export_button(self) -> QPushButton:
        return self._export_button

    @property
    def submit_button(self) -> QPushButton:
        return self._submit_button

    @property
    def submit_controller(self) -> SubmitController:
        """后台提交控制器（测试与脚本用）。"""
        return self._submit_controller

    @property
    def last_submit_result(self) -> Optional[SubmitFlowResult]:
        """最近一次提交的结果（未提交过时为 ``None``）。"""
        return self._last_submit_result

    def status_text(self) -> str:
        """状态栏左侧文案（测试与截图核验用）。"""
        return self._status_left.text()

    @property
    def controller(self) -> ExtractionController:
        return self._controller

    @property
    def outcome(self) -> Optional[ExtractionOutcome]:
        """最近一次后台取材的结果。"""
        return self._outcome
