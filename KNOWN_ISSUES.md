# 已知问题

> 基线版本 **v1.23.0**（提交见 git log）。记录当前版本中**已确认存在但尚未修复**的问题。
> 最近一次全面审计：2026-12-01（v1.11.0，逐文件静态阅读 + 81 个单测全绿 + 6 套无头浏览器端到端脚本）；
> 之后 v1.19.1 又做了一轮全仓审阅修复，v1.19.2~v1.23.0 为增量开发，均随版本补充回归测试（当前 145 条单测）。
> 上上次：2026-11-30（v1.10.1 的 close_gap 修复）。2026-12-01 这一轮捞出的 17 条已在 v1.11.0 全部清掉，明细见文末「已修复」。
> 条目标注「实测」表示有脚本复现；「推理」表示从代码路径推出、尚未实际触发。
> 修复后请把条目移到文末「已修复」并注明版本。

## 严重度定义

| 级别 | 含义 |
|---|---|
| **P0** | 会导致**导出结果错误**（图里内容与数据不一致），必须修 |
| **P1** | 有数据丢失风险或功能不可用，但没有即时错误输出 |
| **P2** | 使用体验 / 误操作风险，不影响正确性 |

---

## 当前未决

（暂无）

留下的已知边界见「已排除的疑似问题」与 README 的「已知的边界」两节，那些是设计取舍，不是缺陷。

---

## 已排除的疑似问题

审计中一度怀疑但**核实为正常**，列在此处避免重复排查：

| 疑似问题 | 结论 |
|---|---|
| 设置里「全局默认字体」显示为空 | 正常。`<option value="">自动挑选系统字体</option>` 就是默认值 |
| 快捷键弹窗"条目数 0" | 审计脚本选择器写错，实际 10 条都在 |
| 画布缩放显示 18%~59% | 正常。「适应」按可用高度计算，小窗口下比例偏小是预期行为 |
| 页面列表黄点但输出目录有文件 | 设计如此。无译文页复制原图以保证不缺页，黄点表示"尚未翻译" |
| 控制台无报错但功能没反应 | 已修。`addEventListener("input", applyEditor)` 把 Event 当 `silent` 参数传，需包一层 `() => applyEditor()` |
| 原图副本的输出时间戳比源文件还早 | 已修（1.4.0）。`copy2` 会连 mtime 一起继承，已改为复制后重置为当前时间 |
| 擦除 `uniform` 判定会不会把浅色网点气泡刷成死白（2026-12-01） | **实测不会**。只要框里有文字，`luma.std()` 就被笔画撑到 50 左右，永远走 inpaint；4 组不同密度的网点点数在擦除后都保留 ≥ 97% |
| `/api/config` 把明文 key 回传给前端（2026-12-01） | 设计如此：用户要能在设置里看到/改自己的 key |
| `copy_original` 用 `copy2` 又 `utime`（2026-12-01） | 故意：保留属性但重置 mtime 触发前端缓存失效 |
| `list_images` 不递归子目录（2026-12-01） | README 已声明"只能吃图片目录" |
| `tests/` 没有 web 层测试（2026-12-01） | 已补（v1.11.0）：保存乐观锁、OCR 忙碌守卫、批量任务页级隔离三条走 `TestClient`；其余仍靠无头浏览器脚本 |
| `setup.bat` 用 `--system-site-packages`（2026-12-01） | 故意：复用系统已装的 PyTorch，省 2GB |
| `requirements.txt` 不锁大版本（2026-12-01） | 注释已说明 transformers 4.x/5.x 都能跑，ocr.py 有键名兼容层 |

---

## 已修复

### 2026-12-01 · v1.11.0：审计 17 条一次清完（原 P0×1 / P1×5 / P2×11）

