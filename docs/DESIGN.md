# 设计系统：病案首页智能填报

本文件是界面层的施工依据。**令牌先行**：颜色、字号、间距、圆角、阴影、动效时长一律在
`design-system/default/tokens.json` 里定义，界面代码不写裸色值与裸字号。

- 真源：`design-system/default/tokens.json`（唯一可编辑的令牌文件）
- 模板：`theme.qss`（含占位符的样式表模板，由 `theme.py` 渲染后注入）
- 注入器：`theme.py`（`apply_theme(app)`）；包内调用入口 `frontpage_fill.ui.theming.apply_theme`
- 硬约束：`uis/UI_BASELINE.md`（冲突时以基线为准）
- 体检：`python3 ../cf_ui_ref.py --audit .`（error 必须为 0）
- 风格底稿（生成器原稿）：`design-system/default/MASTER.md`

## 一、令牌分层

| 层 | 组 | 作用 | 谁在用 |
|----|----|------|--------|
| 颜色 | `color.*` | 中性灰阶 + 主色 + 语义四色 | QSS 全部控件 |
| 颜色 | `color.*`（深色） | 深色配色的独立令牌，不靠反相 | `themes.dark` 覆盖层 |
| 字体 | `font.family / font.size / font.weight / font.line-height` | 中文系统字体栈、字号阶梯、字重 | 全文 |
| 间距 | `space.*` | 4 为基数、8 为主格 | 内边距、外边距、栅格 |
| 圆角 | `radius.*` | sm 4 / md 6 / lg 8 | 控件与卡片 |
| 描边 | `stroke.*` | hairline 1px / focus 2px | 分隔线、焦点环 |
| 阴影 | `shadow.*` | 三级抬升 | Web 导出与浮层 |
| 动效 | `duration.*` / `easing.*` | 四档时长 120 / 180 / 240 / 320ms | 面板进出、按钮按下、视图切换 |
| 尺寸 | `size.*` | 控件高、行高、表头高、侧栏宽、图标尺寸 | 布局 |
| 透明度 | `opacity.*` | 禁用态、遮罩 | 浮层 |

### 颜色（浅色为默认）

| 角色 | 值 | 用在哪 |
|------|-----|--------|
| 主色 primary | `#0E7490` | 主按钮、选中态、焦点环、进度条 |
| 主色悬停 / 按下 | `#0B6376` / `#085264` | 按钮交互态 |
| 主色浅底 / 浅边 | `#E6F2F5` / `#A9D2DB` | 行悬停、浅色标签、边框 |
| 页面底 / 卡片底 | `#F7F8F8` / `#FFFFFF` | 窗口与卡片分层（靠 hairline 与轻阴影，不靠大色块） |
| 分隔线 / 强分隔线 | `#E3E7EA` / `#CFD6DA` | 表格线、分栏线 |
| 正文 / 次要 / 占位 | `#1A1F24` / `#5B6670` / `#98A2AC` | 文本三级层次 |
| danger | `#B42318` | 违规、取材失败、必须处理 |
| warning | `#B54708` | 待确认、临界 |
| success | `#067647` | 已采纳、已闭环 |
| info | `#175CD3` | 口径提示、说明 |

语义四色**只用于状态**，不挪作装饰；状态含义不靠颜色单独承载，必须同时有图标或文字
（色盲用户分不出红绿）。深色配色的同名令牌在 `themes.dark` 里另给一套值。

### 字号阶梯与字重

| 令牌 | 值 | 用在哪 |
|------|-----|--------|
| `font.size.2xs` | 11px | 图表轴标签、角标 |
| `font.size.xs` | 12px | 表头、辅助说明 |
| `font.size.sm` | 13px | 表格正文、紧凑列表 |
| `font.size.base` | 14px | 正文、表单、按钮 |
| `font.size.lg` | 16px | 区块标题 |
| `font.size.xl` | 20px | 页面小节标题 |
| `font.size.2xl` / `3xl` | 26px / 32px | 页面主标题、概览数字 |

字重只用 400 / 500 / 600（700 以上在中文里会糊）。行高：标题 1.25、正文 1.5、表格 1.35、数字卡片 1.1。
字体走中文系统栈（苹方 / 鸿蒙 Sans / 思源黑体 / 微软雅黑），不引入需联网加载的字体 —— 院内网出不去。

