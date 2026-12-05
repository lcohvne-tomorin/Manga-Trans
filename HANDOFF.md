# Manga-Trans Agent Handoff

> **基线版本**：`v1.23.0`（HEAD commit `0679ec0`）｜ **单测基线**：145 项 `unittest` 全部通过  
> **规则文件**：先读 [AGENTS.md](AGENTS.md) 与 [CHANGELOG.md](CHANGELOG.md)，所有涉及代码 / 配置 / 功能文档的改动都必须按规则同步版本号与推送 `origin main`。

---

## 1. 项目概览

**Manga-Trans** 是一个面向 Windows 桌面的本地漫画全自动翻译工作台：  
**选择图片目录 → 本地气泡检测（OpenCV）→ 本地 OCR（日文 `manga-ocr` / 英文 `RapidOCR`）→ OpenAI 兼容接口翻译（含整话术语表）→ 本地擦除与中文嵌字（横/竖排 + 标点排版）→ Web 工作台逐页/逐框精修**。

- **技术栈**：Python 3（`.venv`）、FastAPI + Uvicorn、pywebview（Edge WebView2 桌面外壳，失败自动回退浏览器）、原生 HTML/CSS/JS（**无前端构建工具**）、OpenCV / NumPy / Pillow / PyYAML / `manga-ocr` / `rapidocr-onnxruntime`。
- **关键启动入口**：
  - `start.bat` / [desktop.py](desktop.py)：默认桌面模式，拉起后台 FastAPI 服务并嵌入 WebView2 窗口；已有兼容实例时复用端口，退出时调用刷盘/停服并最多等待 30s。
  - `start-browser.bat` / [run.py](run.py) / `python desktop.py --browser`：浏览器模式入口（默认 `127.0.0.1:7863`，端口占用时向后探测 20 个端口）。

---

## 2. 目录与核心模块速查

| 路径 | 职责 |
|---|---|
| [manga_trans/\_\_init\_\_.py](manga_trans/__init__.py) | `__version__` 唯一真值（当前 `"1.23.0"`），前端页面与 `/api/health` 读取此处 |
| [manga_trans/models.py](manga_trans/models.py) | 数据结构 `TextBox`、`PageDoc`、`SchemaVersionError`（`schema_version` 校验） |
| [manga_trans/config.py](manga_trans/config.py) | 配置加载（`data/config.json` > 环境变量 > `DEFAULTS`）、`DETECT_TUNABLES`、Windows DPAPI 加密 Key、`path_lock()`、`atomic_write_text()`、`read_text_safe()`、字体发现与缓存 |
| [manga_trans/store.py](manga_trans/store.py) | 目录扫描、`PageDoc` 与术语表读写、拟声词黑名单 `is_sfx()`、成图内存缓冲 `_OUT_CACHE` 与后台定时刷盘（`AUTO_FLUSH_INTERVAL` / `MAX_PENDING_BYTES` / `flush_pending_outputs()`） |
| [manga_trans/detect.py](manga_trans/detect.py) | 气泡与建议框检测、多边形/圆度/笔画连通域过滤、调参追踪 `trace` |
| [manga_trans/ocr.py](manga_trans/ocr.py) | 日文 `MangaOcrEngine`（优先 `data/models/manga-ocr-base`）与英文 `RapidOcrEngine`、`recognize_block` / `recognize_many`、引擎状态管理与失败重试 |
| [manga_trans/translate.py](manga_trans/translate.py) | OpenAI 兼容翻译客户端、整话术语表提取与过滤、`raw_decode` JSON 解析、上下文附带 |
| [manga_trans/render.py](manga_trans/render.py) | 擦除（OpenCV `meanStdDev`/`calcHist` + 局部 `inpaint` / 羽化平涂）、`text_area` 最大内接矩形、`layout()` 二分字号与竖排标点处理、线程本地 FreeType 字体缓存、`render_page_image()` |
| [manga_trans/pipeline.py](manga_trans/pipeline.py) | `detect_only()`、`ocr_and_save()`、`translate_docs()`、`render_doc()`（含 2 页源图缓存与 1 槽擦除底图缓存） |
| [manga_trans/winpicker.py](manga_trans/winpicker.py) | Windows 原生文件夹选择弹窗，无桌面会话时退回页面内浏览 |
| [manga_trans/web/app.py](manga_trans/web/app.py) | FastAPI 路由、`/api/job` 后台线程与取消标志 `_STOP`、乐观锁（`updated_at` 409）、`/api/flush`、`/api/img`（优先读内存缓存）、`{{VERSION}}` 模板注入 |
| [manga_trans/web/static/](manga_trans/web/static/) | 原生前端 `index.html`、`style.css`、`app.js`（直接由 FastAPI 提供，无需打包编译） |
| [tests/test_core.py](tests/test_core.py) | 核心测试集（当前 145 项），覆盖检测、OCR、翻译、渲染、配置/SMB 写盘重试、内存缓冲刷盘、Web API、前端静态契约 |
| [tools/](tools/) | 辅助脚本：`make_sample.py`、`make_hard_sample.py`、`export_models.py`、`mock_openai.py` |

