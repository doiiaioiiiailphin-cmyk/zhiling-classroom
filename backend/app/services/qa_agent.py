from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
import logging
from pathlib import Path
import re
import time
from typing import Any
from uuid import uuid4

from ..errors import AppError
from ..providers.http import UpstreamRejected
from ..providers.llm import (
    LLMClientAdapter,
    ToolCall,
    ToolSpec,
    Turn,
)
from ..repository import Repository
from ..schemas import (
    AppSettings,
    ChatArtifactItem,
    ChatMessage,
    ChatWorkflowStep,
    ThinkingLevel,
    Workspace,
)
from .attachments import extract_material_text
from .sandbox import SandboxManager, SandboxWorkspace
from .sandbox.guard import truncate_text

logger = logging.getLogger(__name__)

TOTAL_AGENT_TIMEOUT_SECONDS = 300
CODE_FENCE_SPLIT_RE = re.compile(r"(```[\s\S]*?```)")
MD_LINK_RE = re.compile(r"(!?\[[^\]]*\])\(([^)\s]+)(?:\s+\"([^\"]*)\")?\)")

QA_TOOL_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="list_files",
        description="列出沙盒工作区目录中的文件。可用于查看 inputs/、inputs/attachments/、work/、outputs/ 下的参考资料与上传原件（请使用相对路径）。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "相对沙盒根目录的路径，如 '.'、'inputs'、'inputs/attachments'、'outputs'。",
                }
            },
            "required": [],
        },
    ),
    ToolSpec(
        name="read_file",
        description="读取沙盒中文件的内容。支持文本/JSON/代码文件，以及自动解析 PPTX/DOCX/XLSX/PDF 的结构化文本摘要。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "相对沙盒根目录的文件路径，如 'inputs/manifest.json' 或 'inputs/attachments/slides.pptx'。",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "最多返回字符数，默认 16000。",
                },
            },
            "required": ["path"],
        },
    ),
    ToolSpec(
        name="write_file",
        description="向沙盒 work/ 或 outputs/ 目录写入脚本、Markdown、HTML、CSV 等文本文件（自动创建父目录；须使用相对路径）。写入或更新 outputs/ 的文件会自动发布。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "目标相对路径（必须在 work/ 或 outputs/ 下），例如 'work/build_slides.py' 或 'outputs/visualizer.html'。",
                },
                "content": {
                    "type": "string",
                    "description": "完整的文件 UTF-8 文本内容。",
                },
            },
            "required": ["path", "content"],
        },
    ),
    ToolSpec(
        name="run_python",
        description="在隔离沙盒中运行 Python 代码。具体可用办公/绘图库见系统提示词（常见包括 python-pptx、python-docx、openpyxl、pypdf、fpdf2、matplotlib、Pillow、pandas、lxml）。禁止 subprocess、os.system 或 pip install，默认断网；脚本内必须使用相对路径（inputs/...、work/...、outputs/...）；matplotlib 已预配置 Agg 后端与中文字体。所有最终交付物请写入 outputs/。",
        parameters={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "要执行的完整 Python 脚本。",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "单步超时时间（秒，5~120），默认 30。",
                },
            },
            "required": ["code"],
        },
    ),
    ToolSpec(
        name="run_command",
        description="在沙盒内执行受限单条安全指令：允许 ls, find, cat, head, tail, grep, wc, stat, mkdir, touch, cp, mv, rm, zip, unzip, pwd, echo, python；若本机安装 LibreOffice 或 pdftoppm，还可执行 `soffice --headless --convert-to pdf|png --outdir <dir> <file>` 或 `pdftoppm -png <input.pdf> <output_prefix>`。所有路径须为相对路径，禁止 &&、||、;、|、> 等 shell 管道与组合运算符。",
        parameters={
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "要执行的单条安全指令，例如 'ls -l outputs'。",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "单步超时时间（秒，5~120），默认 30。",
                },
            },
            "required": ["command"],
        },
    ),
    ToolSpec(
        name="publish_artifact",
        description="显式发布 work/ 或 outputs/ 中的产物，或更新已生成产物的标题/类型。注意：写入 outputs/ 的新文件会自动发布；仅当需要自定义展示标题 title、从 work/ 发布文件、显式将 HTML 微应用设为 kind=\"widget\"（建议先写到 work/xxx.html 再调用本工具，避免先以源码卡片自动发布），或覆盖更新 outputs/ 后手动指定元数据时调用。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件相对路径，例如 'outputs/lecture_review.pptx' 或 'work/interactive_widget.html'。",
                },
                "title": {
                    "type": "string",
                    "description": "展示给用户的友好标题。",
                },
                "kind": {
                    "type": "string",
                    "enum": ["auto", "image", "file", "html", "widget"],
                    "description": "产物类型，默认 auto；无框生成式交互微应用设 widget，源码示范网页设 html。",
                },
            },
            "required": ["path"],
        },
    ),
]


def _tool_step_title(name: str, args: dict[str, Any]) -> str:
    match name:
        case "list_files":
            p = str(args.get("path") or ".")
            return f"查看工作区目录 {p}"
        case "read_file":
            p = Path(str(args.get("path") or "")).name or str(args.get("path") or "文件")
            return f"读取文件 {p}"
        case "write_file":
            p = str(args.get("path") or "文件")
            return f"写入文件 {p}"
        case "run_python":
            return "运行 Python 计算与生成脚本"
        case "run_command":
            cmd = str(args.get("command") or "").strip().split(" ", 1)[0]
            return f"执行指令 {cmd}" if cmd else "执行环境指令"
        case "publish_artifact":
            p = Path(str(args.get("path") or "")).name or "产物"
            return f"发布产物 {p}"
        case _:
            return f"调用工具 {name}"


