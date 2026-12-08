# UI 技术选型

> **产品**：病案首页智能填报（`emr-frontpage-fill`）· 病案室编码岗桌面常驻小工具
> **骨架来源**：`cf_ui_ref.py --brief "…" --stack pyqt --out .`（实跑，产物 `docs/ui-brief.md`）
> **令牌底稿**：`cf_ui_ref.py --design-system -p "病案首页智能填报" --query "hospital medical record coding desktop workbench field evidence audit" --stack pyqt --out .`（实跑，产物 `design-system/default/tokens.{json,css}` + `docs/DESIGN.md`）
> **硬约束**：`uis/UI_BASELINE.md`（尤其第八节「桌面端专项 · Qt / PySide6」与第九节「验收清单」）
> **六项决策全部填实**，缺一项 契约检查报 `UI_UNDECLARED`。

---

## 场景

- **用户与岗位**：病案室**病案编码员**（主办）；下游只读消费方为病案质控岗、医保办（不登录本工具）。
- **使用设备与屏幕**：院内**办公 PC（Windows 10/11 + 信创国产化终端）**，单显示器，1920×1080 物理分辨率但系统常缩放 125%–150%；**离线内网**，不得依赖公网 CDN。
- **单屏信息量（行数/列数/同屏字段数）**：主屏 = 左侧**待编码清单**（当日 8–15 份，列表可见约 10 行）+ 右侧**字段表格**（病案首页 40+ 字段，分组折叠后同屏可见 12–16 行、5 列：字段名 / 候选值 / 出处文书 / 出处位置 / 状态）+ 右下**出处详情面板**（原文句 + 字符区间 + 依据条款，可折叠）。
- **使用时长与频次**：日频、单份 40–60 分钟、连续坐班；**同一屏连续注视远超 1 小时** → 必须浅色低饱和底、**不做深色默认**、数字列对齐、**不做任何超过 400ms 的动画**。
- **一屏一个主角**：本屏主角 = **字段表格的取值与出处**。主按钮唯一：**「确认本字段」/「提交首页」** 二选一呈现（提交为页脚次级按钮，禁用态直到全部字段有结论）；不设第二个同权重按钮。

---

## 决策一：渲染栈

- **选定**：**PySide6（Qt 6）单进程** —— `QMainWindow` 主窗口 + `QSystemTrayIcon` 系统托盘常驻；后台 `QThreadPool` 承载取材编排，长任务不阻塞 UI。
- **备选与否决理由**：
  - *本地 Web 工作台（FastAPI + 静态前端）*：被**否决**。理由有二 ——①编排层交付形态硬约束是"桌面常驻小工具（窗口或托盘），现场岗位不需要开终端"，Web 工作台要开浏览器、要起本地服务，与该约束相悖；②本产品的核心交互是**本地文件系统深度交互**（拖入 / 扫描病历包目录、逐份打开文书、导出首页 xlsx 与差异说明），这正是 `UI_BASELINE` 第八节里"Qt 只在必须与本地文件系统、串口、打印驱动深度交互时才选"的**成立条件**。
  - *Electron / Tauri*：被**否决**。与源仓库 `detected_languages: Python` 不符，且需要 Node 工具链与构建步骤，与"内网离线 + 单文件分发 + 无构建"相悖。
  - *纯 CLI*：被**否决**。与"关键数值变动当场可见"的交付要求相悖。
- **与院内环境的约束**：**不写死像素**，窗口尺寸走布局管理 + `QSizePolicy`（基线第八节第 5 条）；**高 DPI 保持 Qt6 默认开启**；**深浅色走两套 QSS + `QPalette`** 跟随系统（基线第八节第 6 条）；依赖仅 `PySide6` + `pydantic` + `httpx` + `sqlite3`（标准库），**无构建步骤、无 CDN、无公网字体**。

### ⚠️ 承诺：`theme.qss` 覆盖 ≥ 10 类控件（基线第八节第 1 条）

`QPushButton` / `QLineEdit` / `QComboBox` / `QTableView` / `QHeaderView` / `QTabBar` / `QScrollBar` / `QToolTip` / `QCheckBox` / `QProgressBar` / `QGroupBox` / `QStatusBar` / `QMenu` / `QStatusTip` —— 共 **14 类**，超出基线 10 类下限。