### 磁盘数据结构约定

- **输出根目录**：与源图目录同级的 `[中国翻译]<源目录名>/`。
  - `[中国翻译]<源目录名>/<页名>`：渲染结果图（无译文或跳过页会逐字节复制原图以保证整本不缺页）。
  - `[中国翻译]<源目录名>/.mangatrans/pages/<页名去扩展>.json`：单页 `PageDoc`（含框、多边形、原文、译文、样式、`updated_at`）。
  - `[中国翻译]<源目录名>/.mangatrans/glossary.json`：整话术语表（含 `manual` 标记）。
- **应用本地数据**：`data/config.json`、`data/sfx_blacklist.yaml`、`data/fonts/`、`data/models/`、`data/desktop.log`。

---

## 3. 近期演进脉络（v1.19.1 → v1.23.0）

| 版本 | 主题 | 关键实现 |
|---|---|---|
| `v1.19.1` | 全仓审阅加固 | 自动渲染清图时机修复；检测并行采用有界滑动窗口（`_detect_workers`）+ 串行 OCR；`saveDoc` 串行队列 + 后端 `updated_at` 409 乐观锁；日/英 `add_box`/`reocr` 分流；`inpaint` 局部裁剪 |
| `v1.19.2` | Windows/SMB 写盘加固 | 解决网络盘（如 `Y:\`）`os.replace` 偶发 `WinError 5`：引入 `path_lock()`、指数退避重试、`chmod`、最终直写回退与 `read_text_safe()`（PermissionError 不误隔离坏页） |
| `v1.19.3` | 渲染链路提速 | `pipeline.render_doc` 增加 2 页源图缓存与擦除底图缓存（跳过未改动轮廓的重复擦除）；`render.erase` 向量化/OpenCV；`text_area` `lru_cache`；`layout` 先试最大字号再二分；`BytesIO` 缓冲写盘；批量嵌字并行化 |
| `v1.20.0` | 成图内存缓冲 | `store._OUT_CACHE` 缓存交互精修产出的图片字节（256MB 软上限，超限先将最早脏条目落盘）；默认 300s 后台 `auto-flush`；`GET /api/img?kind=out` 内存直出；`Ctrl+S` / 切目录 / 批量重绘 / `POST /api/flush` / 退出生命周期立即刷盘 |
| `v1.21.0` / `v1.22.0` | 左栏右键局部批处理 | 右击 `#pagelist .pageitem` 弹出 `#pageContextMenu`，支持从当前页到末尾执行「识别 / 识别文字 / 翻译 / 重新渲染」，复用 `POST /api/run` 的 `pages` 切片 |
| `v1.23.0` | 工作台 UI 减负重构 | 划清「顶栏整本 / 画布条本页 / 右栏单框」三层职责；移除重复「重新渲染」按钮；「强制重扫」收进 `#runMenu`；低频单页操作与「自动渲染」收进「本页 ▾」（`#pageActionMenu`）；翻页移入底部 `#zoomHud`；支持左右栏折叠；「微调与擦除」默认收起并带蓝点指示 |

---

## 4. 必须遵守的架构不变量与避坑指南

### 4.1 运行环境与测试坑位
1. **Python 解释器**：务必使用仓库虚拟环境 **`.venv\Scripts\python.exe`**（系统默认 `python` 缺少 `numpy` 等依赖）。
2. **Windows 沙盒兼容性**：
   - Starlette `TestClient`（内部使用 `anyio` 本地回环 socketpair）在受限 Windows 沙盒下会**无限挂起**（通常卡在 `test_build_without_api_key_is_rejected`）。按环境规则先在沙盒试跑，若卡住需在沙盒外执行 `.venv\Scripts\python.exe -m unittest discover -s tests -v`。
   - `.git` 写入（创建 `.git/index.lock` / `.git/FETCH_HEAD`）与网络推送在沙盒中也会失败，需单条命令在沙盒外重试。
3. **无 Node.js**：环境未安装 `node`，前端修改不要依赖 `node --check`，改用 Python 做 UTF-8 解码与静态校验（参考 `test_workspace_ui_layout_hierarchy_and_wiring`）。

