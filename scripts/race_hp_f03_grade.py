#!/usr/bin/env python3
"""``race_hp_f03_grade`` 的 .py 入口转调。

主实现与可执行脚本同名无后缀：``scripts/race_hp_f03_grade``。
这样无论调用方使用 ``python scripts/race_hp_f03_grade.py``、
``python scripts/race_hp_f03_grade`` 还是 ``./scripts/race_hp_f03_grade``，
都进入同一套并发双请求验收逻辑。
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path

_TARGET = Path(__file__).resolve().with_name("race_hp_f03_grade")

if __name__ == "__main__":
    sys.argv[0] = str(_TARGET)
    runpy.run_path(str(_TARGET), run_name="__main__")
