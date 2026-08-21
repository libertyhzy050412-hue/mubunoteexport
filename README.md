# 幕布笔记本地导出工具（Batch V2 MVP）

这是一个 Windows 桌面工具，使用 Python、Tkinter 和 Playwright，通过用户手动登录后的幕布可见页面读取笔记，并按幕布文件夹层级保存为 Markdown。

当前实现以 `MUBUNOTEEXPORT_BATCH_V2_PLAN.md` 为准，批量流程已经改为：

```text
扫描全部目录 → 生成 manifest.json → 按 Manifest 导出 → 失败重试一次 → export_report.json
```

## 当前状态（2026-08-21）

已按 Step 1～Step 12 完成 V2 本地实现和回归测试：

- `DocumentListAdapter`：选择真实文档列表容器，逐屏滚动虚拟列表，不把侧栏一起滚动。
- `FolderNavigator`：使用完整点击路径、`EntryLocator` 和 `FolderSnapshot`；点击后验证面包屑/标题或列表 fingerprint 变化。
- `LibraryScanner`：只扫描目录和入口，不读取笔记正文、不写 Markdown。
- `ExportRunner`：只根据 Manifest 读取正文；有 href 使用独立笔记标签页，无 href 重放目录路径后点击。
- Manifest UTF-8 序列化、失败重试、停止状态和导出报告。
- 长笔记虚拟化节点逐屏读取，图片只保留 URL，不下载图片。
- Tkinter、手动登录、单篇导出、日志、停止任务和 Windows 安全文件写入继续保留。

本地测试已覆盖普通多级目录、同 `/app` SPA、嵌套同名目录、500 条虚拟列表、非文档 item、href/无 href 笔记、点击无状态变化、长笔记虚拟化、验证码正文关键词误报、重试、停止任务和 URL 查询参数隐私边界。当前全量基线为 41 项测试通过。测试不会登录真实账号，也不会自动批量读取账号内容。

## 安装与启动

推荐在 Windows 中双击：

```text
start.bat
```

它会创建 `.venv`、安装 `requirements.txt`、安装 Playwright Chromium，然后启动程序。

手动安装也可以使用：

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
python mubu_exporter.py
```

## 使用流程

1. 启动工具，等待可见的幕布浏览器窗口打开。
2. 在浏览器中手动登录幕布。工具不会填写或读取密码。
3. 登录后点击“检查登录状态”。工具会优先使用登录后的 `/app` 标签页，不把 `/home` 登录页当作文档页。
4. 先在幕布中打开一篇笔记，点击“导出当前笔记（单篇测试）”。
5. 选择本地导出根目录，点击“开始批量导出”，并确认操作。
6. 批量任务会先扫描目录并写出 Manifest，然后逐篇导出。期间可以点击“停止当前任务”；已经写入的文件不会删除。

每次任务都会创建新的目录，避免覆盖旧结果：

```text
选择的导出目录/
└─ mubu_export_YYYYMMDD_HHMMSS/
   ├─ Unity入门/
   │  ├─ Unity界面基础/
   │  │  ├─ Scene场景.md
   │  │  └─ Hierarchy.md
   │  └─ Unity工作原理/
   │     └─ 脚本基本规则.md
   ├─ 音乐/
   │  └─ 乐理.md
   ├─ manifest.json
   └─ export_report.json