## 二、控件覆盖清单

`theme.qss` 覆盖 32 类控件，其中下列为主界面直接用到的：

| 控件 | 覆盖内容 |
|------|---------|
| QMainWindow / QWidget / QDialog | 底色、字族、字号、选中色 |
| QLabel | title / section / hint / danger / warning / success / info / muted 角色 |
| QPushButton / QToolButton | 默认 / 悬停 / 按下 / 焦点 / 禁用 + primary / danger / ghost 变体 + busy 态 |
| QLineEdit / QTextEdit / QSpinBox / QComboBox | 同上五态 + error / success 校验态 + placeholder |
| QCheckBox / QRadioButton | 指示器边框、悬停、选中、禁用 |
| QTableView / QHeaderView / QTableCornerButton | 表头粘性、行悬停、选中、斑马纹、数值列 |
| QTreeView / QListWidget | 行悬停与选中 |
| QTabWidget / QTabBar | 标签页选中下划线与禁用态 |
| QProgressBar | 取材进度条 |
| QScrollBar | 细滚动条与悬停加深 |
| QStatusBar | 底栏与分隔线 |
| QMenu / QMenuBar | 托盘与菜单项 |
| QToolTip | 深底反白提示 |
| QSplitter | 拖拽把手与悬停高亮 |
| QGroupBox | 分组标题浮于上边框 |
| QFrame | card 变体与 empty / error / loading 状态容器 |
| QSystemTrayIcon | 托盘图标本身不吃 QSS（走 SVG 资源），托盘菜单沿用 QMenu 规则 |

## 三、七态映射

| 状态 | 承载方式 | 视觉表现 |
|------|---------|---------|
| 默认 | 基础规则 | 表面底 + hairline 边 |
| 悬停 | `:hover` | 底色转浅灰，边框转深灰 |
| 按下 | `:pressed` | 底色转 sunken，边框转主色浅边 |
| 焦点可见 | `:focus` | 2px 主色焦点环（宽度固定为 `stroke.focus`，换色不换粗细，按下时布局不跳） |
| 禁用 | `:disabled` | 文字转禁用灰、底色转 alt、边框转透明 |
| 加载 | `busy="true"` / `state="loading"` / QProgressBar | 按钮转灰不可点；状态容器浅蓝底蓝边；进度条主色填充（不定长，阶段文案在旁边） |
| 空与错 | `state="empty"` / `state="error"` | 空态虚线浅灰框；错态实线红框 + 浅红底 + 文字说明 + **可点的恢复动作** |

任务 44 补齐的两处：**分页条**（`#Pager`，页码文案 + 翻页图标按钮）与
**状态条**（`#StateBanner`，图标 + 标题 + 说明 + 动作区）也走同一批令牌；
分页条在行数不足一页时整体隐藏（不占一行没用的东西）。

交互态与状态容器都用**同一批令牌**，不存在「截图好看、点起来不一样」。
`specimen` 属性是给令牌核验截图用的状态固化开关（见 `theme.qss` 注释），交互本身仍走伪类。

## 四、图标

- 来源：**Lucide**（ISC 许可，24×24 线性图标，stroke 2、圆头圆角）。
- 存放：`assets/icons/*.svg`（浅色描边）与 `assets/icons/dark/*.svg`（深色描边）。
  深色配色下由 `ui/icons.py` 按当前配色取同名文件（缺深色那一份时回落浅色，
  两份都没有才报错）。
- **禁止把 emoji 当图标**（这是「像 demo」的最强信号）；也禁止 PNG 缩放与 Qt 内置方块图标。
- 图标与文字并排留 `space.1` 间距；尺寸走 `size.icon-sm / md / lg`。

### 图标库清单（任务 44 扩充 · 17 个图标 × 浅色 / 深色 = 34 个文件）

