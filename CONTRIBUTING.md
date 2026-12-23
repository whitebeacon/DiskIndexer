# 开发指南

## 本地运行

使用 64 位 Windows 和带 Tcl/Tk 的 Python 3.11。在项目根目录执行：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe src\dir_index_v2.py
```

应用和测试只使用标准库。源码运行时，默认在项目根目录创建 `库`。调试时可用一个单独的数据库，避免把已有资料带入开发环境：

```powershell
$env:DIRINDEX_DB = "$PWD\build\sandbox\index.db"
.\.venv\Scripts\python.exe src\dir_index_v2.py
Remove-Item Env:DIRINDEX_DB
```

## 代码位置

| 模块 | 负责的功能 |
| --- | --- |
| `src/dir_index_v2.py` | 应用入口、索引管理、主库和附加库、搜索结果 |
| `src/library.py` | 盘符识别、SQLite 迁移、扫描、清单解析、导出 |
| `src/comparison.py` | 目录比对、排除规则、标题检索和缓存 |
| `src/dialogs.py` | 清单编辑、目录浏览及两个查重窗口 |
| `src/widgets.py` | Tk 主题、图标和表格提示 |
| `src/dir_indexer.py` | 早期目录清单工具，当前导出功能复用其中的树形排版和 Word 样式 |

## 测试

```powershell
.\.venv\Scripts\python.exe scripts\test.py
.\.venv\Scripts\python.exe scripts\test.py --gui
```

第一条运行扫描、迁移、查重、缓存和清单导出测试。第二条还会打开两个窗口，需在有桌面的 Windows 会话中执行。测试使用临时目录和示例数据。排查单项问题时也可以直接运行对应的 `tests/test_*.py` 文件。

改动涉及数据库时，请覆盖旧库打开、失败回滚和只读附加库。改动涉及界面时，请检查窄窗口、长目录名和键盘操作。提交问题时写明版本和复现步骤，用虚构名称展示目录树，不要附真实索引库、个人路径或分享链接。

## 构建与发布

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe scripts\build.py
```

`dist/` 中生成独立 EXE 和含说明、许可、示例清单的 ZIP。打包使用已提交的图标；只在更改绘图代码时运行 `scripts/draw_ui.py` 并检查 `assets/` 下的两个文件。

发布前更新 `src/library.py` 的 `APP_VERSION`、对应版本的使用说明、README 下载文件名和更新记录。验证 ZIP 解压后可启动、旧库可打开，再为通过测试的提交创建带说明的标签，例如：

```powershell
git tag -a v3.1 -m "硬盘索引库 v3.1：索引管理、清单编辑和跨盘查重"
git push origin v3.1
```

推送到 main 或向 main 提交拉取请求会运行 Windows 核心测试。推送 `v*` 标签时，测试通过后再执行打包；版本号和标签不一致会中止发布。标签说明用作 Release 正文。

已有标签但尚未创建 Release 时，可在 Actions → Windows → Run workflow 选择 main，填写原标签重新发布。工作流会检出该标签的代码进行测试和构建，无需移动标签。
