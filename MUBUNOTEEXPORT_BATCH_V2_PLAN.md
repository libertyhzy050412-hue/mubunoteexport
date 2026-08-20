# MubuNoteExport 批量导出第二代改造方案

> 适用仓库：`libertyhzy050412-hue/mubunoteexport`
> 当前默认分支：`codex/project-mvp-summary`
> 目标：在保留现有单篇导出能力、安全边界与桌面 UI 的基础上，重构批量导出核心，使其能够稳定扫描幕布 SPA / 虚拟列表，并严格按照幕布原始文件夹层级在本地分类保存 Markdown 文件。

---

## 1. 项目现状与本次改造目标

当前项目已经具备以下能力：

- Python + Tkinter 桌面界面。
- Playwright 启动可见 Chromium。
- 用户手动登录幕布。
- 检测登录后的 `/app` 页面。
- 单篇笔记读取并转换为 Markdown。
- Markdown 中保留标题、主题层级、图片 URL。
- Windows 文件名清洗。
- 同名文件不覆盖。
- 每次任务创建独立时间戳导出目录。
- 当前批量遍历已经从简单递归改为 `FolderWorkItem + folder_chain` 的队列方式。
- 能避免部分 `/app` SPA 状态导致的无限递归。
- 已存在批量遍历、DOM 读取、页面选择、Markdown 输出等测试。

但当前批量导出仍然存在结构性风险：

1. 幕布目录可能使用虚拟列表，当前直接滚到底部可能漏掉中间大量条目。
2. 当前 `ENTRY_SELECTOR` 范围过宽，容易误识别菜单、导航、弹窗等非文档项。
3. 幕布不同文件夹可能共用同一个 `/app` URL，URL 无法作为目录状态标识。
4. 目录点击后主要依赖固定等待时间，没有验证页面是否真的切换到新目录。
5. 同名文件夹可能因为 fallback identity 过弱而碰撞。
6. 当前“扫描目录”和“导出正文”混在同一次遍历中，出现问题时很难判断是扫描错误还是导出错误。
7. 当前批量流程缺少 manifest、扫描统计、失败重试和完整性报告。
8. 长笔记本身也可能使用虚拟化节点，当前只读取当前 DOM，存在漏正文风险。
9. 批量导出必须严格按照幕布中的原始文件夹层级保存到本地，不能把全部笔记堆在同一个目录。

本次改造目标不是继续修补单个 selector，而是建立稳定的第二代批量导出架构。

---

# 2. 总体设计原则

## 2.1 保留现有能力

以下能力必须继续保留：

- 手动登录。
- 不读取密码。
- 不读取 Cookie。
- 不读取 Token。
- 不读取 localStorage / sessionStorage。
- 不调用幕布未公开 API。
- 不修改、删除、移动幕布内容。
- 单篇导出继续可独立使用。
- Markdown 输出格式继续兼容当前版本。
- 旧导出目录不删除、不覆盖。
- 遇到单篇失败时继续其他条目。
- 用户可停止任务，已写文件保留。

---

## 2.2 批量导出改成三阶段

第二代批量流程统一改为：

```text
Phase 1：扫描目录结构
        ↓
生成内存 Manifest
        ↓
验证扫描结果
        ↓
Phase 2：按 Manifest 导出正文
        ↓
Phase 3：生成报告 + 失败重试
```

禁止继续使用：

```text
进入目录
→ 发现一个笔记
→ 马上打开
→ 马上导出
→ 返回目录
→ 继续扫描
```

新的设计必须把：

- “发现有哪些笔记”
- “笔记在哪里”
- “导出笔记正文”

彻底分开。

---

# 3. 最终用户侧工作流

用户点击“开始批量导出”后：

```text
1. 检查登录状态
2. 定位“我的文档”
3. 扫描全部文件夹和笔记
4. 显示扫描统计
5. 自动开始导出（MVP 可不增加第二次确认）
6. 按文件夹层级创建本地目录
7. 逐篇写入 Markdown
8. 失败项记录
9. 对可重试错误自动重试一次
10. 生成 export_report.json
11. UI 显示成功 / 失败 / 扫描数量
```

