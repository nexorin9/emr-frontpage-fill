"""后台提交：把「提交首页」丢进线程池，界面不卡。

提交是一次**出站 HTTP 调用**（超时上限 20 秒，还可能带 5xx 退避重试）。
放在主线程里跑，窗口会整段僵住 —— 编码员看着像程序死了，还可能以为要点
第二次（于是同一份首页被提交两遍）。因此提交与取材一样走线程池。

分工与取材那条纪律一致：**后台线程只发信号，主线程才改界面**。后台线程
里跑的是**已有的端到端提交链路**（``ops/submit_flow.run_submit_flow``），
界面不另写一份提交逻辑。

凭据从环境变量读（``CF_MPI_BASE_URL`` / ``CF_MPI_TOKEN`` / ``CF_MPI_APP_KEY``），
代码内不出现主机地址或令牌字面量。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from ..errors import ErrorCode, ExtractionError
from ..ops.submit_flow import ConfirmationInstruction, SubmitFlowResult
from .submit_action import run_ui_submit


@dataclass(frozen=True)
class SubmitRequest:
    """一次提交请求（主线程组装，后台线程执行）。

    **确认指令在主线程组装**：界面里的确认记录是主线程的状态，跨线程直接
    读确认闸门不安全。在主线程把确认结果快照成不可变的指令列表，后台线程
    只管照单执行。
    """

    case_path: Path
    out_dir: Path
    operator: str
    instructions: tuple[ConfirmationInstruction, ...]
    submit_version: int = 1


class SubmitWorker(QObject):
    """后台提交的执行体（**只发信号，不碰控件**）。"""

    finished_ok = Signal(object)
    finished_err = Signal(str, str)

    def __init__(
        self,
        request: SubmitRequest,
        *,
        db_path: Optional[Path | str] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._request = request
        self._db_path = db_path
        self._result: Optional[SubmitFlowResult] = None

    @property
    def result(self) -> Optional[SubmitFlowResult]:
        """最近一次提交的结果（未完成时为 ``None``）。"""
        return self._result

    def run(self) -> None:
        """执行提交（在后台线程里被调用）。"""
        try:
            result = run_ui_submit(
                case_path=self._request.case_path,
                out_dir=self._request.out_dir,
                operator=self._request.operator,
                instructions=self._request.instructions,
                submit_version=int(self._request.submit_version),
                db_path=self._db_path,
            )
        except ExtractionError as err:
            self.finished_err.emit(err.code.value, err.message)
            return
        except Exception as err:  # pragma: no cover - 兜底：后台线程崩了要有人看见
            self.finished_err.emit(
                ErrorCode.TOOL_FAILED.value,
                f"提交线程异常终止：{type(err).__name__}：{err}",
            )
            return
        self._result = result
        self.finished_ok.emit(result)


class _Job(QRunnable):
    """把 ``SubmitWorker.run`` 交给线程池的适配体。"""

    def __init__(self, worker: SubmitWorker) -> None:
        super().__init__()
        self._worker = worker

    def run(self) -> None:  # pragma: no cover - 由线程池线程调用
        self._worker.run()


class SubmitController(QObject):
    """线程池调度器：界面侧的「提交首页 / 重投」入口。

    与 ``ui/worker.py`` 的 ``ExtractionController`` 同一形状：界面只跟这个
    类打交道，``start()`` 丢进线程池，信号由它转发。
    """

    started = Signal()
    finished_ok = Signal(object)
    finished_err = Signal(str, str)

    def __init__(
        self,
        pool: Optional[QThreadPool] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._pool = pool if pool is not None else QThreadPool()
        self._worker: Optional[SubmitWorker] = None
        self._job: Optional[_Job] = None
        self._result: Optional[SubmitFlowResult] = None
        self._running = False

    @property
    def result(self) -> Optional[SubmitFlowResult]:
        return self._result

    @property
    def busy(self) -> bool:
        """提交是否还在跑。"""
        return self._running

    def start(
        self,
        request: SubmitRequest,
        *,
        db_path: Optional[Path | str] = None,
    ) -> SubmitWorker:
        """把一次提交丢进线程池，立即返回（不阻塞界面）。"""
        if self.busy:
            raise ExtractionError(
                ErrorCode.TOOL_FAILED,
                "上一笔提交还在进行中，请等它出结果再点提交。",
                stage="submitting",
            )
        worker = SubmitWorker(request, db_path=db_path)
        worker.finished_ok.connect(self._on_ok)
        worker.finished_err.connect(self._on_err)
        job = _Job(worker)
        job.setAutoDelete(True)
        self._worker = worker
        self._job = job
        self._running = True
        self.started.emit()
        self._pool.start(job)
        return worker

    def wait(self, msecs: int = 60000) -> bool:
        """等提交跑完（测试与脚本用；界面不调用）。"""
        return self._pool.waitForDone(msecs)

    def _on_ok(self, payload: object) -> None:
        self._running = False
        self._result = payload if isinstance(payload, SubmitFlowResult) else None
        self.finished_ok.emit(payload)

    def _on_err(self, code: str, message: str) -> None:
        self._running = False
        self.finished_err.emit(code, message)


__all__ = [
    "SubmitController",
    "SubmitRequest",
    "SubmitWorker",
]