---

## 决策二：组件与样式方案

- **选定（原生 / 轻量库 / 自建令牌层）**：**原生 Qt 控件 + 自建令牌层**。不引入任何第三方 UI 组件库。
- **为什么不引重型 UI 框架**：
  - `uis/pyqt-fluent-widgets` 为 **GPL-3.0**，闭源分发的院内工具**只能看结构与视觉，不能把代码搬进产品**（基线与 `cf_ui_ref.py --brief` 均明确标注）；本轮**不依赖、不拷贝**。
  - `qdarkstyle`（MIT）**只作 QSS 写法起点参考**，且其暗色偏"纯黑编辑器"风，须按基线拉回 `#F7F8F8 / #1A1F24`；本轮**自写 `theme.qss`**，不直接整份套用。
- **令牌文件路径**：**`theme.qss` + `theme.py` + `design-system/default/tokens.json`**（三者同源）。QSS 不支持 CSS 变量（基线第八节第 2 条）→ 采用**模板文件 + 占位符，启动时由 `theme.py` 注入**：模板 `theme.qss` 内写 `{{primary}}` / `{{surface}}` / `{{dur-2}}` 等占位符，`theme.py` 读 `tokens.json` 生成最终 QSS 并 `app.setStyleSheet(...)`。**源码中除令牌文件外不出现裸色值 / 裸字号 / 裸间距。**

### 令牌改写（把 `--design-system` 生成的底稿改回基线口径）

`cf_ui_ref.py --design-system` 生成的 `tokens.css` 是**自动底稿**，按 `uis/UI_BASELINE.md` 第四节改写后才可落地：

| 令牌 | 生成底稿 | **改写为（基线口径）** | 理由 |
|---|---|---|---|
| `--color-background` | `#F0FDFA` | **`#F7F8F8`** | 基线第四节「页面背景 #F7F8F8，比纯白柔和，长时间看不刺眼」；生成底稿是大面积浅青底，不适合 8 小时连续坐班 |
| `--color-foreground` | `#134E4A` | **`#1A1F24`** | 基线「主文字 #1A1F24，不用纯黑」 |
| `--color-muted-foreground` | `#475569` | **`#5B6670`** | 基线「次要文字 #5B6670：说明、时间、来源」——本产品出处位置/时间正是次要文字 |
| `--color-border` | `#CCFBF1` | **`#E3E7EA`** | 基线「分隔线 #E3E7EA，1px」；生成底稿的浅青边框在灰底上几乎不可见 |
| `--color-primary` | `#0891B2` | **`#0E7490`** | 生成底稿 `#0891B2` 配白字对比度仅 **3.68:1**，不满足基线正文 4.5:1；改深一档后为 **5.37:1** ✓ |
| `--color-on-primary` | `#000000` | **`#FFFFFF`** | 生成底稿是黑字配青底，可读性与基线冲突 |
| `--color-accent` | `#16A34A` | **取消**（不作为第二品牌色） | 基线「主色只用于主按钮、选中态、关键数据」「不要超过 5 个语义色」；绿色让位给语义色 `success` |
| `--color-destructive` | `#DC2626` | **`#B42318`** | 基线语义四色 danger |
| （新增）`--color-warning` | — | **`#B54708`** | 基线语义四色 warning |
| （新增）`--color-success` | — | **`#067647`** | 基线语义四色 success |
| （新增）`--color-info` | — | **`#175CD3`** | 基线语义四色 info |
| `--font-body` | `Noto Sans` | **`"PingFang SC", "HarmonyOS Sans", "Source Han Sans", "Microsoft YaHei", sans-serif`** | 基线：中文必须落到这四选一，**不联网加载中文字体**（macOS 走 PingFang SC，Windows 走 Microsoft YaHei） |
| `--font-heading` | `Figtree` | **`"PingFang SC", "HarmonyOS Sans", "Source Han Sans", "Microsoft YaHei", sans-serif`** | 同一中文字体栈，标题不加西文字体避免混排跳变 |
| 字号阶梯 | — | **12 / 14 / 16 / 20 / 24**（基数 14） | 基线第二节「界面密度高于内容站，基数是 14 而不是 16」 |
| 间距栅格 | 4/8/16/24/32/48/64 | **4 / 8 / 12 / 16 / 24 / 32**（4px 栅格） | 基线第三节 |
| 圆角 | — | **6px（控件）/ 8px（面板）** | 医疗场景不做大圆角 |
| 阴影 | — | **仅 hairline + 极轻阴影** | 基线第五节「靠 hairline 与轻微阴影区分层，不靠大色块」 |

