# Changelog

本项目变更记录遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格整理，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## 版本号规则

**当前版本：v1.4.0**（唯一真值是 `manga_trans/__init__.py` 的 `__version__`，界面顶栏与 `/api/health` 都读它）。

| 变更类型 | 递增方式 | 示例 |
|---|---|---|
| **修 bug**（行为不变，只是把错的改对） | 补丁号 `+0.0.1` | `1.1.0` → `1.1.1` → `1.1.2` |
| **加功能 / 改交互**（旧数据仍能用） | 次版本号 `+0.1.0`，补丁号归零 | `1.1.2` → `1.2.0` |
| **大版本**（不兼容改动、架构重构、数据格式变更） | 主版本号 `+1`，**只由项目所有者决定** | `1.x` → `2.0.0` |

细则：

1. **版本号只在发布时递增一次**。同一版本里修了 5 个 bug，仍然只 `+0.0.1`，不要每个 bug 递一次。
2. `[Unreleased]` 里同时有 bug 修复和功能时，一起发布按**较高者**算——因为有功能，就 `+0.1.0`。
3. 修 bug 不改变对外行为；一旦涉及新增选项、改变交互或数据字段，就按「加功能」算。
4. 次版本号是普通十进制，会自然进位成两位：`1.9.0` 之后是 `1.10.0`、`1.11.0`，即一段时间内版本形态为 **`1.1x.0`**——这不是笔误，也不要为了"好看"跳回 `1.2.0`。
5. 预发布/临时试验不单独编号，合并进下一个正式版本；确实需要标记时用 `1.2.0-beta.1`，不写进本文件的版本标题。
6. 主版本号 `2` 及以上**必须由项目所有者明确下令**，助手不得自行提升。

---

## [Unreleased]

（暂无）

---

## [1.4.0] - 2026-11-30

一次以「数据不丢、导出不错」为目标的加固。核心是两件以前只在文档里承诺、代码里没兑现的事：
页面数据要有版本号和原子写，批量任务要能被取消。

### Added
- **批量任务可取消**：新增 `POST /api/job/cancel`，进度弹窗里出现「取消任务」按钮。
  协作式停止（在页与页、批与批之间检查标志位），已写完盘的页面保留、不回滚；
  翻译阶段在批次之间收手，已翻好的部分照常落盘。
- **页面 JSON 带 `schema_version`**（当前 `1`）：读到更高版本直接拒绝并说明原因，
  不再按旧格式猜着解析。缺失该字段的旧文件按 v1 处理，无需迁移。
- **损坏页面数据隔离留档**：解析失败的 JSON 改名为 `*.json.bad-<时间戳>`，
  并往 `data/store.log` 写一行原因，不再静默当成「没做过」重新识别。
- **任务运行期间拒绝写操作**：`/api/page/save|render|detect|addbox` 与未初始化页面的打开请求返回 409；
  前端右栏同时加锁（半透明 + 不可点），有任务在跑时重开窗口也会自动进入锁定态。
- **API Key 用 DPAPI 加密落盘**：`config.json` 里改存 `api_key_enc`（`CryptProtectData`，
  只对当前用户 + 当前机器可解）。旧版明文 key 在首次加载时自动迁移；换机器解不开就当作未配置，
  不会把 key 随整目录打包带走。
- **测试**：[tests/test_core.py](tests/test_core.py)，24 个标准库 `unittest` 用例，
  覆盖数据契约与版本号、原子写与坏文件隔离、断行/禁则/竖排换列、DPAPI 往返、OCR 键名布局、样例图检测。
  跑法：`.venv\Scripts\python.exe -m unittest discover -s tests -v`。

### Fixed
- **删除文本框后不重渲染**（原 P0）：以前只写 JSON，磁盘上那张成图里「已删掉的字」还在，
  批量导出会拿到过期图片。现在删除后立刻走一次渲染。
- **「重新识别本页」后不重渲染**（原 P0）：译文已清空、徽标变黄，但输出目录里仍是旧图。
  现在识别完成后立即渲染，把成图重置为原图副本，并把 `rendered` 置回 `false`。
- **transformers 版本假设**：`ocr.py` 的 ViT 键名重映射以前是无条件执行的（只适用于 5.x），
  在 4.x 上一加载就报「权重未完整加载」。现在先看模型自身的键名布局再决定是否重映射，
  4.x / 5.x 都能用，`requirements.txt` 也不必锁大版本。
- **页面 JSON 非原子写**：`save_page` 改为临时文件 + `os.replace`；写到一半被杀不会留下截断文件。
- **原图副本继承源文件 mtime**：`copy_original` 现在把输出文件的 mtime 设为当前时间。
  前端用 mtime 当图片版本号做缓存失效，时间戳倒退可能让它继续显示缓存里的旧图。