| 原编号 | 问题 | 修法与验证 |
|---|---|---|
| P0-1 | 批量任务识别 / 嵌字循环没有页级隔离，一页坏数据让**整本书停摆** | 三个循环各包 `try/except`（`_Cancelled` 照常上抛），失败页记 `JOB.warnings` 后 `continue`，收尾给「完成，但 N 页失败」。单测 `JobPageIsolationTest`：3 页里第 2 页抛 `OSError`，断言第 3 页仍被处理、`failed=1`、状态为「完成」 |
| P1-1 | `is_sfx` 把 `ダメ` `バカ` `ウソ` `ハイ` `ヤダ` 判成拟声词，气泡不翻 | 删掉「全片假名 2~4 字」兜底，改成「片假名两字叠用」正则；YAML 里移出 `あっ` `えっ` `はっ`。单测 `SfxDialogueTest` 6 条 |
| P1-2 | 翻译 warnings 广播进每一页 JSON，界面从不读 | 批次级消息只留在任务日志；页面自己的 warnings 改在右栏概览显示。`ui_save_guard` 实测提示条可见 |
| P1-3 | 切页不检查 `S.dirty`，未保存改动静默丢失 | `loadPage` 先 `saveDoc()` 再切页，失败就停在原页；409 时弹「这一页在别处被改过」。`ui_save_guard` 实测：改完直接翻页，磁盘上是新值 |
| P1-4 | `/api/page/ocr` 没挂 `_assert_idle`，前端不看 `saveDoc` 返回值 | 接口加守卫（任务中回 409），按钮加「识别中…」态并检查返回值。`WebBusyGuardTest` + 浏览器实测按钮能复原 |
| P1-5 | `/api/page/save` 无条件覆盖，两窗口互相盖 | 加乐观锁：`updated_at` 比磁盘旧回 409，保存成功推进版本号。`WebSaveLockTest` 2 条 + 浏览器实测冲突弹窗 |
| P2-1 | `inset=0` 被当「没填」回退 0.10 | `is not None` 判断；`layout()` 里那行死代码直接删了。`RenderInsetZeroTest` |
| P2-2 | 拖文字区 / 半截钢笔跨页泄漏 window 监听 | `loadPage` 统一 `abortAreaDrag()` + `setAddMode(false)`。`ui_save_guard` 实测 ghost 不残留 |
| P2-3 | 竖排在宽扁气泡里字号被压到 11px | 每列下限从 4 字放宽到 2 字（只对扁框生效，正常竖框仍顶 `max_font_size`）。实测 400×60 六字：11 → 22 |
| P2-4 | README 写 v1.9.0、`index.html` 写 v1.5.1 | HTML 改 `{{VERSION}}`，由 `/` 注入 `__version__`；README 同步。只剩一份真值 |
| P2-5 | 盘上还是 `close_gap=4`，1.10.1 的修复没生效 | `load_config` 一次性迁移：恰好等于旧宽松档 8 个值时改 2 并记 `data/config.log`。`LooseGapMigrationTest` 2 条 |
| P2-6 | 前端 `DETECT_PRESETS` 与 `config.DEFAULTS` 各自维护 | 新增 `config.DETECT_TUNABLES`；测试直接解析 `app.js` 的完整预设对象逐键比对。`_js_presets()` |
| P2-7 | 每个框 `layout()` 都 `discover_fonts()` 扫盘 | 按字体目录 `mtime_ns` 缓存，返回副本。`FontCacheTest` |
| P2-8 | `_extract_json` 贪婪正则把 JSON 后面的解释一起吃进去 | 改 `json.JSONDecoder().raw_decode`，从第一个 `{`/`[` 解出一个值就收手。`TranslateJsonParseTest` 3 条 |
| P2-9 | 术语表 / 上下文拼在 JSON 后面当散文 | 合成一个 JSON：`{items, glossary, context}`。`TranslatePayloadShapeTest` 2 条 |
| P2-10 | 关窗文案吓人；复用实例不比对版本 | 文案改成「已完成的页会保留，正在翻的那一批会丢」；复用前比对 `/api/health` 的 version，不一致另起端口 |
| P2-11 | 工作区卫生 | 清掉 `.start.log`（0 字节遗留）与四处 `__pycache__`；`.tmp/` 保留（都是可复跑的验证脚本，已被 `.gitignore` 覆盖） |

**回归**：81 单测全绿；无头浏览器 8 套全 PASS —— `ui_save_guard`（新增 21 项）、`ui_retrans` 22、`ui_pen` 37、`ui_addbar` 20、`ui_detect_cfg` 33、`ui_symbols`、`shot_ovwarn`（深/浅两套截图）、`smoke_retrans_api`。

### 2026-11-30 · v1.4.0：删框 / 重识别不重渲染（原 P0 ×2）

