---
name: skill-feishu-doc-html
description: 把飞书云文档导出为独立 HTML 文件，并把文档里的画板(board)导出成高清原图。当用户要求"把飞书文档存成网页/HTML""导出这篇云文档""保留画板高清图""离线归档飞书文档"时使用。
---

# 飞书文档导出为 HTML

把一篇飞书云文档转成可离线浏览的单个 HTML，画板用高清原图而不是正文里的压缩缩略图。

核心价值：飞书正文里的画板只是压缩预览快照，放大即糊；必须按 `whiteboard_id` 单独走导出接口拿 SVG 或高倍率 PNG。

## 前置检查（缺一就停）

1. `npx @larksuite/cli@latest --version` 确认官方 CLI 可用
2. CLI 已完成授权
3. 用户自己能打开该文档——读不到的文档脚本也读不到

## 实际工作流（两阶段，脚本已落盘）

### 阶段 1：采集素材

```bash
python scripts/collect.py --doc "<飞书文档 URL>" --work ./work_xxx
```

产出（全部在 `--work` 目录）：

| 文件 | 内容 |
|---|---|
| `doc.json` | 文档全文块树（含图片/画板/表格 token） |
| `token2wb.json` | whiteboard token → `wb01..wbNN` 映射 |
| `wb/svg_final/wbNN.svg` | 画板矢量（含兼容修复，可直接内嵌） |
| `html_assets/img/imgNN.png` | 正文插图，按出现顺序编号 |
| `html_assets/sheet/book.xlsx` | 内嵌表格所属工作簿 |
| `collect_report.json` | 采集报告：统计 / 失败项 / 耗时 |

该阶段幂等：已有非空产物跳过，失败项重跑补齐。

### 阶段 2：渲染 HTML

```bash
python scripts/build.py --work ./work_xxx --out "<输出>.html"
```

常用参数：`--title` 覆盖标题，`--no-editor` 不内嵌画板批注编辑器，`--no-toc` 不生成左侧目录。

脚本不读外部模板，HTML 由 `build.py` 直接生成。

## 关键实现要点（实战沉淀）

- **画板必须从 `whiteboard_id` 单独导出**，绝不能用正文缩略图。
- 优先 SVG；用户要位图时默认 2x，3x 复杂画板单张可达几十 MB。
- 官方 SVG 导出失败时用 `raw2svg.py` 兜底重建。重建后必须检查 `diag` / `tp_drop`，非 0 说明有斜穿连线或转折点丢失。
- `connector.turning_points` 是相对包围盒左上角的偏移，不是绝对坐标；自由端点的 `position` 才是绝对坐标。
- `table_uml` 状态容器的 `z_index` 常大于内部节点，白底会盖住内容；检测到纯白底 + 标题带签名时把白底改透明。
- 表格长文本要先按 `\n` 拆段，放不下再逐级缩字号；料号优先保持单行。
- 中文字体按 Microsoft YaHei 估宽，别用 Arial，否则折行"算得下、画出去"。
- 未知块类型必须记账，不能静默丢弃（`svg` / `paint` 节点曾整片丢掉）。

更完整的坑位清单见 `references/PITFALLS.md`。

## 输出约定

- 最终 HTML 必须自包含：无外链图片、无 `internal-api` 残留、无 `[画板未导出]` 占位。
- 结束时汇报：块总数、图片数、画板数、表格数、失败数、文件大小。
- 有任何块失败必须逐条列出，不能只报成功数。

## 常见失败与处理

| 现象 | 原因 | 处理 |
|---|---|---|
| 拉块返回空 | 把 wiki 链接当 docx token | 先解析真实文档标识 |
| 画板 403 | 缺少画板读权限 | 提示补权限，不要重试死循环 |
| 画板图糊 | 用了正文预览图 | 走画板导出接口 |
| 429 限流 | 批量太快 | 指数退避、单并发 |
| 图片 404 | 素材需单独鉴权 | 用带 token 的下载链路 |
| 画板大框空着 | 四种成因，见 PITFALLS | 按 `table_uml` 白底 → raw 缺 `svg/paint` → 表格截断 → 原图本来就空 的顺序排查 |

## 不要做什么

- 不要把正文画板预览图当高清图交付
- 不要为"看起来成功"跳过失败块
- 不要在用户未确认时批量导出整个知识库
- 不要把文档内容上传到第三方服务

## 脚本清单

| 脚本 | 作用 |
|---|---|
| `scripts/collect.py` | 采集：doc.json / 画板 SVG / 插图 / 表格 |
| `scripts/raw2svg.py` | raw 节点 → 矢量 SVG（9 种节点类型 + 诊断统计） |
| `scripts/build.py` | 组装单文件 HTML |
| `scripts/rebuild_raw.py` | v1.8.4 批量重画 raw 兜底画板，可重出 HTML |

## 版本说明

2026-12-09 已按 12-08 工作日志把 **v1.8.3～v1.8.6 修复补入脚本**：

- `raw2svg.py`：转折点相对坐标 + 浮点容差、端点分类、字宽/padding/折行修复、
  状态诊断（`tp / tp_drop / diag / unknown`）、`svg`/`paint` 节点渲染、
  表格长文本缩字号与料号单行、diag 只对真实斜穿长线计数。
- `collect.py`：raw 重建后 diag/tp_drop 告警、`_fix_uml_body_fill` 状态框白底透明。
- `rebuild_raw.py`：批量重画工具（新增）。

回归：35 份真实 raw 样本全部 `diag=0 / tp_drop=0 / unknown=0`，SVG XML 合法，py_compile 通过。

注意：原始 v1.8.6 脚本在另一台开发机上（目录名 `feishu-doc-html/scripts`），
本机是从 11-17 备份 + 日志描述重建的等价实现，行为一致但代码非逐行相同；若原始脚本可用，以其为准。