| 图标 | 用在哪 | 语气 → 令牌 |
|------|--------|------------|
| `inbox` | 空态状态条 | neutral → `color.text-secondary` |
| `loader` | 加载态状态条 | info → `color.info` |
| `alert-triangle` | 错态状态条 / 托盘待重投提醒 | danger → `color.danger` |
| `info` | 提示性说明 | info → `color.info` |
| `check` / `check-circle` | 已采纳 / 成功 | success → `color.success` |
| `folder-open` | 导入病历包 | brand → `color.primary` |
| `refresh-cw` | 重试取材 | brand → `color.primary` |
| `download` | 导出三件套 | neutral → `color.text-secondary` |
| `send` | 提交首页 | brand → `color.primary` |
| `search` | 检索 | neutral → `color.text-secondary` |
| `file-text` | 病历包 | neutral → `color.text-secondary` |
| `clipboard-list` | 审计行 | neutral → `color.text-secondary` |
| `chevron-left` / `chevron-right` | 分页翻页 | neutral → `color.text-secondary` |
| `chevron-down` | 下拉箭头 | neutral → `color.text-secondary` |
| `tray` | 托盘常驻图标 | brand → `color.primary` |

**描边色一律从令牌取**：`scripts/build_icons.py` 读 `design-system/default/tokens.json`
的语义色，深浅两套由配色覆盖给出 —— 图标色板与界面色板**同一份口径**，
改一次主色，图标跟着改。重新生成与校验：

```bash
python3 scripts/build_icons.py          # 生成（幂等）
python3 scripts/build_icons.py --check  # 校验清单与产物逐字节一致
```

**许可**：Lucide 采用 ISC 许可，允许在自有产品中再分发与修改，只需保留许可声明；
本项目保留该声明于本节。图标加载器 `ui/icons.py` 在**图标缺失时抛
`IconMissingError`**（列出可用图标），绝不画一个空白方块糊弄过去。

## 四之二、主屏四态与托盘（任务 43）

主屏在同一时刻只亮**一个**状态横幅；三态横幅常驻在字段表格上方，切换状态
**不改变三栏宽度**（1024 宽下不塌）。

| 形态 | 承载方式 | 视觉表现 |
|------|---------|---------|
| 空 | `QFrame[state="empty"]` | 虚线浅灰框 + 「尚未导入住院病历包」+ 下一步动作 |
| 加载 | `QFrame[state="loading"]` | 浅蓝底蓝边 + 当前阶段 + 「窗口不卡」说明 |
| 错 | `QFrame[state="error"]` | 实线红框 + 浅红底 + **错误码** + 原因 + 三条恢复路径（重试取材 / 切确定性方案 / 人工处理） |
| 满数据 | 无横幅 | 表格有行；「导出三件套」按钮启用（ghost 变体） |

### 四之二之一、三态组件化（任务 44）

任务 43 的三态是「写给人看的文字」；任务 44 把它升级成**能动手的组件**
（`ui/states.py`）：

| 组件 | 图标 | 必须给的东西 | 动作接在哪 |
|------|------|------------|-----------|
| `EmptyBanner` | `inbox` | 说明 + **「导入病历包…」按钮** | `import_requested` → 打开目录选择器 |
| `LoadingBanner` | `loader` | 阶段文案 + **不定长进度条** | 阶段取自 `STAGE_CHAIN`，与托盘同源 |
| `ErrorBanner` | `alert-triangle` | 错误码 + 原因 + **三条可点恢复路径** | `recovery_requested` → 重试 / 切确定性方案 / 人工处理 |

三条纪律：

1. **状态条里的动作按钮一律 ghost** —— 主按钮留给头部，一屏一个主角：
   没导入病历包时「导入病历包」是 primary；导入后它降为 ghost，
   主按钮让给确认条里的「确认本字段」；
2. **恢复路径是按钮不是文字** —— 错态给出「重试取材 / 切确定性方案 / 人工处理」
   三个真能点的动作；「切确定性方案」只跑 `DETERMINISTIC_TOOLS` 白名单里的
   不调模型的工具，模型不可达时不会再去撞一次注定失败的调用；
3. **图标缺失当场报错** —— 见上节 `IconMissingError`。

### 四之二之二、表格分页（任务 44）

uis/UI_BASELINE.md 要求表格「超过 200 行分页或虚拟滚动」。本项目选**分页**
（`ui/pagination.py`）：候选字段是「一页一屏、逐条确认」的工作面，
虚拟滚动会让人得数滚动条才知道确认到第几条。