示例：

幕布：

```text
我的文档
├─ Unity入门
│  ├─ Unity界面基础
│  │  ├─ Scene场景
│  │  └─ Hierarchy
│  └─ Unity工作原理
│     └─ 脚本基本规则
├─ 音乐
│  ├─ 乐理
│  └─ 专辑记录
└─ 算法
   └─ 动态规划
```

本地必须输出：

```text
mubu_export_YYYYMMDD_HHMMSS/
├─ Unity入门/
│  ├─ Unity界面基础/
│  │  ├─ Scene场景.md
│  │  └─ Hierarchy.md
│  └─ Unity工作原理/
│     └─ 脚本基本规则.md
├─ 音乐/
│  ├─ 乐理.md
│  └─ 专辑记录.md
├─ 算法/
│  └─ 动态规划.md
├─ manifest.json
└─ export_report.json
```

这一点属于硬性验收要求。

---

# 4. 第二代核心数据结构

建议新增或重构以下数据结构。

## 4.1 EntryLocator

用于稳定重新定位某一个目录或笔记。

```python
@dataclass(frozen=True)
class EntryLocator:
    name: str
    kind: str

    href: Optional[str] = None
    data_id: Optional[str] = None
    data_attr: Optional[str] = None

    occurrence: int = 0
    row_index: Optional[int] = None

    class_name: str = ""
```

说明：

- `href` 优先级最高。
- 其次使用 `data_attr + data_id`。
- 如果两者都不存在：
  - 使用 `name + kind + occurrence`。
- `row_index` 只能作为辅助，不作为唯一 identity。

必须支持同一目录出现：

```text
学习
学习
```

两个同名文件夹。

---

## 4.2 FolderPath

使用完整点击链表示目录位置。

```python
@dataclass(frozen=True)
class FolderPath:
    parts: Tuple[str, ...]
    locators: Tuple[EntryLocator, ...]
```

例如：

```text
我的文档
└─ Unity入门
   └─ Unity界面基础
```

表示为：

```python
parts = (
    "Unity入门",
    "Unity界面基础",
)

locators = (
    EntryLocator(...Unity入门...),
    EntryLocator(...Unity界面基础...),
)
```

---

## 4.3 FolderSnapshot

表示某一时刻目录真正的 UI 状态。

```python
@dataclass
class FolderSnapshot:
    path: FolderPath
    entries: List["ScannedEntry"]
    fingerprint: str
```

`fingerprint` 不使用 URL 计算。

建议根据当前目录所有可见/累计 entry 的稳定 identity 排序后 hash：

```python
SHA256(
    "\n".join(sorted(entry.identity for entry in entries))
)
```

用途：

- 判断点击目录前后状态是否发生变化。
- 检测 SPA 点击没有生效。
- 防止重复目录状态。
- 帮助调试。

---

## 4.4 ScannedEntry

```python
@dataclass
class ScannedEntry:
    name: str
    kind: str
    locator: EntryLocator
    identity: str
```

`kind`：

```text
folder
document
unknown
```

---

## 4.5 ManifestDocument

```python
@dataclass
class ManifestDocument:
    id: str
    title: str
    folder_parts: Tuple[str, ...]
    folder_path: FolderPath

    locator: EntryLocator
    href: Optional[str]

    status: str = "pending"
```

其中 `folder_parts` 用于本地目录创建。

例如：

```python
folder_parts = (
    "Unity入门",
    "Unity界面基础",
)
```

导出路径：

```text
<run_dir>/Unity入门/Unity界面基础/Scene场景.md
```

---

## 4.6 ExportManifest

```python
@dataclass
class ExportManifest:
    documents: List[ManifestDocument]
    folder_count: int
    document_count: int
    unknown_count: int
```