### 4.2 数据安全与文件 I/O 不变量
1. **SMB / macOS AppleDouble 约束**：`atomic_write_text()` 生成临时文件名禁止用 `._` 开头（历史踩坑：页面叫 `_P01.jpg` 时临时名 `._P01.json.tmp` 会被 SMB 拒收）；所有 JSON/文本写盘统一走 `atomic_write_text()`，读取走 `read_text_safe()`。
2. **内存成图与 JSON 分离**：**页面 JSON 永远实时写盘**，只有交互精修渲染的大图可走 `defer_disk=True` 暂存 `_OUT_CACHE`。`_flush_snapshot()` 仅在当前缓存条目的 `version == snap.version` 时清除 `dirty` 标志，防止刷盘期间用户再次重绘的新版本被误清 `dirty`。
3. **批量任务线程安全**：
   - OCR 引擎**非线程安全**，只能串行调用（允许在有界滑动窗口中并行做 OpenCV 气泡检测，再按页序串行 OCR）。
   - Pillow / FreeType `ImageFont` 在批量并行渲染中必须继续走线程本地字体缓存，不要跨线程共享可变 `ImageFont` 实例。
   - 批量任务运行期间（`JOB["running"] == True`），写操作接口（`/api/page/save|render|detect|addbox|translate|ocr|ocr-all`）必须经由 `_assert_idle()` 返回 HTTP 409，前端同时锁定右栏 `.editor.busy` 避免并发覆盖。

### 4.3 前后端契约不变量
1. **HTML/JS ID 强绑定**：`app.js` 里所有 `$("...")` 引用的 DOM ID 必须存在于 `index.html` 中（单测 `test_workspace_ui_layout_hierarchy_and_wiring` 已强制校验 `js_ids - html_ids == []`）。
2. **检测预设双份校验**：`config.DEFAULTS["detect"]` / `DETECT_TUNABLES` 与 `app.js` 里的 `DETECT_PRESETS["normal"]` / `DETECT_FIELDS` 及 `index.html` 的 `<input>` 滑块上下限由 `DetectTuningTest` 和 `DetectPanelStaticTest` 严格逐键校验，改参数必须同步改三处。
3. **左栏右键切片基线**：`openPageContextMenu` / `runFromPage` 必须从完整列表 **`S.pages`** 切片（`S.pages.slice(idx)`），绝不能从筛选后的 `filteredPages()` 切片。
4. **弹窗快捷键守卫**：新增模态框 ID 时，必须同步加入 `app.js` 全局 `keydown` 的 `anyModalOpen` 数组以及 `Escape` 关闭分支。

---

## 5. 常用验证命令

```powershell
# 1. 运行全量单元测试（共 145 项；受限沙盒如挂起请在沙盒外执行）
.venv\Scripts\python.exe -m unittest discover -s tests -v

# 2. 定向快速验证某组测试（纯本地不走 TestClient 的测试通常 1s 内完成）
.venv\Scripts\python.exe -m unittest tests.test_core.TestPageContextMenuAndPartialRun -v

# 3. 校验前端静态文件 UTF-8 编码与 HTML/JS ID 引用一致性
.venv\Scripts\python.exe -c 'import re; from pathlib import Path; h = Path("manga_trans/web/static/index.html").read_text(encoding="utf-8"); j = Path("manga_trans/web/static/app.js").read_text(encoding="utf-8"); Path("manga_trans/web/static/style.css").read_text(encoding="utf-8"); hi = set(re.findall("id=\"([^\"]+)\"", h)); ji = set(re.findall(r"\$\(\"([^\"]+)\"\)", j)); print("Missing:", sorted(ji - hi))'
```

---

## 6. 任务收尾与 Git 规范（强制）

请严格按 [AGENTS.md](AGENTS.md) 执行：
1. **仅文档 / 问答 / 审阅类未改代码、配置或功能说明的任务**：不递增版本号。
2. **涉及代码、配置或功能文档的改动且测试全绿后**：
   - 按语义化规则递增版本：修 bug / 性能优化 / 内部加固 `+0.0.1`；新功能 / 改交互 / 新增字段 `+0.1.0`（补丁归零）；大版本 `2.0.0+` 仅在项目所有者明确指令时升级。
   - **三处版本号同步更新**：`manga_trans/__init__.py`（`__version__`）、`CHANGELOG.md`（开头「当前版本」及本次发版段落）、`README.md`（开头「当前版本」）。
   - **严禁误提交本机临时文件**：只暂存本次改动/新增的受控文件，绝不提交 `.start.log`、`samples_zh/`、`[中国翻译]samples/`、`data/desktop.log` 等本地产物。
   - 提交风格：`fix(...): ...，vX.Y.Z` 或 `feat(...): ...，vX.Y.Z`，先 `git pull --rebase origin main` 再 `git push origin main`。

---

## 7. 后续可选演进方向（非当前待办，仅供参考）

以下为过往评估过的潜在优化思路，仅作交接背景参考，除非用户要求，不要擅自实施：
- **长漫画滚动预览性能**：如果单本页数极大，可评估左栏 `.pagelist` 虚拟列表或懒渲染。
- **更多全局快捷键**：例如左右栏折叠快捷键（当前仅提供工具栏按钮点击，状态已持久化至 `localStorage`）。
- **无头浏览器端到端脚本回归**：[KNOWN_ISSUES.md](KNOWN_ISSUES.md) 中提到历史版本曾跑过基于 Edge/CDP 的端到端 UI 脚本，如需更强前端回归可在局部修改后补充真实浏览器验证。