def _tool_command_preview(name: str, args: dict[str, Any]) -> str | None:
    match name:
        case "run_python":
            return truncate_text(str(args.get("code") or ""), 2400)
        case "run_command":
            return truncate_text(str(args.get("command") or ""), 500)
        case "write_file":
            p = str(args.get("path") or "")
            body = str(args.get("content") or "")
            return truncate_text(f"# write {p} ({len(body)} chars)\n{body}", 1200)
        case "read_file":
            return f"read_file({args.get('path', '')})"
        case "list_files":
            return f"list_files({args.get('path', '.')})"
        case "publish_artifact":
            return f"publish_artifact({args.get('path', '')}, kind={args.get('kind', 'auto')})"
        case _:
            return None


def rewrite_markdown_artifact_urls(markdown: str, artifacts: list[ChatArtifactItem]) -> str:
    """Resolve sandbox-relative image/file Markdown paths into authenticated session artifact URLs."""
    if not markdown or not artifacts:
        return markdown

    lookup: dict[str, ChatArtifactItem] = {}
    for art in artifacts:
        name = art.file_name
        candidates = (
            name,
            f"outputs/{name}",
            f"./outputs/{name}",
            f"/workspace/outputs/{name}",
            f"sandbox:/outputs/{name}",
            f"work/{name}",
            f"./work/{name}",
            f"/workspace/work/{name}",
        )
        for cand in candidates:
            lookup[cand] = art
            lookup[cand.lower()] = art

    def replace_match(match: re.Match[str]) -> str:
        prefix = match.group(1)
        raw_target = match.group(2).strip().strip("<>").strip("\"'")
        title_part = f' "{match.group(3)}"' if match.group(3) else ""
        normalized = raw_target.replace("\\", "/")
        matched = lookup.get(normalized) or lookup.get(normalized.lower()) or lookup.get(Path(normalized).name)
        if not matched:
            return match.group(0)
        is_image = prefix.startswith("!")
        resolved = matched.url if (is_image or matched.kind == "image") else matched.download_url
        return f"{prefix}({resolved}{title_part})"

    parts = CODE_FENCE_SPLIT_RE.split(markdown)
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            continue
        parts[idx] = MD_LINK_RE.sub(replace_match, part)
    return "".join(parts)