扫描完成后：

- 内存中持有。
- 同时写出 `manifest.json`。

---

# 5. 模块职责划分

建议逐步把当前单文件拆成如下结构。

第一阶段可以先在 `mubu_exporter.py` 内创建类，不强制马上拆文件。

等测试通过后再拆。

最终结构建议：

```text
mubunoteexport/
├─ app.py
├─ models.py
├─ browser/
│  ├─ controller.py
│  ├─ document_list_adapter.py
│  ├─ folder_navigator.py
│  ├─ library_scanner.py
│  └─ note_reader.py
├─ export/
│  ├─ markdown.py
│  ├─ filesystem.py
│  └─ runner.py
└─ ui/
   └─ main_window.py
```

---

# 6. DocumentListAdapter：只负责读取当前目录

新增：

```python
class DocumentListAdapter:
```

职责：

```text
当前页面
→ 找到真正的“文档列表滚动容器”
→ 逐屏滚动
→ 采集所有 Row
→ 去重
→ 分类 folder / document
→ 返回当前目录完整 entries
```

禁止它：

- 打开笔记正文。
- 写 Markdown。
- 修改目录状态。
- 创建本地文件。

---

# 7. 第一优先级：正确处理虚拟列表

当前“直接把 scrollTop 设为 scrollHeight”的方式必须废弃。

改成逐屏扫描。

## 7.1 找滚动容器

新增：

```python
find_scroll_container()
```

候选原则：

优先从文档列表主体附近寻找：

```text
main
[role="main"]
文档列表容器
拥有 overflow-y: auto / scroll
scrollHeight > clientHeight
```

不要扫描整个页面所有 scrollable element 后全部滚动。

如果检测不到独立容器：

```text
fallback = document.scrollingElement
```

---

## 7.2 逐屏滚动算法

伪代码：

```python
seen = {}

scroll_top = 0
stable_rounds = 0

while True:
    rows = read_current_rows()

    for row in rows:
        add_or_update(seen, row)

    state = read_scroll_state()

    if state.at_bottom:
        if no_new_entries:
            stable_rounds += 1
        else:
            stable_rounds = 0

        if stable_rounds >= 3:
            break

    step = max(
        200,
        int(state.client_height * 0.65)
    )

    new_top = min(
        state.scroll_top + step,
        state.scroll_height - state.client_height
    )

    set_scroll_top(new_top)

    wait_until_dom_stable()
```

重点：

不能：

```python
scrollTop = scrollHeight
```

必须逐屏。

建议重叠 25%～40%，降低虚拟列表漏项概率。

---

## 7.3 动态加载稳定等待

不要固定：

```python
wait_for_timeout(250)
```

作为唯一等待。

实现：

```python
wait_for_list_stable()
```

逻辑：

每 150ms 读取：

```text
scrollHeight
当前 DOM row 数
当前 row identity hash
```

连续两次/三次相同，或者达到最大 2 秒，认为稳定。

仍保留总 timeout。

---

# 8. 缩小 DOM 识别范围

当前全页面：

```text
[class*="item"]
li
[role=listitem]
...
```

必须逐步收缩。

新流程：

```text
DocumentListContainer
        ↓
Row elements
        ↓
Row 内提取：
name
href
data-id
data-type
class
icon
aria
```

不允许再默认从整个 `body` 采集所有疑似 item。

---

## 8.1 Row 分类优先级

分类规则：

### folder

满足任一强特征：

```text
data-type 明确为 folder
data-folder-id
class / testid 明确 folder
href path 明确 folder
```

### document

满足任一强特征：

```text
data-document-id
data-type 明确 document
href 明确 /doc/ 或 /document/
class / testid 明确 document
```

### unknown

只有名字、clickable、draggable 等弱信息。

unknown 不要直接猜。

后续由 `FolderNavigator.inspect_unknown()` 处理。

---

# 9. FolderNavigator：所有目录操作必须集中到一个类

