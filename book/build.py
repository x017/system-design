#!/usr/bin/env python3
"""Build the System Design Primer README into a book-format PDF.

Pipeline:
  README.md -> structured markdown (parts/chapters) -> pandoc HTML
  -> book HTML (cover, colophon, TOC with page numbers) -> WeasyPrint PDF

Run with the book venv:
  ~/.local/opt/bookenv/bin/python book/build.py
"""

from __future__ import annotations

import hashlib
import html as html_lib
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

from weasyprint import CSS, HTML

BOOK = Path(__file__).resolve().parent
ROOT = BOOK.parent
SRC = ROOT / "README.md"
BUILD = BOOK / "build"
IMAGES = BUILD / "images"
OUT = BOOK / "system-design.pdf"
PANDOC = Path.home() / ".local" / "bin" / "pandoc"

# Page size, margins and typography live in style.css (@page { size: 6in 9in }).


# ---------------------------------------------------------------- helpers


def github_slug(text: str) -> str:
    """Approximate GitHub's heading anchor generation."""
    text = re.sub(r"[`*_~]", "", text.strip().lower())
    text = re.sub(r"[^\w\- ]", "", text, flags=re.UNICODE)
    return text.strip().replace(" ", "-")


def sanitize(text: str) -> str:
    return text.replace("\u2b50", "").replace("\u00a0", " ")


def fence_toggle(line: str, fence: str | None) -> str | None:
    """Track fenced code blocks. Returns the open fence marker or None."""
    m = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
    if fence is None:
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            return m.group(1)
        return None
    if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
        if not m.group(2).strip():
            return None
    return fence


def is_heading(line: str, level: int) -> bool:
    return re.match(rf"^#{{{level}}} \S", line) is not None


def tex_to_text(tex: str) -> str:
    """Flatten simple TeX math into readable plain text."""
    def wrap(s: str) -> str:
        s = s.strip()
        return s if s.startswith("(") and s.endswith(")") else f"({s})"

    for _ in range(3):  # unwrap nested \frac arguments
        tex = re.sub(
            r"\\frac\{([^{}]*)\}\{([^{}]*)\}",
            lambda m: f"{wrap(m.group(1))} / {wrap(m.group(2))}",
            tex,
        )
    tex = (
        tex.replace(r"\space", " ")
        .replace(r"\times", "×")
        .replace(r"\sim", "≈")
        .replace(r"\cdot", "·")
        .replace(r"\div", "÷")
        .replace(r"\pm", "±")
    )
    tex = re.sub(r"\\[a-zA-Z]+", "", tex)
    tex = tex.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", tex).strip()


def convert_math(lines: list[str]) -> list[str]:
    """Turn $$...$$ display math into a centered formula paragraph."""
    out: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].strip() == "$$":
            block: list[str] = []
            i += 1
            while i < len(lines) and lines[i].strip() != "$$":
                block.append(lines[i])
                i += 1
            i += 1  # closing $$
            out += ["", f'<p class="formula">{tex_to_text(" ".join(block))}</p>', ""]
            continue
        out.append(lines[i])
        i += 1
    return out


# ---------------------------------------------------------------- parsing


