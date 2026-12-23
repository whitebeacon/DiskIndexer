"""Build the Windows application and the release archive."""
import argparse
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

import PyInstaller.__main__

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from library import APP_VERSION


def main():
    parser = argparse.ArgumentParser(description="打包硬盘索引库")
    parser.add_argument("--tag", help="发布时检查标签与程序版本是否一致")
    args = parser.parse_args()
    version = f"v{APP_VERSION}"
    if args.tag and args.tag != version:
        parser.error(f"标签 {args.tag} 与程序版本 {version} 不一致")
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        parser.error("请使用 64 位 Windows Python 打包")

    name = f"DiskIndexer-{version}"
    dist = ROOT / "dist"
    build = ROOT / "build"
    doc = ROOT / "docs" / f"使用说明_{version}.txt"
    assets = ROOT / "assets"
    if not doc.is_file():
        parser.error(f"缺少使用说明：{doc}")
    PyInstaller.__main__.run([
        "--noconfirm", "--onefile", "--windowed", "--name", name,
        "--icon", str(assets / "硬盘索引库.ico"),
        "--add-data", f"{assets / 'ui_icons.png'}:assets",
        "--distpath", str(dist), "--workpath", str(build), "--specpath", str(build),
        str(SRC / "dir_index_v2.py"),
    ])
    exe = dist / f"{name}.exe"
    archive = dist / f"{name}-win64.zip"
    with ZipFile(archive, "w", ZIP_DEFLATED) as package:
        for path in (exe, doc, ROOT / "LICENSE"):
            package.write(path, f"{name}/{path.name}")
        for example in sorted((ROOT / "examples").glob("*.txt")):
            package.write(example, f"{name}/examples/{example.name}")
    print(f"\n{exe}\n{archive}")


if __name__ == "__main__":
    main()
