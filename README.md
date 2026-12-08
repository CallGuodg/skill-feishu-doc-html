# feishu-doc-html-skill

把飞书云文档导出为**自包含的离线 HTML**，并把文档里的画板（board）导出为**高清矢量图**，而不是正文里的压缩预览图。

这是 WorkBuddy 的一个 Skill（`skill-feishu-doc-html`），也可作为独立 CLI 工具使用。

## 为什么需要它

飞书文档正文里嵌入的画板只是一张压缩缩略图，放大即糊。要拿到高清版本，必须绕过正文，用 `whiteboard_id` 单独走导出接口拿 SVG 或高倍率 PNG。本工具把这条链路固化成两个脚本，并处理了大量实测坑位。

| 场景 | 飞书自带导出 | 手动复制 | 本工具 |
|---|---|---|---|
| 标题/列表/表格结构 | 部分 | 差 | 保留 |
| 画板清晰度 | 压缩 | 缩略图 | 高清 SVG |
| 离线、不依赖飞书 | 是 | 否 | 是 |
| 可二次加工 | 否 | 否 | 是 |

## 能力范围

- 文档正文 → 语义化 HTML：标题层级、列表、表格、代码块、引用、待办、分割线、链接
- 文档内图片 → 下载并 base64 内联
- 内嵌表格 → 所属工作簿随文档一并导出
- **画板 → 按 `whiteboard_id` 单独导出 SVG**；官方 SVG 失败时用 `raw2svg.py` 从原始节点重建
- 输出单个 `.html`，无外链图片、无 `internal-api` 残留

非目标：不做飞书回写、不绕过权限、不还原多维表格的全部交互。

## 前置条件

1. Node 环境，飞书官方 CLI 可用：`npx @larksuite/cli@latest --version`
2. CLI 已完成授权（脚本内 `--as user` 走用户态）
3. 你自己能打开该文档——读不到的文档脚本也读不到

## 用法

两阶段，全部产物落在 `--work` 指定的目录，便于断点续跑：

```bash
# 阶段 1：采集素材（幂等，已有产物跳过，失败项重跑补齐）
python scripts/collect.py --doc "<飞书文档 URL>" --work ./work_xxx

# 阶段 2：渲染单文件 HTML
python scripts/build.py --work ./work_xxx --out "<输出>.html"
```

`build.py` 常用参数：`--title` 覆盖标题、`--no-editor` 不内嵌画板批注编辑器、`--no-toc` 不生成左侧目录。

批量重画兜底画板（官方 SVG 失败或 raw 重建需要更新时）：

```bash
python scripts/rebuild_raw.py --work ./work_xxx --dry-run   # 先看会动哪些
python scripts/rebuild_raw.py --work ./work_xxx             # 实际重画，覆盖前自动备份
```

## 输出结构

| 文件 | 内容 |
|---|---|
| `doc.json` | 文档全文块树 |
| `token2wb.json` | whiteboard token → `wb01..wbNN` 映射 |
| `wb/svg_final/wbNN.svg` | 画板矢量（含兼容修复，可直接内嵌） |
| `html_assets/img/imgNN.png` | 正文插图 |
| `html_assets/sheet/book.xlsx` | 内嵌表格所属工作簿 |
| `collect_report.json` | 采集统计、失败项、耗时 |

## 关键实现要点

- 画板必须从 `whiteboard_id` 单独导出，绝不能用正文缩略图。
- 优先 SVG；用户要位图时默认 2x，3x 复杂画板单张可达几十 MB。
- 官方 SVG 导出失败时用 `raw2svg.py` 兜底；重建后必须检查 `diag` / `tp_drop`，非 0 说明有斜穿连线或转折点丢失。
- `connector.turning_points` 是相对包围盒左上角的偏移，不是绝对坐标（判定需加浮点容差）。
- 自由端点的 `position` 是绝对坐标，吸附端点是 0~1 比例 + `snap_to`，两者必须分开处理。
- `table_uml` 状态容器的 `z_index` 常大于内部节点，白底会盖住内容，需按签名检测并改透明。
- 表格长文本先按 `\n` 拆段，放不下再逐级缩字号；料号优先保持单行。
- 中文字体按 Microsoft YaHei 估宽，别用 Arial。
- 未知块类型必须记账，不能静默丢弃。

完整坑位清单见 [`references/PITFALLS.md`](references/PITFALLS.md)。

## 目录结构

```
.
├── SKILL.md                  # Agent 可加载的技能定义
├── README.md
├── references/
│   └── PITFALLS.md           # 实测坑位与排查顺序
└── scripts/
    ├── collect.py            # 采集：doc.json / 画板 SVG / 插图 / 表格
    ├── raw2svg.py            # raw 节点 → 矢量 SVG（9 种节点 + 诊断统计）
    ├── build.py              # 组装单文件 HTML
    └── rebuild_raw.py        # 批量重画 raw 兜底画板
```

## 验证

```bash
python -m py_compile scripts/*.py
```

`raw2svg.render_board()` 返回 `(svg, stats)`，`stats` 含 `tp / tp_drop / diag / unknown`。
用真实 raw 样本回归时，四个计数应全为 0。

## 版本说明

2026-12-09：按 2026-12-08 的修复记录，把 v1.8.3～v1.8.6 的修复补入脚本：

- `raw2svg.py`：转折点相对坐标 + 浮点容差、端点分类、字宽/padding/折行修复、状态诊断、`svg`/`paint` 节点渲染、表格长文本缩字号、diag 只对真实斜穿长线计数。
- `collect.py`：raw 重建后 diag/tp_drop 告警、状态框白底透明修复，保留旧接口兼容。
- `rebuild_raw.py`：新增批量重画工具。

回归：35 份真实 raw 样本全部 `diag=0 / tp_drop=0 / unknown=0`，SVG XML 合法。

注意：这是按修复记录与 raw 样本做的**等价重建**，行为对齐但代码与原始实现非逐行相同；若原始脚本可用，以其为准。

## License

待定。公开使用前请由仓库所有者指定开源协议。