- **「重新识别」的确认文案**：原来说明「会覆盖未保存的改动」，实际是**重建全部文本框并清空译文**；
  现在据实描述，且页内已有译文时也会提示。

### Changed
- 版本号 `1.3.0` → `1.4.0`（新增数据字段与接口，按「加功能」算）。

---

## [1.3.0] - 2026-11-30

### Added
- **模型改存应用目录 / 离线部署**：日文 OCR 模型固定放在 `data/models/manga-ocr-base/`，不再往 C 盘用户缓存里堆第二份。
  - 启动时若应用目录没有模型：先看 C 盘 HF 缓存，有就**复制**过来（只带一份权重），没有就直接下载到应用目录。
  - 新增 [tools/export_models.py](tools/export_models.py)：把本机已缓存的模型导出到项目目录（约 420MB，只带一份权重），整包拷走后目标机器无需再下载。
  - 新增环境变量 `MANGA_TRANS_MODEL_DIR`（自定义模型目录）和 `MANGA_TRANS_OFFLINE=1`（禁止联网探测）。
  - 模型缺失且无法下载时，报错信息直接给出补模型的办法，而不是抛出原始异常。
- [setup.bat](setup.bat) 检测到 `data/models` 时跳过模型下载步骤。

### Fixed
- 修复本地已缓存模型时每次 OCR 初始化仍要向 HuggingFace 做在线校验的问题——改为直接读随包目录后，模型加载从 32.7s 降到 6.6s。

## [1.2.0] - 2026-11-30

### Added
- **内置 WebView2 桌面窗口**（新增 [desktop.py](desktop.py)）：`start.bat` 不再拉起浏览器标签页，改为打开一个独立应用窗口（微软 Edge WebView2 内核，系统自带）：
  - 服务跑在后台线程，关窗口即退出；有批量任务在跑时先弹原生确认再退出。
  - 启动阶段显示启动画面（logo + 进度条），服务就绪后自动导航到界面，避免双击后几秒钟毫无反应。
  - 窗口尺寸按屏幕可用区域计算，1080p + 125% 缩放下不再超出屏幕；启动时开启 System DPI 感知，避免整窗被位图拉伸导致中文发虚。
  - `private_mode=False`，主题、最近目录、自动渲染开关等 `localStorage` 设置在重启后保留。
  - 同端口已有实例时直接复用，不重复起服务。
  - 窗口与任务栏图标改用根目录 `icon.ico`，并设置 AppUserModelID，任务栏归到「Manga-Trans」而不是「Python」。
  - 窗口标题只保留 `Manga-Trans v1.2.0`，去掉中文副标题。
  - `icon.ico` 补上 16/24/32/48/64/128 多尺寸帧并按 28% 半径做圆角（原先只有一张 128 方图，标题栏 16px 缩下去糊成一团）；原图备份在 `data/icon-original.ico`。
  - 缺 WebView2 运行时 / 缺 pywebview 时弹出说明并自动降级到浏览器模式，启动异常写 `data/desktop.log` 并弹窗提示。
- 新增 `start-browser.bat` 作为浏览器模式入口；`run.py` 保留为浏览器模式的启动逻辑，供 `desktop.py --browser` 复用。
- [requirements.txt](requirements.txt) 增加 `pywebview>=5.0`（没装也能跑，会自动退回浏览器）。

### Changed
- 版本号提升到 `1.2.0`（按 `+0.1.0` 规则：新增桌面窗口属于功能变更）。

## [1.1.0] - 2026-11-30

### Added
- **工作台 UI 全面改版**（[index.html](manga_trans/web/static/index.html)、[style.css](manga_trans/web/static/style.css)、[app.js](manga_trans/web/static/app.js)）：
  - 新增深色 / 浅色双主题切换（`localStorage` 记忆），统一线性 SVG 图标与点阵画布视口。
  - 顶栏新增最近打开目录列表、页内目录浏览器入口、「全部运行」分阶段下拉菜单（支持单独批量识别 / 翻译 / 重绘）、任务进度胶囊与后台日志/警告查看弹窗、快捷键速查面板（`?`）。
  - 左栏新增整体成图进度条、文件名搜索、状态过滤（全部 / 未成图 / 已成图）以及输出目录路径一键复制。
  - 中间画布新增底部缩放 HUD（适应 / `1:1` / `Ctrl+滚轮` 缩放与拖拽平移）、按住对比原图/成图（按钮或按住 `Space`）、框线显隐开关（`H`）、上下翻页器（`PageUp` / `PageDown`），以及补框拖拽时的实时尺寸标注。
  - 右栏未选框时展示当前页概览与全部文本框列表（支持列表内直接开关启用、一键全页横/竖排与启用建议框）；选框后展示分卡片精修面板，新增上一框/下一框切换（`[` / `]`）、字号 `−` / `+` 步进、原文复制、分段对齐控制及位移归零。
  - 设置弹窗拆分为「翻译接口」「识别与排版」「检测调参」三个标签页，内置 DeepSeek / OpenAI / 本地 Ollama 快速预设，并支持直接配置温度、批大小、超时、擦除策略（`bg_mode`）、全局字体、字号上下限及检测阈值。
  - 以应用内确认弹窗与右下角浮动 Toast 栈替代浏览器原生 `confirm()` 弹窗。