- 门槛 `PAGE_THRESHOLD = 200`，每页 `PAGE_SIZE = 200`；
- 分页条文案「第 X / Y 页 · 共 N 条」，首页禁用「上一页」、末页禁用「下一页」；
- 翻页按钮用 `chevron-left` / `chevron-right` 图标（不用箭头字符，更不用 emoji）；
- 行数不足一页时**分页条整个藏起来**，不占一行没用的东西；
- 行集合分三层：`_source_rows`（全量）→ `_all_rows`（筛选后）→ `_rows`（当前页），
  「只看未确认字段」可来回开关（关掉要能把行放回来）。

托盘（`ui/tray.py`）：

- 阶段进度写在提示气泡与菜单「当前阶段：…」里（阶段链取自
  `state/order_state.STAGE_CHAIN`，与状态栏同一份口径）；
- `pending_ack`（提交超时）时图标换成 `alert-triangle` 并弹出提醒气泡 ——
  超时待重投与平台拒收是两回事，提醒语写「待重投」不写「提交失败」；
- 菜单提供「打开主窗口」与「重投住院号 ×× 的首页提交」；
- **系统没有托盘时不停产品**：托盘只保留内部状态，窗口照常可用。

## 五、动效与降级

| 令牌 | 时长 | 用在哪 |
|------|------|--------|
| `duration.1` | 120ms | 按钮、开关、勾选 |
| `duration.2` | 180ms | 悬停、展开、提示 |
| `duration.3` | 240ms | 面板进出、弹窗 |
| `duration.4` | 320ms | 视图切换 |

动效**只留三处**：按钮按下位移 1px、面板进出、视图切换。其余保持静态。
Web 端等价物是 `@media (prefers-reduced-motion: reduce)`；Qt 没有媒体查询，
等价开关是环境变量 `CF_UI_REDUCE_MOTION=1`，`theme.py` 会把四档时长整体置 0，只保留状态色变化。

## 六、表格与数值对齐

核查类产品的主界面是表格：表头粘性、行悬停高亮、选中态与悬停态可区分、数值列右对齐。
Qt 的 QSS 没有 CSS `tabular-nums`，等价做法是数值列套等宽数字字体
（`theme.numeric_font()`，取 `font.family.mono` + `font.size.sm`），保证列内小数点与位数对齐。

## 七、装配与自检

```bash
# 1. 校验令牌与模板能完整渲染（缺令牌会列出缺失项并以退出码 1 结束）
python3 theme.py --check

# 2. 打印渲染后的 QSS / 导出 Web 版 tokens.css
python3 theme.py --print
python3 theme.py --export-css

# 3. 深色配色
python3 theme.py --theme dark --print

# 4. 令牌层渲染核验（真跑 Qt 控件并截图）
python3 scripts/capture_theme_specimen.py

# 5. 界面体检
python3 ../cf_ui_ref.py --audit .
```

渲染核验截图落在 `docs/screenshots/`：
`theme-tokens-01-control-states.png`（控件七态）、`theme-tokens-02-table-and-semantic.png`
（字段表格与语义四色）。这两张是**令牌层的真实渲染**，不是设计稿；
主屏四态（满数据 / 空态 / 错态 / 加载态）的界面截图在任务 47 采集。

## 八、失败处理

| 场景 | 表现 | 处理方式 |
|------|------|---------|
| 令牌文件不存在 | `ThemeError: 令牌文件不存在：<路径>` | 修 `CF_UI_TOKENS` 或还原文件 |
| 令牌文件不是合法 JSON | `ThemeError: 令牌文件不是合法 JSON` | 依提示修文件 |
| 配色名不存在 | `ThemeError: 配色不存在：<名>；可用配色：light, dark` | 改 `CF_UI_THEME` |
| 模板占位符找不到对应令牌 | `ThemeError: 令牌缺失，无法渲染主题：<清单>` | 按清单补令牌 |
| 模板文件缺失 | `ThemeError: 主题模板不存在：<路径>` | 还原 `theme.qss` |

任何一种失败都**直接抛错终止**，不静默退回 Qt 默认皮肤 —— 默认皮肤正是「像半成品」的最大来源。
