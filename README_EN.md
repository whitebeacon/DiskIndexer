# DiskIndexer

[Windows downloads](https://github.com/whitebeacon/DiskIndexer/releases/latest) · [中文说明](README.md) · [Changelog](CHANGELOG.md)

Find a file on an external drive without plugging it back in. DiskIndexer saves file names, folder relationships, sizes and modification times in a local SQLite database. You can search across drives, imported catalogs and hand-written folder lists. The Windows interface is in Simplified Chinese.

![The library view shows local folders and editable catalogs](docs/screenshots/library.png)

## Get started

1. Download `DiskIndexer-v3.1-win64.zip` from [Releases](https://github.com/whitebeacon/DiskIndexer/releases/latest). Extract it to a writable folder on 64-bit Windows and run `DiskIndexer-v3.1.exe`. Python is not required.
2. Choose **添加索引源 → 添加目录** to scan a folder. Once the scan finishes, press Ctrl+F, type a name and press Enter.
3. Select **全部索引源** to search all sources. Select a result to copy its path. If the drive is connected, **打开所在位置** opens its location in Explorer.

Upgrading? Close the old version, back up the entire `库` folder and put the new EXE next to it. To search another database without replacing the current one, use **添加附加库**. Attached catalogs are read-only.

## Try the example without a drive

Choose **添加索引源 → 新建网盘 / 自定义清单**, give the list a name and click **追加 TXT…**. Select [课程目录.txt](examples/课程目录.txt) and save. Select the new source and click **编辑清单** to reopen it.

- Enter creates a sibling. Tab and Shift+Tab change the nesting level. Ctrl+S saves.
- **导出可编辑 TXT…** keeps the indentation for editing in a text editor.
- **下载前查重** checks a batch of [resource titles](examples/资源标题.txt) against your catalog. Paste one title per line and press Ctrl+Enter. Links are ignored.
- **目录查重** groups similar folders using names, structure, file counts and sizes. **排除名单** excludes backup sources from both comparison modes without removing them from normal search.

![Comparison results grouped by resource title](docs/screenshots/titles.png)

The results describe the last scan or saved list. DiskIndexer does not compare file contents, contact cloud services or delete duplicates. Verify matches on the original drive. Treat the database and title cache as private: both contain names from your files.

## Development

Run `py -3.11 src/dir_index_v2.py` from the repository root with a Windows Python installation that includes Tk. See [CONTRIBUTING.md](CONTRIBUTING.md) for tests and packaging.

Copyright © 2026 whitebeacon · [MIT](LICENSE)