**现象**：删除文本框后数据没了、界面也刷新了，但「成图」里那段文字还在；「重新识别本页」清空了译文，
输出目录里的图却还是旧的。两者都会让批量导出拿到**过期图片**。

**根因**：`btnDelete` 只调 `saveDoc()`，`redetect()` 只 `applyPagePayload()`，都绕过了渲染链路；
`saveDoc()` 内部走 `applyEditor(true)`（silent），刻意不触发自动渲染。

**修法**：两处都改为在数据落盘后走一次 `renderCurrent({silent: true})`。
删除后若该页已无译文，后端 `render_doc` 会把原图复制覆盖过去并把 `rendered` 置回 `false`。

**验证**（无头 Edge + CDP 真实点击，非静态检查）：删一个框 → `/api/page/render` 被调用、
磁盘 JSON 从 6 框变 5 框、成图 mtime 更新、字节不再是上一次的；「重新识别本页」→
`/api/page/detect` 之后接一次 `/api/page/render`、译文全空、`rendered=false`、
成图字节与源图完全一致。

### 2026-11-30 · v1.4.0：任务无法取消 / 运行中可编辑（原 P1 ×2）

**现象**：误点「全部运行」只能等它跑完；跑着的时候右栏仍可改译文，改动会触发自动保存，
与任务线程写同一份页面 JSON，后写的覆盖先写的。

**修法**：
- 后端增加 `POST /api/job/cancel` + `threading.Event`；任务循环在每页开头、翻译在每批开头检查标志位，
  命中则 `stage="已取消"` 退出，已完成页面保留。前端在日志弹窗里给「取消任务」按钮。
- `/api/page/save|render|detect|addbox|translate` 与未初始化页面的打开请求在任务运行期间返回 409；
  前端右栏同时加 `busy` 锁（半透明 + 不可点），重开窗口时 `boot()` 会读 `/api/job` 自动恢复锁定态。

**验证**：接口层实测保存/渲染均返回 409 且带可读提示；取消后 `/api/job` 返回
`cancelled=true, stage=已取消`；取消后同一页可正常保存；前端 `#editor` 的 `busy` 类与取消按钮可见性
在无头浏览器里实测切换正常。

### 2026-11-30 · v1.4.0：「重新识别」确认文案（原 P2）

**原问题**：文案是"当前页面有尚未保存的改动，重新检测与识别会覆盖本页已有内容"，
实际行为是**重建全部框并清空所有译文**，与"未保存改动"无关。

**修法**：据实描述（会重建全部文本框、清空原文与译文、成图重置为原图、不可撤销），
且页内已有译文时也会提示，不再只在 `S.dirty` 时弹。

### 2026-11-29 · 「全部运行」主按钮一键即执行（原 P2）

**原问题**：主按钮点下去直接开跑，含付费翻译，无任何确认，鼠标偏移就可能误触发整书。

**修法**：`btnRunAll` 改为先弹 `uiConfirm`，标题「确认运行所有？」，正文写明**页数**、**将调用的翻译模型**（`S.cfg` 未加载时临时拉一次 `/api/config`）与「可能产生费用」；确认按钮文案为「开始运行」。未打开目录时直接提示，不弹框。

**验证**：无头浏览器拦截 `fetch` 实测 —— 点按钮只弹框、`/api/run` 调用数为 0；点「取消」关闭且仍为 0；点「开始运行」才发出 1 次 `/api/run`（`{"mode":"full","force":false}`）。正文正确显示 `deepseek-chat`。

### 2026-11-29 · 弹窗统一加入进出场动画

**改动**：新增 `openModal()` / `closeModal()`（`app.js`），18 处直接改 `hidden` 的调用统一收口；CSS 加 `modalBackdropIn/Out` 与 `modalPanelIn/Out` 四个关键帧——背景从透明渐变到深色 + 6px 模糊，面板从 `scale(.965) + blur(7px)` 收到原位，关闭时反向 140ms 快速退出。`prefers-reduced-motion: reduce` 下自动禁用。

**验证**：5 个弹窗（浏览/设置/日志/快捷键/确认）均实测 —— 打开时 `animation-name` 为 `modalBackdropIn`/`modalPanelIn`，关闭瞬间挂上 `closing` 类走 `modalBackdropOut`，140ms 后 `hidden=true`；快速连开关不会卡在中间态；控制台无报错。