新增：

```python
class FolderNavigator:
```

职责：

```text
goto_root()
replay_path()
click_entry()
capture_snapshot()
verify_navigation()
```

---

## 9.1 goto_root()

必须能够稳定回到“我的文档”根目录。

流程建议：

```text
如果当前存在“我的文档”导航按钮
→ 点击

否则
→ 导航到 root_url
→ 确认 DocumentListAdapter 能识别列表
```

---

## 9.2 replay_path()

每次处理任何非根目录：

```text
goto_root()

for locator in path.locators:
    当前层重新 scan 当前可见/完整 entries
    根据 locator 找对应 entry
    记录 before snapshot
    click
    wait for state change
    记录 after snapshot
```

不保留旧 Playwright Locator。

任何 Locator 必须重新在当前 DOM 中查找。

---

# 10. 导航验证：禁止“click + 固定 sleep = 成功”

点击文件夹前：

```python
before = capture_snapshot()
```

点击：

```python
click_entry()
```

然后等待：

```python
after = wait_for_snapshot_change(before)
```

成功条件优先级：

1. breadcrumb / 标题明确变化。
2. 列表 fingerprint 变化。
3. 出现不同的目录 rows。

如果超时仍然：

```text
after.fingerprint == before.fingerprint
```

则认为：

```text
NavigationStateUnchangedError
```

而不是继续递归。

这可以从根本上避免“最后一个子文件夹不断嵌套”的 bug。

---

# 11. 循环检测改成“目录状态检测”

当前逻辑不能仅靠：

```python
previous.identity == current.identity
```

新逻辑：

维护：

```python
seen_folder_states: set[str]
```

key 建议：

```text
folder path locator chain
+
snapshot fingerprint
```

如果同一点击路径 / 同一状态重复出现：

```text
检测为循环或导航无效
记录错误
跳过
```

允许合法结构：

```text
学习/
└─ 学习/
```

只要实际 snapshot 不同，就不能误判成循环。

---

# 12. LibraryScanner：只扫描，不导出

新增：

```python
class LibraryScanner:
```

输入：

```text
root_url
```

输出：

```python
ExportManifest
```

采用队列 BFS。

伪代码：

```python
pending = [root_path]

while pending:
    folder_path = pending.pop(0)

    navigator.replay_path(folder_path)

    snapshot = list_adapter.scan_current_folder()

    for entry in snapshot.entries:
        if entry.kind == "folder":
            pending.append(
                folder_path.child(entry)
            )

        elif entry.kind == "document":
            manifest.add_document(
                document_from_entry(...)
            )

        else:
            inspect unknown
```

扫描阶段禁止打开正文并写文件。

---

# 13. unknown entry 处理

对于 `kind == unknown`：

先在当前目录保存 snapshot。

点击 unknown。

然后判断：

## 情况 A：进入文档编辑器

检测：

```text
document route
或 editor DOM 出现
```

记录为 document。

立即回到目录状态，不读取正文。

## 情况 B：出现新的目录列表状态

记录为 folder。

## 情况 C：没有变化

记录为 unknown failure。

必须把 unknown 数量写入 manifest/report。

---

# 14. Manifest 必须落盘

扫描结束后写：

```text
manifest.json
```

示例：

```json
{
  "folder_count": 47,
  "document_count": 382,
  "unknown_count": 2,
  "documents": [
    {
      "id": "...",
      "title": "Scene场景",
      "folder_parts": [
        "Unity入门",
        "Unity界面基础"
      ],
      "href": "https://mubu.com/...",
      "locator": {
        "name": "Scene场景",
        "kind": "document",
        "data_id": "...",
        "occurrence": 0
      }
    }
  ]
}
```

不要记录：

- 正文。
- Cookie。
- Token。
- 浏览器存储。

---

# 15. Phase 2：ExportRunner

新增：

```python
class ExportRunner:
```

输入：

```python
ExportManifest
```

---