GENERATIVE_UI_PROMPT_GUIDE = """【Generative UI（生成式界面）与图表/HTML 规范】
0. **主动配图与图例原则（无需等用户要求，该配图就主动画）**：
   - 当逻辑图、数据图表、交互模型或示意图能让课堂概念一眼看懂时，**无需用户明确说“画图/做交互”**，主动在正文合适位置嵌入 **1 个**精炼的可视化区块（克制边界：简单查词、一句话确认、纯闲聊或无需图示的场景不要硬塞；单次回答通常只配 1 个核心图例）：
     1) **逻辑链 / 因果链 / 流程图 / 架构图 / 数据流 / 时序图 / 状态转移 / 树与概念关系图** → **必须主动使用图表工具 ` ```mermaid `**（或 ` ```genui ` 内的 `diagram` 节点）。**严禁用 `custom-svg` 手绘方框、箭头、因果链、流程图或架构图**。
     2) **数值对比 / 趋势 / 占比 / 复杂度增长** → 主动插无框 ` ```genui ` `chart`（多序列自动显示图例，或显式设置 `showLegend: true`；**严禁用 `custom-svg` 手绘统计图**）。
     3) **参数实时联动与几何/物理示意**（如温度 $T$、缩放因子 $\\sqrt{d_k}$、仪表盘、函数曲线、几何角度） → 主动插 `custom-svg` + `slider` / `segmented` 交互联动图例。
     4) **多概念横向对比 / 关键指标总结** → 主动用 `table` 或 `metric` 呈现，替代大段纯文字罗列。
1. 严格区分四条互不混用的渲染轨道：
   - **逻辑图表（```mermaid）**：所有逻辑链、因果链、流程图、系统架构、数据流、时序图、状态机、类/ER/思维导图等，**一律使用原生 Mermaid 图表工具**，前端自动渲染为双色调极简无框矢量图并正确排版连线与箭头（也可在 ` ```genui ` 内用 `diagram` 节点组合）。支持 `flowchart LR` / `flowchart TD`、`sequenceDiagram`、`stateDiagram-v2`、`classDiagram`、`erDiagram`、`mindmap`：
     * **语法安全铁律**：节点文本只要包含括号 `()`、冒号 `:`/`：`、斜杠 `/`、引号或换行，**必须用双引号包裹**，例如 `A["同源硬件架构\nAI 承担翻译改写"] --> B["GitHub 众包\n约 1 万个 PR"]`；严禁在节点标签中写 `<br>`/`<b>` 等原始 HTML 标签；每行标签精简（≤12 字/行）；因对话栏宽度有限，因果链、流程图、多步逻辑与带连线文字的图表默认优先使用 `flowchart TD`（自上而下，字号清晰不缩小），仅当只有 2~3 个极简短节点且无长边标签时才用 `flowchart LR`；可用 `style C fill:#111827,stroke:#111827,color:#FFFFFF` 突出核心结论节点。
   - **HTML 代码示范（```html）**：仅当用户明确索要 HTML/网页源码、或示范网页代码时使用（前端自动呈为“默认预览、可切回源码”的简洁卡片）。必须离线自包含（禁用外链 CDN/请求），内容高度紧凑，**严禁设置 `100vh` 或 `min-height:100vh`**。
   - **Generative UI（```genui）**：对话内嵌交互控件、关键指标、结构化图表、表格、图标栅格、选项卡、轮播与参数联动 SVG 的**默认首选**；**完全无外框**，采用双色调极简风（白/浅灰底 + `#111827` 深墨 + `#3B82F6`/`#4B9BFF` 蓝色强调）。
   - **自由画布兜底（```genui-html）**：仅当确需 `<canvas>` 或逐帧物理模拟、超出 JSON 能力时使用。以无框透明沙盒 iframe 渲染并启用严格离线 CSP（`default-src 'none'`，禁止外链 `<script>`/`<link>`/`fetch` 和外链 `<img>`）。页面自动注入内置样式类与变量：`.ui-card`、`.ui-title`、`.ui-label`、`.ui-metric`、`.ui-divider`、`.ui-btn`（`.ui-btn-primary`/`.ui-btn-accent`/`.ui-btn-secondary`/`.ui-btn-ghost`）、`.ui-input`、`.ui-seg`/`.ui-seg-item`（`.active`）、`input[type="range"].ui-slider`、CSS 变量 `--ui-accent`/`--ui-ink`/`--ui-muted-ink`/`--ui-border`，以及内置图标函数 `window.zhilingIcon(name, size)` / `<i data-icon="name"></i>`（支持 19 个图标：`house`, `search`, `settings`, `user`, `clock`, `calendar`, `check`, `play`, `pause`, `refresh-cw`, `sparkles`, `download`, `chevron-down`, `chevron-right`, `trending-up`, `cpu`, `gauge`, `lightbulb`, `info`）。保持页面高度紧凑（`80~700px`），**严禁设置 `100vh`**。
2. ```genui 声明式 JSON 严格 Schema（非法字段会导致 Zod 校验失败并退化为源码显示）：
   - 顶层格式：`{"version":"1.0","state":{"k":标量初值},"root":{...}}`。必须为严格 JSON（无注释、无尾逗号）；`state` 中所有初值**必须是标量**（`string | number | boolean`），严禁数组、对象或 `null`。
   - 布局节点：`card` (`padding?:"sm"|"md"|"lg"`, `children`), `stack` (`direction?:"vertical"|"horizontal"`, `gap?:"sm"|"md"|"lg"`, `align?:"start"|"center"|"end"|"stretch"`, `justify?:"start"|"center"|"end"|"between"`, `wrap?:bool`, `children`), `grid` (`columns?:1|2|3|4|5`, `gap?`, `children`), `divider`, `tabs` (`bind?`, `defaultValue?`, `items:[{value,label,children}]`), `carousel` (`items:[{title?,subtitle?,children?}]`)
   - 展示与图标：`heading` (`text`, `level?:1|2|3`), `text` (`text`, `tone?:"default"|"muted"|"accent"`, `size?:"sm"|"md"|"lg"`, `weight?:"normal"|"medium"|"semibold"`), `metric` (`value: string|number`, `unit?`, `label?`, `align?:"left"|"center"`), `badge` (`text`, `tone?:"neutral"|"blue"|"green"|"amber"`), `callout` (`text`, `title?`, `icon?`, `tone?:"neutral"|"blue"`), `icon` (`name`, `size?`, `label?`), `icon-grid` (`columns?:3|4|5`, `items:[{name,label?}]`), `table` (`columns:[{key,label,align?:"left"|"center"|"right"}]`, `rows:[{colKey: string|number|boolean|null}]` — 每行必须是按键索引的对象，严禁二维数组), `math` (`latex` 不带 `$`/`$$` 且 JSON 中反斜杠双写 `\\`, `display?:bool`), `image` (`src` 仅能填工具返回的 `/api/v1/sessions/...` 真实地址，**勿在 JSON 代码块中填 `outputs/...`**，代码块内地址不会重写；支持 `alt?`, `caption?`, `maxHeight?`)
   - 预置 Lucide 图标名（kebab-case）：`house`, `search`, `settings`, `user`, `heart`, `star`, `download`, `upload`, `folder`, `file-text`, `calendar`, `clock`, `music`, `headphones`, `camera`, `monitor`, `smartphone`, `globe`, `terminal`, `code`, `github`, `bell`, `shield`, `database`, `wifi`, `cpu`, `battery`, `cloud`, `map-pin`, `sparkles`, `gauge`, `lightbulb`, `trending-up`, `calculator`, `book-open`, `brain`, `atom`, `sigma`, `flask-conical`, `layers`, `zap`, `target`, `check-circle`, `alert-circle`, `refresh-cw`, `play`, `pause`
   - 交互控件精确字段名：
     * `button`: 必须用 `label`（**不要写 `text`**）, `variant?:"primary"|"accent"|"secondary"|"ghost"`, `icon?`, `action?: {"type":"setState","key":"k","value":标量} | {"type":"toggle","key":"k"} | {"type":"increment","key":"k","delta":1,"min":0,"max":100} | {"type":"reset"} | {"type":"sendPrompt","prompt":"..."}`
     * `input`: `bind`（必填）, `label?`, `placeholder?`, `inputType?:"text"|"number"`
     * `segmented` / `select`: `bind`（必填）, `label?`, `options:[{"value":"字符串","label":"名称"}]`（`value` **必须为字符串**，严禁数字或纯字符串数组；`select` 另支持 `placeholder?`）
     * `slider`: `bind`（必填）, `label?`, `min?`, `max?`, `step?`, `unit?`, `showValue?:bool`
     * `checkbox` / `switch`: `label`（必填）, `bind`（必填，布尔状态）
     * `date-picker`: `bind`（必填）, `label?`, `placeholder?`
   - 结构化图表 `chart`：`chartType:"line"|"bar"|"area"|"pie"|"scatter"|"radar"`, `title?`, `height?`（160~420）, `xKey?`（默认 `"name"`）, `data:[{...}]`（键值严格为 `string | number`，禁用 `null`/`boolean`）, `series:[{key,label?,color?}]`（必填数组）, `showLegend?:bool`。**图表默认无外框，切勿外包 `card`**。`chart` 的 `data` 为静态数据；若需随滑块实时变化图形，请改用 `custom-svg` 或 `genui-html`。
   - 结构化逻辑图 `diagram`：`{"type":"diagram","title?":"标题","code":"flowchart LR\nA[\"起点\"] --> B[\"终点\"]"}`（无外框，底层使用 Mermaid 引擎；独立逻辑图优先直接输出 ` ```mermaid `，仅在需要与 `tabs`/`stack`/`callout` 组合时用 `diagram` 节点）。
   - 自定义矢量 `custom-svg` 与 `{{expr}}` 表达式：`{"type":"custom-svg","viewBox":"0 0 320 180","svg":"..."}`，仅用内联表现属性（`<style>`、`<script>`、`<animate>`、`onclick`、`href` 会被过滤删除）。**严禁用 `custom-svg` 手绘流程图、因果链、方框连线架构图或统计图表（必须分别用 ` ```mermaid `/`diagram` 或 `chart`）；`custom-svg` 仅限仪表盘、几何/物理示意图或随滑块实时变化的矢量图形。**`{{expr}}` 可用于文本、标签、`metric` 与 `custom-svg`，支持四则/比较/逻辑/三元运算符、`PI` 及函数 `round(x,d)`, `fixed(x,d)`, `floor`, `ceil`, `abs`, `min`, `max`, `sqrt`, `pow`, `sin`, `cos`, `tan`, `log`, `exp`, `clamp(x,lo,hi)`, `len`。**严禁调用 JS 方法（如 `x.toFixed(1)` 会求值为空串），必须改写为 `fixed(x, 1)`**！
   - 标准极简示例（直接复用其字段结构）：
     * 逻辑/因果链（直接用 Mermaid，不要手写 SVG）：
       ```mermaid
       flowchart TD
           A["同源硬件架构\nAI 承担翻译改写"] -->|"移植周期 年→天"| B["GitHub 众包\n约 1 万个 PR"]
           B --> C["分支裂变\nWin 约 3000 个"]
           style C fill:#111827,stroke:#111827,color:#FFFFFF
       ```
     * 联动微卡片（几何/数值参数调节）：
       ```genui
       {"version":"1.0","state":{"dk":64,"mode":"pre"},"root":{"type":"card","children":[{"type":"custom-svg","viewBox":"0 0 240 90","svg":"<rect x='20' y='34' width='{{clamp(dk * 1.5, 12, 200)}}' height='22' rx='11' fill='#3B82F6'/><text x='120' y='78' text-anchor='middle' font-size='14' fill='#111827'>√d_k = {{fixed(sqrt(dk), 1)}}</text>"},{"type":"slider","label":"维度 d_k","bind":"dk","min":16,"max":128,"step":16},{"type":"stack","direction":"horizontal","justify":"between","wrap":true,"children":[{"type":"segmented","bind":"mode","options":[{"value":"pre","label":"Pre-LN"},{"value":"post","label":"Post-LN"}]},{"type":"button","label":"重置","variant":"secondary","action":{"type":"reset"}}]}]}}
       ```
     * 无框图表：
       ```genui
       {"version":"1.0","root":{"type":"chart","chartType":"bar","title":"各层耗时 (ms)","xKey":"name","data":[{"name":"L1","ms":12},{"name":"L2","ms":18}],"series":[{"key":"ms","label":"耗时"}]}}
       ```
3. **极简美学与反“小字病”铁律**：
   - 严禁在 UI 组件内堆砌解释性小字、状态角标墙、免责声明或密集长段说明！详细讲解写在组件外的普通 Markdown 正文中。
   - 组件内只放短标题、核心大数字与精炼控件标签（尽量 ≤8 个字），保持大留白与清晰字号层级；严禁编造外部 `https://` 图片链接。
"""


