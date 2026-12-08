"""运维通道的底座模块（CLI 子命令的实现放在这里）。

CLI（``frontpage_fill/cli.py``）只做**参数解析与结果呈现**，三条重活放在这
个包里，好让它们能被单独测试：

- :mod:`doctor` —— 环境变量与端点连通性自检（凭据位只报有没有配，不报明文）；
- :mod:`replay` —— 从轨迹 JSON 重建字段候选与出处，输出可读复盘文本；
- :mod:`gold_eval` —— 调 ``scripts/eval_gold.py`` 跑金标准回归并判门槛。
"""

from .doctor import DoctorReport, check_env, probe_endpoint
from .gold_eval import render_summary, run_gold_eval, summarize
from .replay import ReplaySource, load_replay_source, render_replay

__all__ = [
    "DoctorReport",
    "ReplaySource",
    "check_env",
    "load_replay_source",
    "probe_endpoint",
    "render_replay",
    "render_summary",
    "run_gold_eval",
    "summarize",
]
