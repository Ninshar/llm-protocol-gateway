"""Render terminal-style PNG evidence images from the real run logs.

The content is read directly from evidence/q1_phase*.log and q2_phase*.log;
this script only adds a window frame, command prompt, colours, and wrapping.
"""

from __future__ import annotations

import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

CHAPTER_DIR = Path(__file__).resolve().parents[1]
EVIDENCE_DIR = CHAPTER_DIR / "evidence"
OUTPUT_DIR = EVIDENCE_DIR / "screenshots"

SCALE = 2
WIDTH = 1600
BG = "#0a101d"
WINDOW = "#0d1524"
TITLEBAR = "#111b2d"
BORDER = "#233149"
TEXT = "#d9e3f0"
MUTED = "#8ea4bf"
CYAN = "#5eead4"
BLUE = "#7dd3fc"
GREEN = "#86efac"
YELLOW = "#fde68a"
PURPLE = "#d8b4fe"
PINK = "#f9a8d4"
DIM = "#64748b"

FONT_REG = r"C:\Windows\Fonts\msyh.ttc"
FONT_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_MONO = r"C:\Windows\Fonts\consola.ttf"

PROMPT = r"PS C:\Users\linxia\Documents\dsh\llm-protocol-gateway\chapter-04>"

SHOTS = [
    {
        "output": "q1_1_memory_write.png",
        "log": "q1_phase1_write.log",
        "title": "第一题 ① 建库并写入项目长期记忆",
        "command": r"py -m scripts.q1_memory_phase init",
        "badge": "独立进程 Phase 1",
    },
    {
        "output": "q1_2_memory_fresh_session.png",
        "log": "q1_phase2_fresh.log",
        "title": "第一题 ② 全新进程读取并核对记忆",
        "command": r"py -m scripts.q1_memory_phase fresh",
        "badge": "独立进程 Phase 2",
    },
    {
        "output": "q1_3_memory_migration_update.png",
        "log": "q1_phase3_update.log",
        "title": "第一题 ③ 迁移测试并更新旧记录",
        "command": r"py -m scripts.q1_memory_phase migrate",
        "badge": "独立进程 Phase 3",
    },
    {
        "output": "q2_1_index_build.png",
        "log": "q2_phase1_build.log",
        "title": "第二题 ① 两路索引建库与分块样例",
        "command": r"py scripts\q2_rag_demo.py",
        "badge": "Phase 1 / 3",
    },
    {
        "output": "q2_2_query_and_answer.png",
        "log": "q2_phase2_compare.log",
        "title": "第二题 ② 三路检索对比与带来源回答",
        "command": r"py scripts\q2_rag_demo.py",
        "badge": "Phase 2 / 3",
    },
    {
        "output": "q2_3_updated_answer.png",
        "log": "q2_phase3_update.log",
        "title": "第二题 ③ 改为 20 分钟后的重建与回答",
        "command": r"py scripts\q2_rag_demo.py",
        "badge": "Phase 3 / 3",
    },
]


def font(path: str, size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, int(size * SCALE), index=0)