## 15.1 有 href 的笔记

优先使用独立 note page：

```text
列表页
=
只负责目录 / SPA

note_page
=
只负责笔记正文
```

继续复用现有设计。

流程：

```text
note_page.goto(href)
→ wait_for_editor
→ NoteReader
→ MarkdownExporter.write_note(
      note,
      document.folder_parts
  )
```

---

## 15.2 没有 href 的笔记

流程：

```text
navigator.replay_path(document.folder_path)
↓
重新扫描当前目录
↓
根据 document.locator 定位该笔记
↓
点击
↓
等待 editor
↓
读取
↓
写文件
```

导出完成以后不依赖当前页面继续扫描，因为扫描阶段已经结束。

---

# 16. 本地文件夹分类规则

这是本次改造最重要的硬要求之一。

## 16.1 必须严格使用 Manifest 的 folder_parts

```python
exporter.write_note(
    note,
    document.folder_parts,
)
```

禁止：

```python
exporter.write_note(
    note,
    tuple(),
)
```

用于批量任务。

---

## 16.2 文件夹名称处理

继续使用：

```python
safe_component()
```

规则：

- Windows 非法字符替换。
- 保留可读名称。
- 处理 CON / PRN / AUX 等保留名称。
- 限制单组件长度。

---

## 16.3 同名文件夹

需要稳定映射：

```text
原始 folder identity
→ 本地实际 folder component
```

不要只以原始字符串映射。

当前：

```python
_directory_names[parent][original]
```

可能需要增强。

建议：

```python
_directory_names[parent][folder_stable_id]
```

其中：

```text
folder_stable_id
=
完整 path locator identity
```

于是同一目录：

```text
学习
学习
```

本地可自动生成：

```text
学习/
学习 (2)/
```

且每篇笔记进入正确的那个目录。

---

# 17. NoteReader：处理长笔记虚拟化

当前普通正文读取继续保留。

但新增：

```python
read_virtualized_outline()
```

思路与目录列表一致：

```text
找到 editor scroll container
↓
从顶部开始
↓
逐屏读取 node
↓
使用 data-node-id 去重
↓
滚到底
```

优先 identity：

```text
data-node-id
data-id
```

fallback：

```text
level + text + image urls
```

---

## 17.1 不要强制立即重写全部正文逻辑

实施顺序：

第一阶段：

继续使用现有 `read_current_note()`。

第二阶段：

增加：

```python
try_read_virtualized_outline()
```

若检测到 editor：

```text
scrollHeight > clientHeight * 1.5
```

则使用虚拟化扫描。

否则走旧路径。

---

# 18. 图片处理

本阶段不下载图片。

但建议读取：

```text
src
data-src
currentSrc
srcset
```

最终优先：

```text
currentSrc
src
data-src
```

对于相对 URL：

```python
urljoin(page.url, image_url)
```

继续只写 Markdown URL。

---

# 19. 验证码 / 限制判断优化

当前不能继续只通过整个 body 出现：

```text
验证码
captcha
```

就直接判定页面被限制。

否则普通笔记正文包含这些词会误报。

新逻辑：

优先检测：

```text
明显验证 overlay
验证 iframe
captcha DOM
验证页面 title
安全验证专用容器
```

全文关键词仅作为弱信号。

必须至少：

```text
验证关键词
+
验证 UI / 特定页面结构
```

才抛：

```python
PageBlockedError
```

---

# 20. 重试机制

批量导出结束后：

```text
失败项
→ 自动重试一次
```

仅对可重试错误：

```text
PlaywrightTimeoutError
NavigationStateUnchangedError
NoteExtractionError
temporary DOM missing
```

不重试：

```text
用户停止
PageBlockedError
确认无法识别入口
```

重试必须重新：

```text
导航
重新定位
重新读取
```

不能继续复用失败时的 DOM 状态。

---

# 21. export_report.json

最终导出目录写：

```text
export_report.json
```

建议格式：