---

## 决策三：图标与字体

- **图标库（Lucide / Phosphor / Material Symbols），版本与打包方式**：**Lucide**（MIT）。**打包方式**：把所需 SVG 以 **Qt Resource（`.qrc`）** 随包分发，运行时用 `QSvgRenderer` 渲染成 `QIcon` —— **离线可用、不依赖网络、不依赖系统字体**（基线第八节第 4 条：图标用 SVG，不用 PNG 缩放、不用 emoji、不用 Qt 内置方块图标）。
  - 选用图标（且仅这些，不做 emoji）：`file-plus`（拖入病历包）、`file-search`（出处定位）、`check`（采纳）、`pencil`（改写）、`minus-circle`（留空并说明）、`triangle-alert`（冲突/失败）、`circle-check`（已确认）、`send`（提交）、`refresh-cw`（重放）、`clock`（24 小时时限）、`circle-help`（待确认）。
- **字体栈（中文四选一落地）**：`"PingFang SC", "HarmonyOS Sans", "Source Han Sans", "Microsoft YaHei", sans-serif`；等宽（出处字符区间 / 编码）：`"SF Mono", "Cascadia Mono", "Consolas", monospace`。
- **数字对齐策略（tabular-nums 适用范围）**：`QFont.setStyleHint(QFont.Monospace)` 之外，另用 Qt 的 tabular figures（`QFont::setFeature` / `QFont::Tag::Monospace`；低版本退化为等宽字体），应用于：**住院天数 / 实际住院天数、诊断与手术计数、字典条目数、住院号与病案号、置信度百分比、24 小时剩余时长**。文字列（字段名、原文句）**不使用**等宽。
- **硬约束**：**emoji 一律不得作图标**（正则可扫：`cf_ui_ref.py --audit` 须 0 error）。

---

## 决策四：动效

- **时长令牌（120 / 180 / 240 / 320）**：直接采用基线第六节 —— `--dur-1: 120ms` / `--dur-2: 180ms` / `--dur-3: 240ms` / `--dur-4: 320ms`；缓动入场 `cubic-bezier(.2,.8,.2,1)`、出场 `cubic-bezier(.4,0,1,1)`；位移幅度 **≤ 24px**，且**只动 `opacity` 与 `transform` 等价属性**（Qt 用 `QPropertyAnimation` 驱动 `QGraphicsOpacityEffect` 与 `pos`/`geometry`，**不动 `width`/`height`/`top`/`left`**）。
- **用在哪三处（不要超过三处）**：
  1. **120ms（`--dur-1`）** —— 主按钮 / 复选框 / 工具栏按钮的按下与选中态反馈（`QPropertyAnimation` 驱动 1px 下沉）。
  2. **180ms（`--dur-2`）** —— 出处详情面板内的**行悬停**与 tooltip 淡入。
  3. **240ms（`--dur-3`）** —— **右侧出处面板的展开/收起**（唯一一次位移动效，幅度 ≤ 24px）。
  - **320ms（`--dur-4`）本轮不用**（无路由切换场景）；**不做任何超过 400ms 的操作动画** —— 超过即改用 `QProgressBar` + 状态栏进度（基线第八节第 7 条）。
  - **取材编排**（可能耗时数十秒）用 **`QProgressBar` + 状态栏阶段文字**（`读取病历包 → 结构化取材 → 文书取材 → 口径校验 → 生成候选`），**不用动画假装进度**。
- **reduced-motion 降级方式**：Qt **没有** `prefers-reduced-motion` 媒体查询，等价降级由 `CF_UI_REDUCED_MOTION=1` 环境变量与设置项「关闭动效」共同控制 —— 命中时 `theme.py` 把四个时长令牌**全部置 0**，`QPropertyAnimation` 的 `duration` 设为 0，只保留不透明度终态；同时**禁用面板位移动画**（直接切换 `setVisible`）。基线第九节"Web 端有 `prefers-reduced-motion` 降级块"在 Qt 端以**该项等价实现**满足。

