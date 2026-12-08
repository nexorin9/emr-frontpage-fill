# 实测截图索引

> 全部截图均为**真实运行截图**（真起 Qt 控件 `grab()` 所得，非设计稿、非概念图）。
> README「概念 / 实测对照」小节只放发布态六张；这里给全量清单与每张的取证方式。

采集脚本一律真跑：

| 脚本 | 产出 | 取证方式 |
|------|------|----------|
| `python3 scripts/capture_release_screenshots.py` | `release-01…06` | 真实形态病历包 `tests/fixtures/case_pack_demo` 跑真实取材编排后取屏 |
| `python3 scripts/capture_theme_specimen.py` | `theme-tokens-01/02` | 令牌层真实渲染（控件七态 / 语义四色） |
| `python3 scripts/capture_skeleton.py` | `skeleton-01/02` | 主屏骨架真实渲染（空态 + 表格结构） |
| `python3 scripts/capture_ui_states.py` | `states-01…05` | 七态真实渲染（空 / 加载 / 错 / 满数据 / 托盘） |
| `python3 scripts/capture_ui_polish.py` | `polish-01…05` | 界面细节真实渲染（分页等） |
| `python3 scripts/capture_confirm_wiring.py` | `confirm-01…03` | 确认接线真实渲染 |
| `python3 scripts/capture_anchor_replay.py` | `anchor-01…03` | 出处回放真实渲染（两步路径 / 高亮 / 锚点漂移） |
| `python3 scripts/capture_tristate.py` | `tristate-01/02` | 三态同屏真实渲染 |

---

## 发布态六张（README 引用这组）

### `release-01-ready-candidates-1280x800.png` · 主屏满数据

四栏候选（主要诊断 / 其他诊断 / 主要手术 / 离院方式）全部来自真实病历包，
每行给出取值状态、出处文书与置信；下方是逐条确认区。

### `release-02-empty-no-case-pack.png` · 空态

还没导入住院病历包，中栏给下一步动作「导入病历包…」（点击真的打开目录选择器），
左栏同时说明病历包也可以直接从资源管理器拖进窗口。

### `release-03-loading-extracting.png` · 加载态

取材在后台线程池里跑（截图时取材线程仍在跑，`controller.busy=True`），
阶段进度条 + 阶段文案与状态栏、托盘同一口径；取材期间窗口不卡。

### `release-04-error-model-unreachable.png` · 错态

模型端点不可达时的真实降级 —— 错误码 `E5002` 与原因**取自真实降级事件**
（模型端点指向一个没人监听的端口，真跑一次拿到的），不是手写的假错误码；
三条恢复路径（重试取材 / 切确定性方案 / 人工处理）是三个能点的按钮。

### `release-05-ready-candidates-1024x768.png` · 1024 宽一档

三栏不塌；中栏字段表保持列宽（不压缩数值列），窄屏下横向滚动查看右侧两列。

### `release-06-submit-ready-confirmed.png` · 提交就绪态

四栏逐条确认之后（「确认」列全是「采纳」，统计行显示「已确认 4 / 候选 4」），
右上角的「提交首页」才可用 —— 按钮的可用状态是**逐栏推进**的，不是导入完就亮。

---

## 令牌层

### `theme-tokens-01-control-states.png` · 控件七态

默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错七态同屏，颜色全走令牌。

### `theme-tokens-02-table-and-semantic.png` · 表格与语义四色

粘性表头、行悬停、数值右对齐等宽；语义四色（success / warning / danger / info）示例。

---

## 主屏骨架

### `skeleton-01-main-empty-1024x768.png` · 1024 宽空态

真实起界面、尚未导入住院病历包，左栏与右栏给出下一步动作，1024 宽下三栏不塌。

### `skeleton-02-main-table-skeleton.png` · 字段表格骨架

粘性表头、行悬停、数值列右对齐等宽，右侧出处面板给到「文书 + 行号 + 字符区间 + 原文句」。
**图中的行是骨架样例、不是产品数据。**

---

## 七态与托盘

### `states-01-empty-no-case-pack.png` / `states-02-loading-extracting.png` / `states-03-error-model-unreachable.png`

主屏三种状态的独立取证版本（与发布态三张同源）。

### `states-04-ready-candidates-1280x800.png` · 满数据

### `states-05-tray-pending-ack.png` · 托盘待重投

系统托盘常驻 + `pending_ack` 提醒亮起（超时后待重投）。

---

## 界面细节

### `polish-01-empty-action.png` · 空态行动入口

### `polish-02-loading-progress.png` · 加载进度

### `polish-03-error-recovery.png` · 错误恢复入口

### `polish-04-ready-table.png` · 就绪表格

### `polish-05-pagination.png` · 分页

候选超过 200 行时分页：页码写清「第几页 / 共几页 / 共几条」，翻页用图标按钮；
不足一页时分页条整个收起。

---

## 确认接线

### `confirm-01-main-candidates-1280x800.png` · 主屏真实候选入表

### `confirm-02-source-viewer-highlight.png` · 原文高亮

### `confirm-03-main-1024x768.png` · 1024 宽主屏

---

## 出处回放

### `anchor-01-panel-replay-path-1280x800.png` · 两步回放路径

选中「主要诊断」后的出处面板：出处文书、行号、字符区间、原文句，以及显式摆出来的
「字段 → 出处 → 原文句」两步回放路径。

### `anchor-02-source-viewer-highlight.png` · 回跳原文高亮

点「回跳原文」后的原文窗口：锚定句高亮，区间位置与面板里给的行号、字符区间一致。

### `anchor-03-anchor-drift-notice.png` · 锚点漂移提示

原文被改写后的同一窗口：顶部明说「锚点校验失败」，**区间保持原样**（不挪到别处），
并把锚定句与当前原文一并显示，供人工核对这一栏抄的是哪句。

---

## 三态同屏

### `tristate-01-three-states-1280x800.png` · 三态同屏

主屏同时摆出三种取值状态：「取到值」「来源中确无」「取材失败」是三行三句话，
失败行选中后右侧出处面板给出**取材失败**与它该做的下一步（重试取材），状态栏给出统一口径的统计。

### `tristate-02-three-states-1024x768.png` · 1024 宽一档

三栏不塌，表格状态列与右侧面板文案不变。

---

> **诚实标注**：本目录全部为实测证据；设计意图见 `docs/concepts/visual-target.md`。
> 目标与实测**必然有差距**，本项目不生成事后效果图去抹平差距。
> 已知差距：1024 宽下中栏字段表需要横向滚动才能看到「置信 / 确认」两列（列宽优先，不压缩数值列）。