- 更新 [README.md](README.md) 界面说明、快捷键、设置指引与完整目录结构。
- 顶栏品牌旁新增版本号标识，数值来自 `/api/health`（后端 `__version__`），避免"装的是哪个版本"说不清。
- 确立版本号修订规则（见本文档顶部），并把包版本从 `0.1.0` 提升为 `1.1.0`。

### Fixed
- 修复 [config.py](manga_trans/config.py) 的 `save_config()` 与 [web/app.py](manga_trans/web/app.py) 的 `set_config()` 在保存配置时把临时展示字段 `api_key_masked` 写入 `data/config.json` 的问题。
- 修复 [web/app.py](manga_trans/web/app.py) 中 `add_box()` 未读取默认渲染样式且未返回 `areas` 导致新补框未立即显示文字区边框的问题，同时在 `render_page()` 返回结果中补充 `rendered` 状态标记。
- 修复 [app.js](manga_trans/web/static/app.js) 带 `?dir=...&page=...` 参数打开时重复加载首页的问题，以及无译文页面点击「应用到本页」后方向修改未持久化的问题。

### Changed
- 「全部运行」主按钮增加二次确认（标题「确认运行所有？」，正文显示页数与将调用的翻译模型），避免误点触发付费翻译。
- 所有弹窗统一加入进出场动画：背景淡入 + 6px 模糊、面板 `scale`/`blur` 收拢，关闭时 140ms 快速退出；新增 `openModal()` / `closeModal()` 统一收口开关逻辑，`prefers-reduced-motion: reduce` 下自动禁用。
- 新增 [KNOWN_ISSUES.md](KNOWN_ISSUES.md) 记录待修问题与修复历史。

---

## [0.1.0] - 2026-11-29

### Added
- **项目初始化与启动脚本**：提供 [run.py](run.py)、[setup.bat](setup.bat) 与 [start.bat](start.bat)，本地运行于 `http://127.0.0.1:7863`。
- **纯 OpenCV 文字区域检测**（[detect.py](manga_trans/detect.py)）：基于「封闭白区」与四角泛洪分离背景，结合轮廓圆度、矩形旁白框豁免、平均笔画面积、字符级连通块数量、长线条占比及主线网包围判断降低线稿误检，并提供气泡外自由文字建议框扫描。
- **本地离线 OCR**（[ocr.py](manga_trans/ocr.py)）：日文集成 `kha-white/manga-ocr-base`（含 `transformers>=5` ViT 编码器权重键名兼容重映射层）与英文集成 `rapidocr-onnxruntime`，支持 `auto` 语种自动判定。
- **OpenAI 兼容批量翻译**（[translate.py](manga_trans/translate.py)）：支持整话按页序分批翻译、两阶段术语表提取与逐条失败兜底重试。
- **擦除与中文排版引擎**（[render.py](manga_trans/render.py)）：支持 `auto` 双路擦除（均匀亮底平涂羽化 / 网点底纹笔画 `INPAINT_TELEA` 修补）、最大轴对齐内接矩形文字区计算、横/竖排自动字号适配、固定字号、中文标点禁则、竖排 `\n` 强制起新列及标点旋转/角落对齐。
- **项目存储与原生交互**（[store.py](manga_trans/store.py)、[models.py](manga_trans/models.py)、[config.py](manga_trans/config.py)、[winpicker.py](manga_trans/winpicker.py)）：以 `<源目录>_zh/.mangatrans/pages/*.json` 持久化中间产物；无译文页逐字节复制原图保证整本不缺页；支持拟声词黑名单（[sfx_blacklist.yaml](data/sfx_blacklist.yaml)）与 Windows 原生 COM `IFileDialog` 目录选择器。
- **Web 编辑器与测试工具**（[web/app.py](manga_trans/web/app.py)、[tools/make_sample.py](tools/make_sample.py)、[tools/make_hard_sample.py](tools/make_hard_sample.py)、[tools/mock_openai.py](tools/mock_openai.py)）：提供三栏 Web 校对界面、合成测试页生成及离线假 OpenAI 联调服务。