```json
{
  "started_at": "...",
  "finished_at": "...",

  "scan": {
    "folders": 47,
    "documents": 382,
    "unknown": 2
  },

  "export": {
    "processed": 382,
    "success": 379,
    "failure": 3,
    "retried": 2
  },

  "failures": [
    {
      "title": "PBR",
      "folder_parts": [
        "Unity",
        "Shader"
      ],
      "error_type": "NoteExtractionError"
    }
  ]
}
```

日志与报告都禁止写正文。

---

# 22. UI 改造

UI 不需要大改。

增加扫描阶段状态：

```text
正在扫描目录：Unity/基础
```

扫描结束：

```text
扫描完成：
文件夹 47
笔记 382
未知入口 2
```

导出阶段：

```text
正在导出 152 / 382
成功 149
失败 3
```

最终：

```text
批量导出完成
成功 379
失败 3
```

如果失败：

增加：

```text
重试失败项
```

按钮可以在后续版本做。

本阶段自动重试一次即可。

---

# 23. BrowserController 调整

当前：

```python
_run_batch()
```

改成：

```python
def _run_batch(base: Path):
    page = select_logged_in_page()

    output_dir = make_run_directory(base)

    scanner = LibraryScanner(...)
    manifest = scanner.scan(...)

    write_manifest(output_dir, manifest)

    runner = ExportRunner(...)
    result = runner.run(manifest)

    write_report(output_dir, result)
```

`BrowserController` 本身不要再直接维护复杂目录遍历。

---

# 24. 建议新增异常类型

```python
class ListContainerNotFoundError(MubuExporterError):
    pass

class NavigationStateUnchangedError(MubuExporterError):
    pass

class EntryNotFoundError(MubuExporterError):
    pass

class ManifestValidationError(MubuExporterError):
    pass
```

---

# 25. Manifest 校验

正式导出前执行：

```python
validate_manifest()
```

检查：

- document title 非空。
- folder_parts 合法。
- document locator 存在。
- href 或 locator 至少一种可定位方式存在。
- document ID 不重复。
- 不存在超过 MAX_FOLDER_DEPTH 的路径。
- manifest.document_count 与 documents 长度一致。

失败时禁止继续导出。

---

# 26. 测试计划

必须新增并保留以下测试。

---

## Test 1：普通多级目录

模拟：

```text
/app
├ A
│ ├ A1
│ │ └ note1
│ └ note2
└ B
   └ note3
```

验收：

```text
A/A1/note1.md
A/note2.md
B/note3.md
```

全部存在。

---

## Test 2：SPA 同 URL 多层目录

所有目录：

```text
/app
```

URL 永远不变。

但点击后 DOM 列表改变。

验收：

- 正确识别不同目录状态。
- 不依赖 URL 判断。
- 正确输出层级。

---

## Test 3：最后一个子文件夹重复自己

保留现有回归场景。

验收：

- 不无限循环。
- 后续顶层文件夹仍然扫描。
- 不创建错误无限嵌套目录。

---

## Test 4：合法同名目录

```text
root
├ 学习
│ └ note1
└ 学习
   └ note2
```

验收：

```text
学习/note1.md
学习 (2)/note2.md
```

不能把两个目录合并。

---

## Test 5：嵌套同名目录

```text
学习
└ 学习
   └ note
```

验收：

```text
学习/学习/note.md
```

不能误判循环。

---

## Test 6：虚拟列表

模拟 500 条文档。

DOM 同时只渲染约 30 条。

只有滚动过程中才能看到中间条目。

验收：

```text
manifest.document_count == 500
```

不能只有顶部 + 底部。

---

## Test 7：文档列表内存在菜单 item

模拟：

```text
侧边栏菜单
用户菜单
文档列表
```

验收：

Manifest 只能出现真实 folder/document。

---

## Test 8：点击后状态没有改变

文件夹 entry 点击后 DOM 不变化。

验收：