def parse_readme() -> tuple[list[str], list[dict]]:
    lines = convert_math(sanitize(SRC.read_text(encoding="utf-8")).splitlines())

    h1_positions: list[tuple[int, str]] = []
    fence = None
    for i, line in enumerate(lines):
        fence = fence_toggle(line, fence)
        if fence is None and is_heading(line, 1):
            h1_positions.append((i, line[2:].strip()))

    title_idx, title_text = h1_positions[0]
    toc_idx, toc_text = h1_positions[1]
    assert title_text == "System Design" and toc_text == "Table of contents"

    # Preface: welcome text between the title and the manual TOC.
    preface = [l for l in lines[title_idx + 2 : toc_idx]]
    while preface and not preface[0].strip():
        preface.pop(0)
    while preface and not preface[-1].strip():
        preface.pop()

    # Manual TOC -> part membership.
    part_of: dict[str, str] = {}
    part_order: list[str] = []
    current = None
    for line in lines[toc_idx + 1 : h1_positions[2][0]]:
        m_part = re.match(r"^-\s+\*\*(.+?)\*\*", line)
        if m_part:
            current = m_part.group(1).strip()
            if current not in part_order:
                part_order.append(current)
            continue
        m_topic = re.match(r"^\s+-\s+\[(.+?)\]\(#(.+?)\)", line)
        if m_topic and current:
            part_of[m_topic.group(2)] = current

    # Body topics in document order, grouped into the TOC's parts.
    parts: list[dict] = [{"name": p, "chapters": []} for p in part_order]
    by_name = {p["name"]: p for p in parts}
    fallback = part_order[0]
    used_anchors: set[str] = set()

    topics = h1_positions[2:]
    for n, (start, head) in enumerate(topics):
        end = topics[n + 1][0] if n + 1 < len(topics) else len(lines)
        body = lines[start + 1 : end]
        while body and not body[-1].strip():
            body.pop()
        anchor = github_slug(head)
        base, k = anchor, 2
        while anchor in used_anchors:
            anchor = f"{base}-{k}"
            k += 1
        used_anchors.add(anchor)
        part_name = part_of.get(github_slug(head), fallback)
        fallback = part_name
        by_name[part_name]["chapters"].append(
            {"title": head, "id": anchor, "body": body}
        )

    return preface, parts


def demote(heading_line: str) -> str:
    m = re.match(r"^(#{2,5})(\s)", heading_line)
    if not m:
        return heading_line
    return "#" + heading_line


# ---------------------------------------------------------------- images


def localize_images(lines: list[str]) -> tuple[list[str], int, int]:
    IMAGES.mkdir(parents=True, exist_ok=True)
    out: list[str] = []
    ok = failed = 0
    for line in lines:
        def repl(m: re.Match) -> str:
            nonlocal ok, failed
            alt, url = m.group(1), m.group(2)
            digest = hashlib.sha256(url.encode()).hexdigest()[:16]
            name = url.rstrip("/").split("/")[-1] or "image.png"
            name = re.sub(r"[^\w.\-]", "_", name)
            dest = IMAGES / f"{digest}-{name}"
            if not dest.exists():
                try:
                    req = urllib.request.Request(
                        url, headers={"User-Agent": "Mozilla/5.0 (book-build)"}
                    )
                    with urllib.request.urlopen(req, timeout=60) as r:
                        dest.write_bytes(r.read())
                except Exception as exc:  # noqa: BLE001
                    print(f"  ! image failed: {url} ({exc})", file=sys.stderr)
                    failed += 1
                    return f"*[Figure: {alt}]*"
            ok += 1
            return f"![{alt}](images/{dest.name})"

        out.append(re.sub(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", repl, line))
    return out, ok, failed


# ---------------------------------------------------------------- outputs


def build_markdown(preface: list[str], parts: list[dict]) -> str:
    md = ["## Preface {#preface .chapter}", ""]
    md += preface
    md.append("")
    for part in parts:
        md += [f"# {part['name']} {{#part-{github_slug(part['name'])} .part}}", ""]
        for ch in part["chapters"]:
            md += [f"## {ch['title']} {{#{ch['id']} .chapter}}", ""]
            md += ch["body"]
            md.append("")
    return "\n".join(md) + "\n"


def soft_break(html: str) -> str:
    """Add <wbr> opportunities inside long unbreakable tokens (text nodes)."""
    parts = re.split(r"(<[^>]+>)", html)
    for i, part in enumerate(parts):
        if part.startswith("<"):
            continue
        parts[i] = re.sub(
            r"([^\s<>]{13,})",
            lambda m: "<wbr>".join(
                m.group(1)[j : j + 6] for j in range(0, len(m.group(1)), 6)
            ),
            part,
        )
    return "".join(parts)


def classify_tables(html: str) -> str:
    """Tag each table with its column count; give wide tables explicit widths."""
    tag_re = re.compile(r"<[^>]+>")

    def repl(m: re.Match) -> str:
        table = m.group(0)
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)
        maxlen: list[int] = []
        for row in rows:
            cells = re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)
            for i, cell in enumerate(cells):
                text = html_lib.unescape(tag_re.sub("", cell)).strip()
                if i >= len(maxlen):
                    maxlen.append(0)
                maxlen[i] = max(maxlen[i], len(text))
        n = len(maxlen)
        if not n:
            return table
        table = re.sub(
            r"(<t[hd][^>]*>)(.*?)(</t[hd]>)",
            lambda m: m.group(1) + soft_break(m.group(2)) + m.group(3),
            table,
            flags=re.S,
        )
        table = table.replace("<table", f'<table class="cols-{n}"', 1)
        if n >= 8:
            weights = [min(max(v, 8), 45) for v in maxlen]
            total = sum(weights)
            cols = "".join(
                f'<col style="width:{100 * w / total:.1f}%">' for w in weights
            )
            table = table.replace(">", f"><colgroup>{cols}</colgroup>", 1)
        return table

    return re.sub(r"<table.*?</table>", repl, html, flags=re.S)


