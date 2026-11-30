"""离线测试夹具：把 _stub 里的假 astrbot 塞进 sys.path，不需要真装 AstrBot。

跑法（任意目录）：
    python -m pytest tests -q
或
    python -m unittest discover -s tests -v
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STUB = os.path.join(HERE, "_stub")
PLUGIN = os.path.dirname(HERE)

for path in (STUB, PLUGIN):
    if path not in sys.path:
        sys.path.insert(0, path)