_MANIFEST_FILE_LABELS: dict[str, str] = {
    "transcriptJson": "分段转写 JSON",
    "transcriptMarkdown": "分段转写 Markdown",
    "highlightsJson": "重点术语表",
    "studyNote": "本课精编笔记",
    "stickyNotes": "随堂便签记录",
}


class QaAgentOrchestrator:
    """Multi-step agentic workflow runner for Classroom Live QA with pluggable sandbox execution."""

    def __init__(self, repo: Repository, sandbox: SandboxManager):
        self.repo = repo
        self.sandbox = sandbox
        self._cancel_events: dict[str, asyncio.Event] = {}

    def cancel(self, session_id: str) -> bool:
        evt = self._cancel_events.get(session_id)
        if evt is not None:
            evt.set()
            return True
        return False

    def build_agent_system_prompt(self, base_system: str, settings: AppSettings, manifest: dict) -> str:
        status = self.sandbox.status(settings.qa_sandbox)
        pkg_list = ", ".join(status.installed_packages) if status.installed_packages else "Python 标准库"
        lo_tip = (
            "本机已检测到 LibreOffice，可将输出的 `.pptx` / `.docx` 用 `run_command(\"soffice --headless --convert-to pdf --outdir work outputs/xxx.pptx\")` 转为 PDF 验证版式。"
            if status.libreoffice_available
            else "生成 PPTX/DOCX/PDF 后，请务必用 Python 重新打开读取幻灯片/段落数和文本长度做完整性自检。"
        )
        raw_files = manifest.get("files") if isinstance(manifest.get("files"), dict) else None
        mounted_items: list[str] = []
        if raw_files:
            for key, rel_path in raw_files.items():
                if not rel_path:
                    continue
                label = _MANIFEST_FILE_LABELS.get(str(key), str(key))
                mounted_items.append(f"`{rel_path}`（{label}）")
        else:
            mounted_items.extend([
                "`inputs/transcript.json`（分段转写 JSON）",
                "`inputs/transcript.md`（分段转写 Markdown）",
                "`inputs/highlights.json`（重点术语表）",
            ])
        if "`inputs/manifest.json`" not in " ".join(mounted_items):
            mounted_items.append("`inputs/manifest.json`（工作区清单）")
        mounted_files_str = "、".join(mounted_items)

        attachments = manifest.get("attachments") or []
        att_lines = (
            "\n".join(
                f"  - `{a['sandboxPath']}` ({a['fileName']}, {a['sizeBytes']} bytes)"
                for a in attachments[:20]
            )
            or "  - 当前暂无用户上传附件"
        )

        if status.active_backend == "unavailable":
            env_section = (
                "2. 当前运行环境：未就绪（本地与 Docker 沙盒均不可用，本次无法执行 `run_python` 或需要 Python 的命令）。"
                "请勿重复调用会失败的代码工具；可使用 `list_files`/`read_file` 查阅资料，或直接用 Markdown / Generative UI 解答，"
                "若任务必须产出文档或图表，请明确提示用户在「设置 → AI 进阶功能」中启用运行环境。"
            )
        else:
            net_mode = "允许联网" if settings.qa_sandbox.allow_network else "默认断网"
            env_section = (
                f"2. 当前可用运行环境：{status.active_backend}（{net_mode}；可用库：{pkg_list}）。"
                "注意 `run_python` 禁用 `subprocess`/`os.system`/`pip install`，且 `matplotlib` 已预配置 `Agg` 后端与中文字体。"
                f"{lo_tip}"
            )

        already_has_genui = GENERATIVE_UI_PROMPT_GUIDE in base_system
        genui_section = (
            "4. 解答原理、流程、趋势对比或参数规律时，应主动依据上文《Generative UI（生成式界面）与图表/HTML 规范》在正文合适位置嵌入精炼图例（逻辑图用 ` ```mermaid `，控件/统计图用 ` ```genui `），无需等用户额外要求，严禁用 `custom-svg` 手绘逻辑图/流程图，切勿自创非法字段或破坏结构。"
            if already_has_genui
            else f"4. 解答原理、流程、趋势对比或参数规律时，请主动遵循下列规范嵌入 ` ```mermaid ` 逻辑图或 ` ```genui ` 交互可视化（无需等用户要求）：\n{GENERATIVE_UI_PROMPT_GUIDE}"
        )

        return (
            f"{base_system}\n\n"
            "【高级工作流与隔离沙盒能力说明】\n"
            "1. 你拥有一个与本课堂绑定的安全隔离沙盒，**当前工作目录即为沙盒根目录**，可执行多步思考与工具调用"
            "（**所有工具参数与 Python 读写必须使用相对路径** `inputs/...`、`work/...`、`outputs/...`，切勿使用 `/workspace/...` 或宿主机绝对路径，否则将被沙盒拦截）：\n"
            f"   - `inputs/`（只读）：当前已挂载 {mounted_files_str}。\n"
            f"   - 用户上传的原始文档与图片位于：\n{att_lines}\n"
            "   - `work/`（可读写）：放置临时脚本与中间文件。\n"
            "   - `outputs/`（可读写，自动发布区）：所有需要让用户下载的文件（`.pptx`/`.docx`/`.xlsx`/`.pdf`/`.csv`/`.zip`）、图表图片（`.png`/`.jpg`）或 HTML 页面请输出到 `outputs/`。\n"
            f"{env_section}\n"
            "3. 编辑/生成文档或 PPTX 工作流规范：\n"
            "   - 第一步先用 `read_file` 或 `run_python` 探查输入材料结构或课堂记录，明确分页与视觉规范；\n"
            "   - 用 `run_python` 编写美观清晰的文档/PPT（统一配色、明确字号层级、避免文字溢出框外；`matplotlib` 绘图建议 `dpi=180` 并将结果保存到 `outputs/*.png`）；\n"
            "   - 若脚本报错，读取 `stderr` 自主修复后重跑，切勿凭空编造成功结果；\n"
            "   - 写入 `outputs/` 的新文件或覆盖更新后的产物都会**自动发布**；仅当需要自定义标题 `title`、从 `work/` 发布产物，或将交互微应用发布为无框 `kind=\"widget\"`（建议先写入 `work/xxx.html` 再调用 `publish_artifact(\"work/xxx.html\", kind=\"widget\")`）时再调用 `publish_artifact`。\n"
            "   - 在回复 Markdown 正文中引用图表或文件链接时请写 `![说明](outputs/xxx.png)` 或 `[下载课件](outputs/xxx.pptx)`，系统会自动重写为安全访问地址（代码块与 JSON 内路径不会重写）。\n"
            f"{genui_section}\n"
            "5. 如果用户的问题只是常规课堂答疑、无需执行代码或生成文件时不必强行调用工具，但仍应按视觉原则在回答中主动配出有帮助的 ` ```mermaid ` 逻辑图或 ` ```genui ` 交互图例。"
        )

    async def _execute_tool(
        self,
        workspace: SandboxWorkspace,
        name: str,
        raw_args_json: str,
        *,
        settings: AppSettings,
        cancel_event: asyncio.Event,
        published_artifacts: dict[str, ChatArtifactItem],
        registered_rels: set[str],
        name_to_artifact_id: dict[str, str] | None = None,
    ) -> tuple[bool, str, str | None, int | None, int, list[ChatArtifactItem]]:
        started = time.perf_counter()
        try:
            args = json.loads(raw_args_json or "{}")
            if not isinstance(args, dict):
                args = {}
        except ValueError as exc:
            return False, f"参数 JSON 解析失败：{exc}", f"参数无效：{exc}", 1, 1, []

        sb_cfg = settings.qa_sandbox
        newly_emitted: list[ChatArtifactItem] = []
        if name_to_artifact_id is None:
            name_to_artifact_id = {art.file_name.lower(): art_id for art_id, art in published_artifacts.items()}

        def collect_artifact(art: ChatArtifactItem):
            key = art.file_name.lower()
            old_id = name_to_artifact_id.get(key)
            if old_id is not None and old_id != art.id:
                published_artifacts.pop(old_id, None)
            if art.id not in published_artifacts:
                published_artifacts[art.id] = art
                name_to_artifact_id[key] = art.id
                newly_emitted.append(art)

        try:
            if name == "list_files":
                target = workspace.resolve_path(str(args.get("path") or "."), write=False)
                if not target.exists():
                    return False, f"目录不存在：{args.get('path')}", "目录不存在", 1, 1, []
                if target.is_file():
                    st = target.stat()
                    text = f"{workspace.rel_posix(target)} ({st.st_size} bytes)"
                    return True, text, text, 0, int((time.perf_counter() - started) * 1000), []
                lines = []
                for entry in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    if entry.name == ".tmp":
                        continue
                    if entry.is_dir():
                        lines.append(f"[DIR]  {workspace.rel_posix(entry)}/")
                    else:
                        lines.append(f"[FILE] {workspace.rel_posix(entry)} ({entry.stat().st_size} bytes)")
                out = "\n".join(lines) or "(空目录)"
                return True, out, truncate_text(out, 1200), 0, int((time.perf_counter() - started) * 1000), []

            if name == "read_file":
                rel = str(args.get("path") or "")
                max_chars = max(500, min(40000, int(args.get("max_chars") or 16000)))
                target = workspace.resolve_path(rel, write=False)
                if not target.is_file():
                    return False, f"文件不存在：{rel}", "文件不存在", 1, 1, []
                suffix = target.suffix.lower()
                raw = await asyncio.to_thread(target.read_bytes)
                if suffix in (".pptx", ".docx", ".xlsx", ".pdf", ".zip"):
                    text = extract_material_text(target.name, "", raw)[:max_chars]
                elif suffix in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                    text = f"[图片文件] {target.name}，大小 {len(raw)} bytes"
                else:
                    text = raw.decode("utf-8", errors="replace")[:max_chars]
                return True, text, truncate_text(text, 1200), 0, int((time.perf_counter() - started) * 1000), []

            if name == "write_file":
                rel = str(args.get("path") or "")
                content = str(args.get("content") or "")
                before = workspace.snapshot_outputs()
                target = workspace.resolve_path(rel, write=True)
                data = content.encode("utf-8")
                workspace.ensure_quota(len(data))
                await asyncio.to_thread(lambda: (target.parent.mkdir(parents=True, exist_ok=True), target.write_bytes(data)))
                changed = workspace.diff_outputs(before)
                for crel in changed:
                    try:
                        art = await workspace.register_output_artifact(self.repo, crel)
                        registered_rels.add(crel)
                        collect_artifact(art)
                    except AppError:
                        pass
                msg = f"已写入 {workspace.rel_posix(target)} ({len(data)} bytes)"
                return True, msg, msg, 0, int((time.perf_counter() - started) * 1000), newly_emitted

            if name == "run_python":
                code = str(args.get("code") or "")
                if not code.strip():
                    return False, "Python 代码为空", "代码为空", 1, 1, []
                req_timeout = int(args.get("timeout_seconds") or sb_cfg.step_timeout_seconds)
                step_cfg = sb_cfg.model_copy(update={"step_timeout_seconds": max(5, min(120, req_timeout))})
                res = await self.sandbox.execute_python(
                    workspace,
                    self.repo,
                    code,
                    settings=step_cfg,
                    cancel_event=cancel_event,
                    already_registered=None,
                )
                for art in res.new_artifacts:
                    collect_artifact(art)
                summary_parts = [f"exit_code={res.exit_code}, duration={res.duration_ms}ms"]
                if res.stdout:
                    summary_parts.append(f"STDOUT:\n{res.stdout}")
                if res.stderr:
                    summary_parts.append(f"STDERR:\n{res.stderr}")
                if res.new_artifacts:
                    summary_parts.append(
                        "GENERATED_OUTPUTS:\n" + "\n".join(
                            f"- {a.file_name} ({a.kind}, {a.size_bytes} bytes, url={a.url})"
                            for a in res.new_artifacts
                        )
                    )
                combined = "\n\n".join(summary_parts)
                preview = truncate_text((res.stdout + ("\n" + res.stderr if res.stderr else "")).strip() or f"exit_code={res.exit_code}", 1600)
                return res.ok, combined, preview, res.exit_code, res.duration_ms, newly_emitted

            if name == "run_command":
                cmd = str(args.get("command") or "").strip()
                if not cmd:
                    return False, "指令为空", "指令为空", 1, 1, []
                req_timeout = int(args.get("timeout_seconds") or sb_cfg.step_timeout_seconds)
                step_cfg = sb_cfg.model_copy(update={"step_timeout_seconds": max(5, min(120, req_timeout))})
                res = await self.sandbox.execute_command(
                    workspace,
                    self.repo,
                    cmd,
                    settings=step_cfg,
                    cancel_event=cancel_event,
                    already_registered=None,
                )
                for art in res.new_artifacts:
                    collect_artifact(art)
                summary_parts = [f"exit_code={res.exit_code}, duration={res.duration_ms}ms"]
                if res.stdout:
                    summary_parts.append(f"STDOUT:\n{res.stdout}")
                if res.stderr:
                    summary_parts.append(f"STDERR:\n{res.stderr}")
                combined = "\n\n".join(summary_parts)
                preview = truncate_text((res.stdout + ("\n" + res.stderr if res.stderr else "")).strip() or f"exit_code={res.exit_code}", 1600)
                return res.ok, combined, preview, res.exit_code, res.duration_ms, newly_emitted

            if name == "publish_artifact":
                rel = str(args.get("path") or "")
                title = str(args.get("title") or "").strip() or None
                kind_override = str(args.get("kind") or "auto")
                art = await workspace.register_output_artifact(
                    self.repo, rel, title=title, kind_override=kind_override,
                )
                resolved_rel = workspace.rel_posix(workspace.resolve_path(rel, write=False))
                registered_rels.add(resolved_rel)
                collect_artifact(art)
                text = json.dumps(
                    {
                        "id": art.id,
                        "kind": art.kind,
                        "fileName": art.file_name,
                        "url": art.url,
                        "downloadUrl": art.download_url,
                        "sizeBytes": art.size_bytes,
                    },
                    ensure_ascii=False,
                )
                return True, text, f"已发布 {art.file_name} ({art.size_bytes} bytes)", 0, int((time.perf_counter() - started) * 1000), newly_emitted

            return False, f"未知工具：{name}", f"未知工具：{name}", 1, 1, []
        except AppError as err:
            return False, err.message, err.message, 1, int((time.perf_counter() - started) * 1000), newly_emitted
        except Exception as exc:
            return False, f"工具执行异常：{exc}", str(exc), 1, int((time.perf_counter() - started) * 1000), newly_emitted

    async def stream_chat(
        self,
        *,
        session_id: str,
        question: str,
        attachment_ids: list[str] | None,
        ref_count: int,
        base_system: str,
        turns: list[Turn],
        ws: Workspace,
        attachment_rows: list[tuple[Any, str]],
        model: LLMClientAdapter,
        model_id: str,
        thinking_level: ThinkingLevel,
        settings: AppSettings,
        capacity: asyncio.Semaphore,
        direct_fallback_fn: Callable[[], AsyncIterator[dict]],
    ) -> AsyncIterator[dict]:
        cancel_event = asyncio.Event()
        self._cancel_events[session_id] = cancel_event

        sb_ws = self.sandbox.workspace(session_id)
        manifest = await sb_ws.sync_session_inputs(ws, attachment_rows)
        agent_system = self.build_agent_system_prompt(base_system, settings, manifest)

        max_steps = max(4, min(24, settings.qa_sandbox.max_steps))
        workflow_steps: list[ChatWorkflowStep] = []
        published_artifacts: dict[str, ChatArtifactItem] = {}
        name_to_artifact_id: dict[str, str] = {}
        registered_rels: set[str] = set()
        thinking_parts: list[str] = []
        content_parts: list[str] = []
        loop_turns = list(turns)
        deadline = time.monotonic() + TOTAL_AGENT_TIMEOUT_SECONDS
        step_counter = 0

        try:
            for round_idx in range(max_steps):
                if cancel_event.is_set():
                    break
                if time.monotonic() >= deadline:
                    content_parts.append("\n\n> 已达到单次工作流最长运行时间上限，以上为当前阶段成果。")
                    yield {"type": "content", "delta": "\n\n> 已达到单次工作流最长运行时间上限，以上为当前阶段成果。"}
                    break

                round_thinking: list[str] = []
                round_sig_parts: list[str] = []
                round_content: list[str] = []
                round_tool_calls: list[ToolCall] = []

                try:
                    async with capacity:
                        async for delta in model.stream_with_tools(
                            model_id,
                            agent_system,
                            loop_turns,
                            QA_TOOL_SPECS,
                            session_id=session_id,
                            thinking=thinking_level,
                        ):
                            if cancel_event.is_set():
                                break
                            if delta.kind == "thinking":
                                thinking_parts.append(delta.text)
                                round_thinking.append(delta.text)
                                yield {"type": "thinking", "delta": delta.text}
                            elif delta.kind == "thinking_signature":
                                round_sig_parts.append(delta.text)
                            elif delta.kind == "content":
                                if round_idx > 0 and not round_content and content_parts and not content_parts[-1].endswith("\n\n"):
                                    sep = "\n\n"
                                    content_parts.append(sep)
                                    round_content.append(sep)
                                    yield {"type": "content", "delta": sep}
                                content_parts.append(delta.text)
                                round_content.append(delta.text)
                                yield {"type": "content", "delta": delta.text}
                            elif delta.kind == "tool_call" and delta.tool_call is not None:
                                round_tool_calls.append(delta.tool_call)
                except (UpstreamRejected, AppError) as err:
                    # Graceful downgrade on step 1 if model endpoint rejects `tools`
                    if (
                        round_idx == 0
                        and not workflow_steps
                        and not content_parts
                        and (
                            isinstance(err, UpstreamRejected) and err.upstream_status in (400, 422)
                            or isinstance(err, AppError) and err.code == "TOOLS_UNSUPPORTED"
                        )
                    ):
                        logger.info("Provider rejected native tools; falling back to direct stream: %s", err)
                        async for frame in direct_fallback_fn():
                            yield frame
                        return
                    raise

                if cancel_event.is_set():
                    break

                if not round_tool_calls:
                    break

                loop_turns.append(
                    Turn(
                        role="assistant",
                        content="".join(round_content),
                        tool_calls=tuple(round_tool_calls),
                        thinking="".join(round_thinking).strip() or None,
                        thinking_signature="".join(round_sig_parts) or None,
                    )
                )

                for tc in round_tool_calls:
                    if cancel_event.is_set():
                        break
                    step_counter += 1
                    try:
                        parsed_args = json.loads(tc.arguments_json or "{}")
                        if not isinstance(parsed_args, dict):
                            parsed_args = {}
                    except ValueError:
                        parsed_args = {}

                    step_id = f"step_{step_counter}_{uuid4().hex[:6]}"
                    cmd_preview = _tool_command_preview(tc.name, parsed_args)
                    running_step = ChatWorkflowStep(
                        id=step_id,
                        index=step_counter,
                        title=_tool_step_title(tc.name, parsed_args),
                        tool_name=tc.name,
                        status="running",
                        command_preview=cmd_preview,
                    )
                    yield {"type": "workflow_step", "step": running_step.wire()}
                    yield {
                        "type": "tool_start",
                        "stepId": step_id,
                        "toolName": tc.name,
                        "commandPreview": cmd_preview or "",
                    }

                    ok, tool_result_text, out_preview, exit_code, duration_ms, new_arts = await self._execute_tool(
                        sb_ws,
                        tc.name,
                        tc.arguments_json,
                        settings=settings,
                        cancel_event=cancel_event,
                        published_artifacts=published_artifacts,
                        registered_rels=registered_rels,
                        name_to_artifact_id=name_to_artifact_id,
                    )

                    for art in new_arts:
                        yield {"type": "artifact", "artifact": art.wire()}

                    finished_step = ChatWorkflowStep(
                        id=step_id,
                        index=step_counter,
                        title=running_step.title,
                        tool_name=tc.name,
                        status="done" if ok else "error",
                        command_preview=cmd_preview,
                        output_preview=out_preview,
                        exit_code=exit_code,
                        duration_ms=duration_ms,
                    )
                    workflow_steps.append(finished_step)
                    yield {
                        "type": "tool_output",
                        "stepId": step_id,
                        "outputPreview": out_preview or "",
                        "exitCode": exit_code,
                        "durationMs": duration_ms,
                    }
                    yield {"type": "workflow_step", "step": finished_step.wire()}

                    loop_turns.append(
                        Turn(
                            role="tool",
                            content=truncate_text(tool_result_text, 16_000),
                            tool_call_id=tc.id,
                            tool_name=tc.name,
                        )
                    )
            else:
                # Hit max tool rounds cleanly: ask model for final user-facing synthesis without tools
                if not cancel_event.is_set():
                    synth_turns = [
                        *loop_turns,
                        Turn("user", "你已达到最大工具执行步数，请立即基于以上所有工具结果给用户写出完整、清晰的最终总结并说明所有产出文件。"),
                    ]
                    async with capacity:
                        async for delta in model.stream(
                            model_id,
                            agent_system,
                            synth_turns,
                            session_id=session_id,
                            thinking=thinking_level,
                        ):
                            if cancel_event.is_set():
                                break
                            if delta.kind == "thinking":
                                thinking_parts.append(delta.text)
                                yield {"type": "thinking", "delta": delta.text}
                            elif delta.kind == "content":
                                content_parts.append(delta.text)
                                yield {"type": "content", "delta": delta.text}

            artifacts_list = list(published_artifacts.values())
            raw_answer = "".join(content_parts).strip()

            if cancel_event.is_set():
                if not raw_answer and not artifacts_list and not workflow_steps:
                    yield {"type": "content", "delta": "已停止当前回答。"}
                    raw_answer = "已停止当前回答。"
                else:
                    suffix = "\n\n> 已手动停止后续步骤。"
                    raw_answer = (raw_answer + suffix).strip()
                    yield {"type": "content", "delta": suffix}

            if not raw_answer and artifacts_list:
                raw_answer = "已完成处理并生成以下文件，点击下方卡片即可预览或下载。"
                yield {"type": "content", "delta": raw_answer}

            if not raw_answer:
                raise AppError(502, "PROVIDER_INVALID_RESPONSE", "供应商未返回有效回答内容")

            rewritten_answer = rewrite_markdown_artifact_urls(raw_answer, artifacts_list)
            thinking_text = "".join(thinking_parts).strip() or None
            saved: ChatMessage = await self.repo.save_chat(
                session_id,
                question,
                rewritten_answer,
                ref_count,
                thinking=thinking_text,
                attachment_ids=attachment_ids,
                workflow_steps=workflow_steps or None,
                artifacts=artifacts_list or None,
            )
            yield {"type": "done", "data": saved.wire()}
        finally:
            self._cancel_events.pop(session_id, None)