def build_toc(preface: list[str], parts: list[dict]) -> str:
    rows = ['<nav class="toc">', '<div class="toc-title">Contents</div>', '<ul class="toc-list">']
    rows.append('<li class="toc-chapter"><a href="#preface">Preface</a></li>')
    for part in parts:
        pid = f"part-{github_slug(part['name'])}"
        rows.append(f'<li class="toc-part"><a href="#{pid}">{part["name"]}</a>')
        rows.append("<ul>")
        for ch in part["chapters"]:
            rows.append(
                f'<li class="toc-chapter"><a href="#{ch["id"]}">{ch["title"]}</a></li>'
            )
        rows.append("</ul></li>")
    rows += ["</ul>", "</nav>"]
    return "\n".join(rows)


HTML_SHELL = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>System Design</title>
</head>
<body>

<section class="cover">
  <div class="cover-kicker">The System Design Primer</div>
  <div class="cover-title">System<br>Design</div>
  <div class="cover-rule"></div>
  <div class="cover-sub">A practical guide to designing large-scale systems</div>
  <div class="cover-author">Karan Pratap Singh</div>
</section>

<section class="colophon">
  <p class="colophon-title">System Design</p>
  <p>by Karan Pratap Singh</p>
  <p>This work is licensed under a Creative Commons
  Attribution-NonCommercial-NoDerivatives 4.0 International License (CC BY-NC-ND 4.0).</p>
  <p>Built from the open-source repository
  <span class="url">github.com/karanpratapsingh/system-design</span>,
  which is also available at
  <span class="url">karanpratapsingh.com/courses/system-design</span>.</p>
  <p>Diagrams by the author, made with Excalidraw.</p>
  <p>Typeset from Markdown with Pandoc and WeasyPrint.</p>
</section>

%%TOC%%

<main class="main">
%%BODY%%
</main>

</body>
</html>
"""


def main() -> None:
    BUILD.mkdir(parents=True, exist_ok=True)
    preface, parts = parse_readme()
    total = sum(len(p["chapters"]) for p in parts)
    print(f"Parsed {len(parts)} parts, {total} chapters")

    for part in parts:
        print(f"  {part['name']}: {len(part['chapters'])} chapters")

    # Localize remote diagram images.
    all_lines = preface[:]
    for part in parts:
        for ch in part["chapters"]:
            all_lines += ch["body"]
    localized, ok, failed = localize_images(all_lines)
    print(f"Images: {ok} available, {failed} failed")
    it = iter(localized)
    preface = [next(it) for _ in preface]
    for part in parts:
        for ch in part["chapters"]:
            ch["body"] = [next(it) for _ in ch["body"]]

    md_path = BUILD / "book.md"
    md_path.write_text(build_markdown(preface, parts), encoding="utf-8")

    body_path = BUILD / "body.html"
    subprocess.run(
        [
            str(PANDOC),
            "-f", "markdown",
            "-t", "html5",
            "--wrap=none",
            str(md_path),
            "-o", str(body_path),
        ],
        check=True,
    )

    toc = build_toc(preface, parts)
    html_path = BUILD / "index.html"
    html_path.write_text(
        HTML_SHELL.replace("%%TOC%%", toc).replace(
            "%%BODY%%", classify_tables(body_path.read_text(encoding="utf-8"))
        ),
        encoding="utf-8",
    )

    doc = HTML(filename=str(html_path), base_url=str(BUILD)).render(
        stylesheets=[CSS(filename=str(BOOK / "style.css"))]
    )
    print(f"Rendered {len(doc.pages)} pages")
    doc.write_pdf(str(OUT))
    print(f"Wrote {OUT}")


if __name__ == "__main__":
    main()
