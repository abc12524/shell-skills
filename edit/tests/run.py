#!/usr/bin/env python3
"""一键跑 edit 的全部单元测试：python3 tests/run.py（在 edit/ 目录下）。"""

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

suite = unittest.defaultTestLoader.discover(str(HERE), pattern="test_*.py",
                                            top_level_dir=str(HERE))
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
