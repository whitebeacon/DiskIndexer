"""Run the standalone test programs in isolated Python processes."""

import argparse
from pathlib import Path
import subprocess
import sys

TESTS = Path(__file__).resolve().parents[1] / "tests"
CORE = ("test_dirindexer.py", "test_v2.py", "test_v2_3.py", "test_comparison.py")
GUI = ("test_gui_e2e.py", "test_v2_gui.py")


def main():
    parser = argparse.ArgumentParser(description="运行硬盘索引库测试")
    parser.add_argument("--gui", action="store_true", help="同时运行两个窗口测试")
    args = parser.parse_args()
    for script in CORE + (GUI if args.gui else ()):
        print(f"\n--- {script} ---", flush=True)
        rc = subprocess.run([sys.executable, "-X", "utf8", str(TESTS / script)]).returncode
        if rc:
            return rc
    return 0


if __name__ == "__main__":
    sys.exit(main())
