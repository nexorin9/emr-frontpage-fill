"""后台取材：编排跑在线程池里，界面线程只收信号改界面。

桌面常驻形态的第一条硬约束：**取材时窗口不能卡**。编码员把病历包拖进窗口
之后，窗口得一直是活的 —— 托盘里看得到阶段走到哪一步了，主屏给加载态，
而不是白屏十几秒。

分工是死的：

* **后台线程**：读包、跑工具、跑编排、算口径护栏；它**只发信号**，不碰任何控件；
* **主线程**：收到信号就更新界面（阶段进度、加载态、候选表、导出）。

一条纪律：**界面状态只由信号驱动**。后台线程直接改控件是 Qt 里最常见的
崩溃来源（跨线程改 UI），这里用「后台只发信号、主线程只改界面」把它堵死。

取材编排未收敛**不是失败**：已取到的候选对编码员仍然有用。因此
``run_extraction`` 在未收敛时照样返回结果（``converged=False`` + 缺口字段清单），
由界面决定怎么报 —— 这与 CLI 运维通道同一口径（``cli._extract_state``）。

模型不可达也不是「整单报废」：模型相关的栏目落 ``failed``，其余栏目照常取到值，
界面据此给**错态**（错误码 + 恢复路径），而不是把整屏清空。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from ..agent.orchestrator import ExtractionOrchestrator
from ..agent.registry import ToolRegistry, build_default_registry
from ..agent.trace import build_extraction_trace
from ..errors import ErrorCode, ExtractionError, NotConvergedError
from ..models import CasePackage, FieldCandidate
from ..state.order_state import STAGE_CHAIN
from ..tools.guardrail import caliber_guardrail_summary

#: 取材的必填栏目（与 CLI 运维通道 ``_extract_state`` 同一口径）。
DEFAULT_REQUIRED_FIELDS: tuple[str, ...] = ("主要诊断", "主要手术", "离院方式")

#: 进度回调签名：``(阶段, 详情)``。
ProgressHook = Callable[[str, str], None]


@dataclass(frozen=True)
class ExtractionOutcome:
    """一次取材的结果（收敛、未收敛、模型降级都走这个结构）。

    ``converged=False`` 时 ``gap_fields`` / ``blocked_fields`` 给出还缺什么、
    哪些是被取材失败卡住的 —— 界面要能把这两件事分开说。
    """

    package: CasePackage
    candidates: tuple[FieldCandidate, ...]
    trace: dict[str, Any]
    order_state: str
    converged: bool
    gap_fields: tuple[str, ...] = ()
    blocked_fields: tuple[str, ...] = ()
    rounds: int = 0
    tool_calls: int = 0
    degraded: bool = False
    degradation_reason: str = ""
    error_code: str = ""
    message: str = ""

    @property
    def inpatient_no(self) -> str:
        return self.package.inpatient_no

    @property
    def case_no(self) -> str:
        return self.package.case_no

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "case_no": self.case_no,
            "order_state": self.order_state,
            "converged": self.converged,
            "gap_fields": list(self.gap_fields),
            "blocked_fields": list(self.blocked_fields),
            "rounds": self.rounds,
            "tool_calls": self.tool_calls,
            "candidates": len(self.candidates),
            "degraded": self.degraded,
            "degradation_reason": self.degradation_reason,
            "error_code": self.error_code,
            "message": self.message,
        }


def run_extraction(
    case: CasePackage,
    *,
    registry: Optional[ToolRegistry] = None,
    required_fields: Optional[Sequence[str]] = None,
    progress: Optional[ProgressHook] = None,
) -> ExtractionOutcome:
    """跑一遍取材编排（同步执行；线程池里跑的就是它）。

    ``progress`` 每推进一个阶段回调一次 ``(阶段, 详情)`` —— 阶段取自
    ``state.order_state.STAGE_CHAIN``，与托盘进度、状态栏进度同一份口径。

    编排未收敛时**照样返回结果**：已取到的候选对编码员仍然有用，
    缺口写在 ``gap_fields`` / ``blocked_fields`` 里。
    """
    fields = list(required_fields or DEFAULT_REQUIRED_FIELDS)
    notify: ProgressHook = progress or (lambda stage, detail: None)

    notify("received", f"收到住院病历包 · 住院号 {case.inpatient_no or '（未取到）'}")
    orchestrator = ExtractionOrchestrator(
        registry=registry if registry is not None else build_default_registry(),
        required_fields=fields,
    )
    notify("extracting", "开始取材编排：结构化来源、文书抽取、ICD 字典映射")

    converged = True
    gap_fields: tuple[str, ...] = ()
    blocked_fields: tuple[str, ...] = ()
    message = ""
    error_code = ""
    try:
        state = orchestrator.run(case)
    except NotConvergedError as err:
        # 未收敛不是失败：已取到的候选继续用，缺口字段交界面显示。
        state = err.state
        converged = False
        gap_fields = tuple(err.gap_fields)
        blocked_fields = tuple(err.blocked_fields)
        message = err.message
        error_code = err.code.value
    except ExtractionError as err:
        # 取材彻底跑不动（包读不动、编排内部异常）：显式失败，带错误码。
        raise ExtractionError(
            err.code,
            f"取材失败：{err.message}",
            **{**err.context, "stage": "extracting"},
        ) from err

    guardrail = caliber_guardrail_summary(case)
    trace = build_extraction_trace(case, state, guardrail)

    notify("candidates_ready", f"候选已就绪：{len(state.candidates)} 条")

    failed_fields = state.failed_fields()
    degraded = bool(failed_fields)
    degraded_reason = ""
    if degraded:
        degraded_reason = (
            f"{len(failed_fields)} 栏取材失败：{'、'.join(sorted(failed_fields))}"
        )

    return ExtractionOutcome(
        package=case,
        candidates=tuple(state.candidates),
        trace=trace,
        order_state=state.order_state.value,
        converged=converged,
        gap_fields=gap_fields,
        blocked_fields=blocked_fields,
        rounds=state.round_index,
        tool_calls=len(state.tool_calls),
        degraded=degraded,
        degradation_reason=degraded_reason,
        error_code=error_code,
        message=message,
    )


class ExtractionWorker(QObject):
    """后台取材的执行体（**只发信号，不碰控件**）。

    信号：

    * ``stage_changed(str, str)`` —— 阶段推进（阶段, 详情）；
    * ``finished_ok(object)`` —— 取材完成，载荷是 ``ExtractionOutcome``；
    * ``finished_err(str, str)`` —— 取材失败（错误码, 原因）。
    """

    stage_changed = Signal(str, str)
    finished_ok = Signal(object)
    finished_err = Signal(str, str)

    def __init__(
        self,
        case: CasePackage,
        *,
        registry: Optional[ToolRegistry] = None,
        required_fields: Optional[Sequence[str]] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._case = case
        self._registry = registry
        self._required_fields = list(required_fields or DEFAULT_REQUIRED_FIELDS)
        self._outcome: Optional[ExtractionOutcome] = None

    @property
    def outcome(self) -> Optional[ExtractionOutcome]:
        """最近一次取材的结果（未完成时为 ``None``）。"""
        return self._outcome

    def run(self) -> None:
        """执行取材（在后台线程里被调用）。"""
        try:
            outcome = run_extraction(
                self._case,
                registry=self._registry,
                required_fields=self._required_fields,
                progress=self._emit_stage,
            )
        except ExtractionError as err:
            self.finished_err.emit(err.code.value, err.message)
            return
        except Exception as err:  # pragma: no cover - 兜底：后台线程崩了要有人看见
            self.finished_err.emit("E2002", f"取材线程异常终止：{type(err).__name__}：{err}")
            return
        self._outcome = outcome
        self.finished_ok.emit(outcome)

    def _emit_stage(self, stage: str, detail: str) -> None:
        """把阶段推进转成信号（后台线程 → 主线程排队投递）。"""
        if stage not in STAGE_CHAIN:
            return
        self.stage_changed.emit(stage, detail)


class _Job(QRunnable):
    """把 ``ExtractionWorker.run`` 交给线程池的适配体。"""

    def __init__(self, worker: ExtractionWorker) -> None:
        super().__init__()
        self._worker = worker

    def run(self) -> None:  # pragma: no cover - 由线程池线程调用
        self._worker.run()


class ExtractionController(QObject):
    """线程池调度器：界面侧的「开始取材 / 取材好了吗」入口。

    界面只跟这个类打交道：``start()`` 丢进线程池，信号由它转发。
    它**不知道**任何控件，因此可以被命令行脚本与测试直接复用。
    """

    stage_changed = Signal(str, str)
    finished_ok = Signal(object)
    finished_err = Signal(str, str)

    def __init__(self, pool: Optional[QThreadPool] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._pool = pool if pool is not None else QThreadPool()
        self._worker: Optional[ExtractionWorker] = None
        self._job: Optional[_Job] = None
        self._outcome: Optional[ExtractionOutcome] = None
        self._running = False

    @property
    def outcome(self) -> Optional[ExtractionOutcome]:
        return self._outcome

    @property
    def busy(self) -> bool:
        """取材是否还在跑（只看本控制器派出去的那一趟）。"""
        return self._running

    def start(
        self,
        case: CasePackage,
        *,
        registry: Optional[ToolRegistry] = None,
        required_fields: Optional[Sequence[str]] = None,
    ) -> ExtractionWorker:
        """把一次取材丢进线程池，立即返回（不阻塞界面）。"""
        if self.busy:
            raise ExtractionError(
                ErrorCode.TOOL_FAILED,
                "上一份病历包还在取材，请等它跑完再导入下一份。",
                stage="extracting",
            )
        worker = ExtractionWorker(
            case,
            registry=registry,
            required_fields=required_fields,
        )
        worker.stage_changed.connect(self.stage_changed)
        worker.finished_ok.connect(self._on_ok)
        worker.finished_err.connect(self._on_err)
        job = _Job(worker)
        job.setAutoDelete(True)
        self._worker = worker
        self._job = job
        self._running = True
        self._pool.start(job)
        return worker

    def wait(self, msecs: int = 30000) -> bool:
        """等取材跑完（测试与脚本用；界面不调用）。"""
        return self._pool.waitForDone(msecs)

    def _on_ok(self, payload: object) -> None:
        self._running = False
        self._outcome = payload if isinstance(payload, ExtractionOutcome) else None
        self.finished_ok.emit(payload)

    def _on_err(self, code: str, message: str) -> None:
        self._running = False
        self.finished_err.emit(code, message)


__all__ = [
    "DEFAULT_REQUIRED_FIELDS",
    "ExtractionController",
    "ExtractionOutcome",
    "ExtractionWorker",
    "ProgressHook",
    "run_extraction",
]