---

## 决策五：数据可视化

- **图表库**：**不引图表库**。本产品的"可视化"不是统计图，而是**取值—出处—状态**三者的对应关系，用**表格 + 详情面板 + 进度条**表达。基线第七节"一张图只表达一个结论"在此不适用：字段表格本身就是结论载体。唯一的数量型可视化是**字段覆盖度**（已确认 / 待确认 / 冲突 / 失败 四段占比），用 **`QProgressBar` 分段** + 一行文字读数表达，不画饼图。
- **表格实现（粘性表头 / 虚拟滚动 / 导出）**：
  - `QTableView` + `QAbstractTableModel` + `QSortFilterProxyModel`（基线第八节第 3 条，**不用 `QTableWidget` 逐格塞**）。
  - **粘性表头**：`QHeaderView.setSectionResizeMode(QHeaderView.Fixed)` + 固定列宽（字段名 220px / 候选值 260px / 出处文书 160px / 出处位置 140px / 状态 96px），横向滚动而非压缩列宽。
  - **行悬停**：`QTableView` 的 `hover` 事件驱动 `QModelIndex` 高亮（180ms）。
  - **数值右对齐 + tabular-nums**（见决策三）；文字列左对齐。
  - **> 200 行分页**：字段表本身 ≤ 60 行；**待编码清单**可能 > 200 份 → 用 `QAbstractTableModel` + 分页（每页 50 份）+ 过滤框，不虚拟滚动（数据量不足以 justify）。
  - **导出**：`QTableView` 内容导出 **xlsx**（病案首页填报表）与 **csv**（逐字段审计行），走 `openpyxl`，路径由 `QFileDialog` 选。
  - **排序**：字段表按**分组顺序**（基本信息 → 诊断 → 手术操作 → 其他 → 出院）固定排序，**不提供用户改序**（避免编码员把必填项排到看不见的位置）。
- **空态与错态文案**（七态齐备，基线第一条不可谈判）：
  - **空态**：主区空 → 「还没有待编码的病历包。把住院病历包拖到窗口，或点『选择病历包』从共享目录取。」+ 次级「今日已完成 3 份」；字段表空 → 「先选一份病历包。」
  - **错态**：取材失败 → 「这一份没取到结构化来源（视图连接失败），已标 6 个字段为『取材失败』，不是空值 —— 换一份重试或手动补。」；模型不可达 → 「模型服务没连上，现在只给原文片段，不自动选值，也提交不了。」+ 「重试连接」「改用手动填」两个动作。
  - **加载态**：字段行显示 `QProgressBar` + 阶段文字；工具按钮显示 spinner 替身（旋转 SVG）。
  - **禁用态**：未确认任何字段时「提交首页」禁用，并给出 tooltip「还有 12 个字段没有结论」。
  - **焦点可见**：所有可交互元素有 `:focus-visible` 等价的 QSS 焦点环（2px `--color-ring`），键盘 Tab 序：待编码清单 → 字段表 → 出处面板 → 页脚按钮。

---

## 决策六：视觉验收方式

- **截图工具与视口（1440 / 1024 / 768 / 390）**：
  - **工具**：`QWidget.grab()` 离屏渲染出 PNG（`QT_QPA_PLATFORM=offscreen`），配合一个 `tools/capture_screenshots.py` 脚本；**真实跑起来再截**，不接受设计稿。
  - **窗口尺寸档（桌面端，非网页视口）**：`1440×900` / `1280×800` / **`1024×768`（院内 PC 最低档，必测）**。
  - **与基线第九节"1440 / 1024 / 768 / 390"的偏离**：390px 档**不适用**——本产品是**桌面常驻工具**，不跑在手机与平板上（离线内网 PC、无触屏操作场景）。768 档以 `1024×768` 覆盖（同一最短边）。**此项为有理由的偏离，已在 `spec.md` 与 README 验收表同步标注。**
