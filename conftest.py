"""让 pytest 在未安装包的情况下也能从 ``src/`` 导入 ``frontpage_fill``。"""

import os
import sys
from pathlib import Path

# Qt 界面测试必须离屏跑：CI 与无显示环境里没有 X server，offscreen 才能建起 QApplication。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SRC = Path(__file__).parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
