"""本地病案平台替身（**测试替身层**：协议级，不进产品代码）。

这个模块只出现在 ``tests/`` 下 —— 它是端到端回归用的**本地替身**，替的是
「院内科网里的病案平台前置机」那台机器。产品代码里没有它，也不会有它：
产品走的是真实对接面 ``POST {CF_MPI_BASE_URL}/api/v1/medical-record/frontpage``，
凭据（主机地址 / 令牌 / 应用标识）从环境变量读（``CF_MPI_*``）。测试把
``CF_MPI_BASE_URL`` 指到这个替身上，仅此而已。

替身按**协议**实现，不是内存假对象：

- 真的起一个 HTTP 服务（``127.0.0.1`` 随机端口），产品走真的出站客户端；
- 真的校验请求头（``Authorization`` / ``X-App-Key`` / ``Idempotency-Key``）；
- 真的按 ``Idempotency-Key`` 去重 —— **同一把键重投只落一份首页**，重投返回
  首次回执（这正是院内平台该有的行为，也是「幂等」这条纪律的验收口径）；
- 真的把请求体原样记下来，测试据此断言「未确认栏位没进提交体」。

用法::

    stub = LocalPlatformStub()
    stub.start()
    try:
        os.environ["CF_MPI_BASE_URL"] = stub.base_url
        ...
    finally:
        stub.stop()
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

#: 替身认识的提交路径（与产品的 ``SUBMIT_PATH`` 一致）。
STUB_SUBMIT_PATH = "/api/v1/medical-record/frontpage"

#: 替身认的凭据（测试用；不是真密钥）。
STUB_TOKEN = "mpi-token-not-a-real-secret"
STUB_APP_KEY = "mpi-app-key-not-a-real-secret"


class _StubHandler(BaseHTTPRequestHandler):
    """把 POST 转交给替身实例处理。"""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {"__unparsable__": raw.decode("utf-8", "replace")}
        status, payload = self.server.handle(  # type: ignore[attr-defined]
            path=urlsplit(self.path).path,
            headers={key.lower(): value for key, value in self.headers.items()},
            body=body,
        )
        data = payload.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端超时后已断开：超时用例里会发生，不算错误。
            pass

    def log_message(self, *args: Any) -> None:  # noqa: D401 - 静音访问日志
        return


class LocalPlatformStub:
    """本地病案平台替身（协议级 HTTP 服务）。

    三件事：

    1. 按 ``Idempotency-Key`` 去重 —— 同键只**落一份**首页，重投返回首次回执；
    2. 把每次请求原样记下来（路径 / 请求头 / 报文），供断言用；
    3. 校验凭据头 —— 缺 ``Authorization`` / ``X-App-Key`` 一律 401。
    """

    def __init__(
        self,
        *,
        token: str = STUB_TOKEN,
        app_key: str = STUB_APP_KEY,
        submit_path: str = STUB_SUBMIT_PATH,
        accept: bool = True,
        reject_code: str = "MPI-4021",
        reject_message: str = "必填栏缺失",
    ) -> None:
        self.token = token
        self.app_key = app_key
        self.submit_path = submit_path
        self.accept = accept
        self.reject_code = reject_code
        self.reject_message = reject_message
        self.requests: list[dict[str, Any]] = []
        self.landed: dict[str, dict[str, Any]] = {}
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._counter = 0

    # —— 生命周期 ——

    def start(self) -> str:
        """起服务，返回 ``base_url``。"""
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        server.handle = self.handle  # type: ignore[attr-defined]
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.daemon = True
        thread.start()
        self._server = server
        self._thread = thread
        return self.base_url

    def stop(self) -> None:
        """关服务。"""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("替身还没起服务")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def landed_count(self) -> int:
        """平台上真正落地的首页份数（同键重投不增）。"""
        return len(self.landed)

    @property
    def request_count(self) -> int:
        """收到的请求次数（同键重投会 +1，但落地份数不变）。"""
        return len(self.requests)

    # —— 请求处理 ——

    def handle(
        self,
        *,
        path: str,
        headers: dict[str, str],
        body: dict[str, Any],
    ) -> tuple[int, str]:
        self.requests.append({"path": path, "headers": dict(headers), "body": body})

        if path != self.submit_path:
            return 404, json.dumps(
                {"code": "MPI-404", "message": f"未知路径 {path}"}, ensure_ascii=False
            )

        if headers.get("authorization") != f"Bearer {self.token}":
            return 401, json.dumps(
                {"code": "MPI-401", "message": "令牌无效"}, ensure_ascii=False
            )
        if headers.get("x-app-key") != self.app_key:
            return 401, json.dumps(
                {"code": "MPI-401", "message": "应用标识无效"}, ensure_ascii=False
            )

        key = unquote(headers.get("idempotency-key", "") or "")
        if not key:
            return 400, json.dumps(
                {"code": "MPI-400", "message": "缺 Idempotency-Key"}, ensure_ascii=False
            )

        # 同键重投：平台侧只落一份，返回首次回执。
        if key in self.landed:
            return 200, json.dumps(
                {"code": "0", "message": "success", "data": dict(self.landed[key])},
                ensure_ascii=False,
            )

        if not self.accept:
            return 200, json.dumps(
                {
                    "code": self.reject_code,
                    "message": self.reject_message,
                    "data": {
                        "status": "rejected",
                        "error_code": self.reject_code,
                        "error_message": self.reject_message,
                    },
                },
                ensure_ascii=False,
            )

        self._counter += 1
        data = {
            "case_no": str(body.get("case_no", "") or ""),
            "submit_version": int(body.get("submit_version", 1) or 1),
            "receipt_no": f"回执号示例-{self._counter:03d}",
            "status": "accepted",
        }
        self.landed[key] = data
        return 200, json.dumps(
            {"code": "0", "message": "success", "data": dict(data)}, ensure_ascii=False
        )


__all__ = [
    "STUB_APP_KEY",
    "STUB_SUBMIT_PATH",
    "STUB_TOKEN",
    "LocalPlatformStub",
    "main",
]


def main(argv: Optional[list[str]] = None) -> int:
    """把替身跑成一个独立进程（端到端脚本用它当「院内平台」）。

    启动后把 ``{"base_url", "token", "app_key"}`` 写进 ``--state-file``，
    调用方从那里读端点与凭据 —— 与真实部署一样：**端点与凭据都从环境变量
    来**，脚本不把地址写死在命令行参数里。
    """
    import argparse
    import signal
    import time

    parser = argparse.ArgumentParser(
        prog="mpi-stub",
        description="本地病案平台替身（测试替身层；协议级 HTTP 服务）",
    )
    parser.add_argument("--state-file", required=True, help="启动信息写到这个文件")
    parser.add_argument("--token", default=STUB_TOKEN, help="替身认的令牌（测试用）")
    parser.add_argument("--app-key", default=STUB_APP_KEY, help="替身认的应用标识（测试用）")
    args = parser.parse_args(argv)

    stub = LocalPlatformStub(token=args.token, app_key=args.app_key)
    base_url = stub.start()

    state_path = Path(args.state_file)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {"base_url": base_url, "token": stub.token, "app_key": stub.app_key},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"本地病案平台替身已启动：{base_url}", flush=True)

    stop = {"now": False}

    def _handle(signum: int, frame: Any) -> None:  # noqa: ANN001 - 信号回调签名
        stop["now"] = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    try:
        while not stop["now"]:
            time.sleep(0.2)
    finally:
        stub.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
