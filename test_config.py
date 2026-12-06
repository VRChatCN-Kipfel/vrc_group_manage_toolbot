"""兼容旧测试入口，运行隔离测试，不加载真实业务或写入运行数据。"""

from pathlib import Path
import unittest


def main():
    suite = unittest.defaultTestLoader.discover(
        str(Path(__file__).parent / "tests"), pattern="test_*.py"
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