def color_for(line: str, context: str) -> tuple[str, str]:
    stripped = line.strip()
    if not stripped:
        return TEXT, context
    if stripped.startswith("=") or stripped.startswith("---"):
        return DIM, context
    if stripped.startswith("[PHASE"):
        return CYAN, context
    if stripped == "[ANSWER]":
        return YELLOW, "answer"
    if stripped == "[CITED SOURCES]":
        return PURPLE, "citations"
    if stripped == "[SAMPLE CHUNK]":
        return BLUE, "sample"
    if stripped.startswith("[HYBRID AFTER UPDATE]"):
        return YELLOW, "hits"
    if context == "answer" and line.startswith("  ") and not stripped.startswith("["):
        return "#f8fafc", context
    if context == "citations" and re.match(r"^\s*\[E\d+\]", line):
        return PURPLE, context
    if context == "sample" and line.startswith("  |"):
        return "#b8c7dc", context
    if context == "hits" and re.match(r"^\s*[1-5]\.", line):
        return "#dbeafe", context
    if stripped.startswith(("[SAVED]", "[DONE]", "[VALIDATED]", "[RELOAD OK]", "[BUILD DONE]", "[UPDATE DONE]")):
        return GREEN, "plain"
    if stripped.startswith(("[VERIFY]", "[CHECK]", "[RUN RESULT]", "[UPDATED]", "[MIGRATED]", "[MIGRATE]", "[REINDEX]", "[MEMORY]", "[ENTRY]", "[DOCS]", "[RESTART]")):
        return GREEN if stripped.startswith(("[VERIFY]", "[CHECK]")) else BLUE, "plain"
    if stripped.startswith(("[QUESTION]", "[EVIDENCE]", "[MODEL]", "[RUN]", "[READ]", "[OPEN]", "[FIND]", "[RESET]", "[EDIT]", "[REBUILD]", "[RECEIVED]")):
        return BLUE, "plain"
    if stripped.startswith(("[SOURCE", "[VALUE]", "[PROJECT]", "[STATE]", "[LAST RUN]", "[BM25]", "[RELOAD]", "[RRF]")):
        return "#a5b4fc", "plain"
    if stripped.startswith(("[SPLITTER]", "[EMBEDDING]", "[CORPUS]")):
        return CYAN, "plain"
    if stripped.startswith("[ANSWER]"):
        return YELLOW, "plain"
    if stripped.startswith("[CITED SOURCES]"):
        return PURPLE, "plain"
    if re.match(r"^\s*\d+\.", line) and context in {"plain", "hits"}:
        return TEXT, context
    if "passed" in stripped and ("in " in stripped or "warnings" in stripped or stripped == "5 passed"):
        return GREEN, "plain"
    if stripped.startswith(".....") or "[100%]" in stripped:
        return DIM, "plain"
    if stripped.startswith("  - "):
        return "#cbd5e1", "plain"
    if stripped.startswith("PS "):
        return MUTED, "plain"
    if "passed" in stripped or "DONE" in stripped:
        return GREEN, "plain"
    return TEXT, "plain"