```python
NavigationStateUnchangedError
```

并跳过，不递归。

---

## Test 9：有 href 的笔记

验收：

- 使用独立 note page。
- 列表页状态不受污染。
- folder_parts 正确保留。

---

## Test 10：无 href 的笔记

验收：

- replay folder path。
- 正确点击对应行。
- 导出到正确目录。

---

## Test 11：同名笔记

同一个目录：

```text
笔记
笔记
```

验收：

```text
笔记.md
笔记 (2).md
```

---

## Test 12：长笔记虚拟化

模拟 1000 个 outline node。

DOM 每次只显示 50。

验收：

Markdown 最终包含全部节点。

---

## Test 13：验证码正文误报

普通笔记正文：

```text
网站验证码实现
captcha
安全验证
```

验收：

不能抛 `PageBlockedError`。

---

## Test 14：停止任务

扫描 / 导出阶段触发 stop。

验收：

- 程序正常停止。
- 已写文件保留。
- report 标记 stopped。
- 不损坏 manifest。

---

# 27. 测试执行要求

每一个实施阶段结束后必须运行：

```powershell
python -m unittest discover -s tests -v
python -m py_compile mubu_exporter.py
```

如果完成模块拆分：

```powershell
python -m compileall mubunoteexport tests
```

所有旧测试必须继续通过。

---

# 28. 实施顺序

Codex 必须严格按照下面顺序完成。

---

## Step 1：保护当前行为

先阅读：

```text
README.md
mubu_exporter.py
tests/*
```

运行现有测试。

记录当前测试结果。

不要直接开始大规模重构。

---

## Step 2：新增数据结构

实现：

```text
EntryLocator
FolderPath
FolderSnapshot
ScannedEntry
ManifestDocument
ExportManifest
```

为数据结构补纯函数测试。

此步骤不改现有批量流程。

---

## Step 3：实现 DocumentListAdapter

先在测试页面完成：

- 找 list container。
- 逐屏滚动。
- row 收集。
- 去重。
- classification。
- virtual list 测试。

此步骤是最高优先级。

---

## Step 4：实现 FolderNavigator

实现：

```text
goto_root
capture_snapshot
replay_path
verify_navigation
```

增加：

- SPA 同 URL。
- 点击无变化。
- 合法同名文件夹。
- 嵌套同名文件夹。

测试。

---

## Step 5：实现 LibraryScanner

只生成 Manifest。

不要导出正文。

验收：

```text
文件夹层级正确
document folder_parts 正确
数量正确
```

---

## Step 6：manifest.json

实现序列化。

确认：

- UTF-8。
- 中文正常。
- 不包含正文和隐私数据。

---

## Step 7：实现 ExportRunner

把当前批量正文导出迁移到 Manifest 驱动。

重点：

```python
MarkdownExporter.write_note(
    note,
    document.folder_parts,
)
```

确保目录分类正确。

---

## Step 8：失败重试 + report

实现：

```text
retry once
export_report.json
```

---

## Step 9：长笔记虚拟化

在前面稳定后再做。

不要和目录虚拟列表同时大范围重写。

---

## Step 10：优化 PageBlocked 检测

降低正文关键词误判。

---

## Step 11：清理旧批量逻辑

新方案测试完整后：

删除或停止使用旧：

```text
DiscoveryEngine._discover_folder
旧 BatchTraversal 目录扫描逻辑
```

不能保留两套可运行批量遍历流程。

---

## Step 12：按职责拆文件

最后才拆。

不要为了代码漂亮影响前面的功能验证。

---

# 29. 每一步 Codex 的工作纪律

Codex 每完成一个 Step：

1. 总结修改文件。
2. 说明核心改动。
3. 运行对应测试。
4. 报告测试结果。
5. 检查 git diff。
6. 确认没有修改无关功能。
7. 再进入下一 Step。

不要一次性重写整个项目。

---

# 30. 明确禁止事项

本次改造禁止：