- **必备状态截图（空 / 错 / 加载 / 满数据）**：**4 张起步，另加 3 张**
  1. `01-empty-empty-today.png` —— 空态（无病历包）
  2. `02-error-source-unavailable.png` —— 错态（来源连接失败 / 模型不可达）
  3. `03-loading-extracting.png` —— 加载态（取材进行中，进度条 + 阶段文字）
  4. `04-full-fields-filled.png` —— 满数据（40+ 字段候选值 + 出处 + 状态）
  5. `05-conflict-main-diagnosis.png` —— 冲突态（主诊断两来源不一致，高亮 + 冲突说明）
  6. `06-tray-idle.png` —— 托盘态（图标 + 悬浮提示「今日待编码 5 份 · 未决字段 23」）
  7. `07-submitted-receipt.png` —— 提交后回执态（回执号 + 版本号 + 幂等提示）
  - 三档宽度另补 `1440` / `1280` / `1024` 的满数据态，验证**表头不塌、列不重叠、页脚按钮不换行错位**。
- **评审依据（`uis/oil-ui/references/visual-review.md`）**：`uis/oil-ui/references/visual-review.md` 的截图评审协议 + `uis/UI_BASELINE.md` 第九节验收清单。机检：`python3 cf_ui_ref.py --audit <项目目录>` 须 **0 error**。

---

## 依据

- **参考仓库与条目（逐条给出 `uis/...` 路径）**：
  - `uis/UI_BASELINE.md` —— 第一节三条不可谈判（令牌先行 / 一屏一个主角 / 七态齐备）、第二节字号阶梯（基数 14）、第三节间距栅格、第四节色彩与语义四色、第五节组件规范、第六节动效四档、第七节数据可视化、**第八节桌面端专项（Qt）**、第九节验收清单。
  - `uis/qdarkstyle/qdarkstyle/dark/darkstyle.qss` —— QSS 变量化写法与 `_variables.scss` / `colorsystem.py` 的**起点参考**（MIT）；仅参考结构，**色值按基线改写**。
  - `uis/pyqt-fluent-widgets/examples/gallery/` —— 窗口 / 导航 / 设置页 / 对话框的**视觉与结构参考**（GPL-3.0，**只看不用**）。
  - `uis/modern-web-guidance/skills/modern-web-guidance/guides/ui-components/` —— 表格与表单错误就近（对应本产品"出处面板就近展示字段错误"）、空态与错态写法。
  - `uis/ant-design/components/table/` —— 表格密度、粘性表头、数值右对齐的具体写法。
  - `uis/govuk-frontend/packages/govuk-frontend/src/govuk/components/error-summary/` —— 错误汇总锚定与就近提示（对应"待人工补"清单）。
  - `uis/shadcn-ui/apps/v4/content/docs/components/radix/` —— 七态的具体样子与焦点环写法。
  - `uis/oil-ui/references/visual-review.md` —— 截图评审协议。
  - `uis/ui-ux-pro-max-skill/.claude/skills/ui-ux-pro-max/data/ux-guidelines.csv` —— 120 条规则抽查。
- **与 `uis/UI_BASELINE.md` 的偏离项及理由**：

  | 偏离 | 理由 |
  |---|---|
  | 无 **390px** 视口档 | 桌面常驻工具，不跑在手机；离线内网 PC 场景。最低档以 `1024×768` 覆盖。 |
  | 无 `prefers-reduced-motion` 媒体查询 | Qt 不支持媒体查询；以 `CF_UI_REDUCED_MOTION=1` + 设置项把四个时长令牌置 0 实现**等价降级**。 |
  | 主色由生成底稿 `#0891B2` 改深为 `#0E7490` | 生成底稿配白字对比度 3.68:1，低于基线正文 4.5:1 要求；改后 5.37:1。 |
  | 取消第二强调绿 `#16A34A` | 基线「主色只一个」「语义色不得挪用为装饰」；绿色让位 `success #067647`。 |
  | 图表库**不引入** | 基线第七节的图表规范服务于统计图；本产品无统计图需求，引入只增加体积与模板感。 |
  | **无偏离项**：令牌先行 / 一屏一个主角 / 七态齐备 / 语义四色 / 表格用 `QTableView` / SVG 图标 / 高 DPI / 深浅色 / 动效令牌 / 导出 —— **全部遵守**。 |

---