def wrap_pixels(text: str, font_obj: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    if not text:
        return [""]
    if font_obj.getlength(text) <= max_width:
        return [text]
    leading = re.match(r"^\s*", text).group(0)
    content = text[len(leading) :]
    continuation = leading + "  "
    lines: list[str] = []
    first = True
    while content:
        prefix = leading if first else continuation
        avail = max_width - font_obj.getlength(prefix)
        # Find the longest prefix that fits in the available width.
        lo, hi = 1, len(content)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font_obj.getlength(content[:mid]) <= avail:
                lo = mid
            else:
                hi = mid - 1
        cut = max(1, lo)
        if cut < len(content):
            window = content[max(0, cut - 24) : cut]
            break_positions = [m.start() for m in re.finditer(r"[\s/\\|·，、；;]", window)]
            if break_positions:
                offset = break_positions[-1] + 1
                candidate = max(0, cut - 24) + offset
                if candidate >= max(1, cut // 2):
                    cut = candidate
        lines.append((prefix + content[:cut]).rstrip())
        content = content[cut:].lstrip()
        first = False
    return lines or [""]


def render(shot: dict) -> Path:
    log_path = EVIDENCE_DIR / shot["log"]
    if not log_path.exists():
        raise FileNotFoundError(f"run log is missing: {log_path}")
    raw_lines = log_path.read_text(encoding="utf-8").splitlines()
    regular = font(FONT_REG, 20)
    bold = font(FONT_BOLD, 20, bold=True)
    title_font = font(FONT_BOLD, 21, bold=True)
    small_font = font(FONT_REG, 16)
    prompt_font = font(FONT_MONO, 22)

    inner_width = WIDTH * SCALE - 96 * SCALE
    wrapped: list[tuple[str, str, bool]] = []
    context = "plain"
    for raw in raw_lines:
        color, context = color_for(raw, context)
        is_heading = raw.strip().startswith(("[PHASE", "[QUESTION]")) or raw.strip() in {
            "[ANSWER]",
            "[CITED SOURCES]",
            "[SAMPLE CHUNK]",
            "[HYBRID AFTER UPDATE]",
        }
        selected = bold if is_heading else regular
        for piece in wrap_pixels(raw, selected, inner_width):
            wrapped.append((piece, color, is_heading))

    line_height = 30 * SCALE
    titlebar_height = 60 * SCALE
    pad_x = 38 * SCALE
    prompt_height = 38 * SCALE
    gap = 20 * SCALE
    window_top = 22 * SCALE
    content_height = sum(line_height for _ in wrapped) + prompt_height + gap + 26 * SCALE
    window_height = titlebar_height + pad_x + content_height + pad_x
    height = window_top + window_height + 22 * SCALE

    canvas = Image.new("RGB", (WIDTH * SCALE, height), BG)
    draw = ImageDraw.Draw(canvas)
    # Soft accent strip on the far left gives the frame a little depth.
    draw.rounded_rectangle(
        (12 * SCALE, window_top, 26 * SCALE, window_top + window_height),
        radius=7 * SCALE,
        fill="#1d4ed8",
    )
    box = (28 * SCALE, window_top, WIDTH * SCALE - 28 * SCALE, window_top + window_height)
    draw.rounded_rectangle(box, radius=17 * SCALE, fill=WINDOW, outline=BORDER, width=2 * SCALE)
    draw.rounded_rectangle(
        (box[0], box[1], box[2], box[1] + titlebar_height),
        radius=17 * SCALE,
        fill=TITLEBAR,
    )
    draw.rectangle(
        (box[0], box[1] + titlebar_height - 18 * SCALE, box[2], box[1] + titlebar_height),
        fill=TITLEBAR,
    )
    draw.line(
        (box[0], box[1] + titlebar_height, box[2], box[1] + titlebar_height),
        fill=BORDER,
        width=2 * SCALE,
    )
    for index, dot_color in enumerate(("#f87171", "#fbbf24", "#4ade80")):
        cx = box[0] + (38 + index * 30) * SCALE
        cy = box[1] + titlebar_height // 2
        draw.ellipse(
            (cx - 8 * SCALE, cy - 8 * SCALE, cx + 8 * SCALE, cy + 8 * SCALE),
            fill=dot_color,
        )
    draw.text(
        (box[0] + 134 * SCALE, box[1] + 16 * SCALE),
        shot["title"],
        font=title_font,
        fill="#e8eef8",
    )
    badge_width = int(draw.textlength(shot["badge"], font=small_font)) + 28 * SCALE
    badge_x = box[2] - 26 * SCALE - badge_width
    draw.rounded_rectangle(
        (
            badge_x,
            box[1] + 17 * SCALE,
            badge_x + badge_width,
            box[1] + 47 * SCALE,
        ),
        radius=15 * SCALE,
        fill="#172338",
        outline="#2b3c58",
        width=1 * SCALE,
    )
    draw.text(
        (badge_x + 14 * SCALE, box[1] + 18 * SCALE),
        shot["badge"],
        font=small_font,
        fill=MUTED,
    )

    y = box[1] + titlebar_height + pad_x
    prompt_width = draw.textlength(PROMPT + " ", font=prompt_font)
    command_text = shot["command"]
    command_font = font(FONT_MONO, 22)
    # If the command is too long, keep the complete command by using a smaller
    # font rather than clipping an actual run command.
    while prompt_width + command_font.getlength(command_text) > inner_width and command_font.size > 24:
        command_font = ImageFont.truetype(FONT_MONO, command_font.size - 2, index=0)
    draw.text((pad_x + 16 * SCALE, y + 2 * SCALE), PROMPT, font=prompt_font, fill=MUTED)
    draw.text(
        (pad_x + 16 * SCALE + prompt_width, y + 2 * SCALE),
        command_text,
        font=command_font,
        fill="#f8fafc",
    )
    y += prompt_height + gap

    for text_line, color, is_heading in wrapped:
        draw.text(
            (pad_x + 16 * SCALE, y),
            text_line,
            font=bold if is_heading else regular,
            fill=color,
        )
        y += line_height

    final = canvas.resize((WIDTH, height // SCALE), Image.Resampling.LANCZOS)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    output_path = OUTPUT_DIR / shot["output"]
    final.save(output_path, "PNG", optimize=True)
    return output_path


def main() -> int:
    for shot in SHOTS:
        path = render(shot)
        print(f"rendered {path.relative_to(CHAPTER_DIR)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