```

同名笔记不会覆盖；同一父目录下具有不同幕布 identity 的同名文件夹会使用可读的 `(2)` 后缀，避免错误合并。

## Manifest schema

`manifest.json` 使用 UTF-8，当前版本为 `2`。它只保存目录定位信息，不保存正文：

```json
{
  "version": 2,
  "folder_count": 2,
  "document_count": 1,
  "unknown_count": 0,
  "documents": [
    {
      "id": "稳定的 SHA-256 ID",
      "title": "Scene场景",
      "folder_parts": ["Unity入门", "Unity界面基础"],
      "folder_path": {
        "parts": ["Unity入门", "Unity界面基础"],
        "locators": ["完整文件夹 EntryLocator 数组"]
      },
      "href": "https://mubu.com/doc/...",
      "locator": "笔记 EntryLocator",
      "status": "pending"
    }
  ]
}
```

实际 JSON 中 `locator` 和 `folder_path.locators` 是对象，包含名称、类型、href、data id、出现序号和行号等定位字段。不会写入 Cookie、Token、localStorage、sessionStorage、密码或正文。

## export_report schema

```json
{
  "started_at": "...",
  "finished_at": "...",
  "scan": {"folders": 2, "documents": 1, "unknown": 0},
  "export": {"processed": 1, "success": 1, "failure": 0, "retried": 0},
  "failures": []
}
```

失败项只包含文档 id、标题、文件夹层级、错误类型和尝试次数，不包含正文。验证码/访问限制不会重试；临时导航、DOM 或正文读取错误最多自动重试一次。

## 项目结构

```text
mubudownload/
├─ mubu_exporter.py                 # 根启动兼容入口和旧测试接缝
├─ mubunoteexport/
│  ├─ app.py                         # 桌面启动入口
│  ├─ common.py                      # 共享安全工具和错误类型
│  ├─ models.py                      # Manifest/路径/报告模型入口
│  ├─ errors.py                       # 错误类型兼容入口
│  ├─ browser/
│  │  ├─ controller.py
│  │  ├─ runtime.py                   # Playwright 可选导入
│  │  ├─ document_list_adapter.py
│  │  ├─ folder_navigator.py
│  │  ├─ library_scanner.py
│  │  └─ note_reader.py
│  ├─ export/
│  │  ├─ filesystem.py
│  │  ├─ markdown.py
│  │  └─ runner.py
│  └─ ui/main_window.py
├─ tests/
├─ start.bat
├─ requirements.txt
└─ MUBUNOTEEXPORT_BATCH_V2_PLAN.md
```

`mubunoteexport/` 提供按职责导入的稳定入口；根目录 `mubu_exporter.py` 只保留启动兼容入口、旧测试接缝和历史类型。生产批量流程只有 `BrowserController → LibraryScanner → ExportRunner` 一套。旧 `MubuListReader`、`DiscoveryEngine` 和 `BatchTraversal` 仅保留给历史兼容测试，不再由 `BrowserController._run_batch` 调用，也不参与真实批量导出。

## 安全边界

- 只读取用户手动登录后页面中的可见 DOM、链接、标题、主题文本和图片 URL。
- 不读取、导出或显示密码、Cookie、Token、localStorage、sessionStorage。
- 不创建 API Token，不调用幕布未公开 API，不上传笔记内容。
- 不修改、移动或删除幕布内容，也不删除已有本地导出目录。
- 遇到验证码、访问限制或无法识别的入口不绕过；记录错误并继续其他条目。
- 日志位置为 `logs/mubu_exporter.log`，只写状态、入口名称、错误类型和本地路径，不写正文。

## 测试

在项目目录执行：

```powershell
python -m unittest discover -s tests -v
python -m py_compile mubu_exporter.py
python -m compileall mubunoteexport tests
```

当前基线结果：`41 tests OK`、主入口 `py_compile` 通过、职责化包和测试目录 `compileall` 通过。测试使用本地模拟 DOM，不会读取真实账号；真正批量导出仍需用户在界面中点击确认。真实幕布页面的 DOM 选择器、虚拟列表渲染节奏和登录限制可能变化，首次使用建议先做单篇测试，并检查生成的 `manifest.json` 与 `export_report.json`。

## 真实幕布人工验收清单

本地回归不会登录或批量读取真实账号，首次使用请由用户手动确认：

- 先用一个小文件夹核对“人工可见笔记数 = manifest.document_count”。
- 再核对“manifest.document_count = processed = success + failure”。
- 抽查 2～3 层目录、很多笔记、长笔记、同名目录/笔记的本地路径。
- 人工点击停止后，确认已有 Markdown、`manifest.json` 和 `export_report.json` 都保留。
- 若页面出现验证码、访问限制或选择器变化，确认错误已记录且没有绕过验证。

## 明确不包含

Obsidian Vault 同步、增量同步、云端服务、数据库、自动登录、API Token 管理、图片下载、复杂富文本转换，以及任何自动修改/删除幕布内容的功能均不在本 MVP 范围内。