- 使用幕布未公开 API。
- 读取 Cookie。
- 导出 Cookie。
- 读取 Token。
- 自动获取登录凭证。
- 绕过验证码。
- 自动对幕布执行编辑、删除、移动。
- 删除用户旧导出目录。
- 用固定 sleep 替代全部状态验证。
- 只依赖 URL 判断当前目录。
- 批量导出时把全部 Markdown 写在根目录。
- 因为同名文件夹而合并两个真实目录。
- 在没有新测试保护的情况下删除旧逻辑。

---

# 31. 完成标准

第二代批量导出只有同时满足以下条件，才算完成。

## 扫描

- 能扫描普通目录。
- 能扫描多级目录。
- 能处理同 `/app` SPA 状态。
- 能处理虚拟列表。
- 不会因为最后一个目录重复显示而无限递归。
- 合法同名目录不误判。
- 能统计文件夹 / 笔记 / unknown 数量。

## 导出

- 每一篇笔记按照幕布文件夹层级保存。
- 文件名合法。
- 同名笔记不覆盖。
- 同名文件夹不错误合并。
- 一篇失败不会阻断全部导出。
- 可重试错误至少自动重试一次。

## 文件

每次批量输出至少包含：

```text
mubu_export_.../
├─ <原始文件夹层级>/
├─ manifest.json
└─ export_report.json
```

## 稳定性

- 用户停止后已有文件保留。
- 不覆盖旧任务目录。
- 不写正文到日志。
- 不读取幕布隐私存储。
- 所有旧测试 + 新测试通过。

---

# 32. 最终验收建议

完成代码后不要直接认为“测试绿了 = 完成”。

需要真实幕布账号手工验收。

选择以下数据：

1. 一个只有 2～3 篇笔记的小文件夹。
2. 一个有 2～3 层子目录的目录。
3. 一个笔记很多的目录。
4. 一个非常长的笔记。
5. 含同名目录 / 同名笔记的场景（若账号中存在）。

记录：

```text
幕布人工可见笔记数
Manifest 扫描数
实际导出成功数
失败数
```

理想：

```text
人工数量 == Manifest 数量
Manifest 数量 == processed
processed == success + failure
```

并人工抽查本地目录：

```text
幕布层级 == 本地层级
```

---

# 33. 推荐最终架构图

```text
Tkinter UI
    │
    ▼
BrowserController
    │
    ├──────────────┐
    ▼              ▼
LibraryScanner   ExportRunner
    │              │
    ▼              ▼
FolderNavigator  NoteReader
    │              │
    ▼              ▼
DocumentList     MarkdownExporter
Adapter             │
    │                ▼
    ▼             Local folders
ExportManifest      │
    │                ├─ folder hierarchy
    └─ manifest.json └─ export_report.json
```

---

# 34. 本轮最重要的技术判断

不要继续把现有 bug 理解为：

> “某一个文件夹 selector 不对。”

真正的问题是：

> 幕布是 SPA + 可能存在虚拟化列表，URL 和当前 DOM 都不能直接等价于稳定目录状态。

因此第二代批量导出的核心必须围绕：

```text
完整点击路径
+
稳定 EntryLocator
+
FolderSnapshot
+
逐屏虚拟列表扫描
+
Manifest
```

建立。

完成这套架构后，再发生 DOM 变化时，问题通常会局限在：

```text
DocumentListAdapter
或
NoteReader
```

而不需要重新修改整个批量流程。

---

# 35. Codex 最终交付内容

完成后 Codex 应提供：

1. 改造后的源码。
2. 所有新增/更新测试。
3. 更新后的 README。
4. `manifest.json` schema 说明。
5. `export_report.json` schema 说明。
6. 测试结果。
7. 仍需真实幕布账号验证的项目清单。
8. 简短说明旧 BatchTraversal / DiscoveryEngine 哪些逻辑已删除或废弃。
9. 明确确认批量导出现在按原始文件夹层级保存。
