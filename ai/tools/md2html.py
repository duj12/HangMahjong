#!/usr/bin/env python3
"""极小 markdown → HTML（零依赖），够用即止。

    python tools/md2html.py 启动对战说明.md -o 启动对战说明.html

只实现本仓提交物真正用到的语法：标题、段落、**粗体**、`行内码`、围栏代码块（含列表内缩进）、
表格、有序/无序列表、引用块、水平线。输出**完整 HTML 文档**（内嵌一份简洁样式），
可直接粘进网页/富文本编辑器。刻意不引第三方库（pandoc/python-markdown 本机都没有）。
"""
from __future__ import annotations

import argparse
import html
import pathlib
import re
import sys

CSS = """
body{max-width:52rem;margin:2rem auto;padding:0 1.2rem;
     font:16px/1.75 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;color:#24292f}
h1{font-size:1.7rem;border-bottom:2px solid #eaecef;padding-bottom:.4rem}
h2{font-size:1.35rem;border-bottom:1px solid #eaecef;padding-bottom:.3rem;margin-top:2.2rem}
h3{font-size:1.1rem;margin-top:1.6rem}
code{background:#f6f8fa;padding:.15em .35em;border-radius:4px;
     font:87%/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
pre{background:#f6f8fa;padding:.9rem 1rem;border-radius:6px;overflow-x:auto}
pre code{background:none;padding:0;font-size:87%}
table{border-collapse:collapse;margin:.8rem 0;display:block;overflow-x:auto}
th,td{border:1px solid #d0d7de;padding:.4rem .7rem;text-align:left}
th{background:#f6f8fa}
blockquote{border-left:4px solid #d0d7de;color:#57606a;margin:.8rem 0;padding:.1rem 1rem}
hr{border:none;border-top:1px solid #eaecef;margin:1.8rem 0}
li{margin:.25rem 0}
"""


_CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")


def _join(parts: list[str]) -> str:
    """拼折行：**两个中文字符之间不插空格**（否则 `，\n以及` 会渲染成 `， 以及`）。"""
    out = parts[0] if parts else ""
    for p in parts[1:]:
        sep = "" if (out and p and _CJK.match(out[-1]) and _CJK.match(p[0])) else " "
        out += sep + p
    return out


def inline(text: str) -> str:
    """行内：先转义，再认 **粗体** 与 `行内码`。"""
    t = html.escape(text, quote=False)
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    return t


def convert(md: str) -> str:
    lines = md.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i]
        stripped = raw.strip()

        # 围栏代码块（允许列表内缩进）
        m = re.match(r"^(\s*)```", raw)
        if m:
            indent, lang = len(m.group(1)), stripped[3:].strip()
            i += 1
            body = []
            while i < n and not lines[i].strip().startswith("```"):
                body.append(lines[i][indent:] if lines[i][:indent].isspace() else lines[i])
                i += 1
            i += 1                                   # 吃掉收尾 ```
            cls = f' class="language-{html.escape(lang)}"' if lang else ""
            out.append(f"<pre><code{cls}>"
                       + html.escape("\n".join(body)) + "</code></pre>")
            continue

        # 水平线
        if re.fullmatch(r"-{3,}|\*{3,}", stripped):
            out.append("<hr>")
            i += 1
            continue

        # 标题
        m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if m:
            lvl = len(m.group(1))
            out.append(f"<h{lvl}>{inline(m.group(2).strip())}</h{lvl}>")
            i += 1
            continue

        # 表格：连续的 | 开头行，第二行是分隔行
        if stripped.startswith("|") and i + 1 < n and re.match(r"^\|[\s:|-]+\|$",
                                                               lines[i + 1].strip()):
            head = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            out.append("<table><thead><tr>"
                       + "".join(f"<th>{inline(c)}</th>" for c in head)
                       + "</tr></thead><tbody>"
                       + "".join("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in r)
                                 + "</tr>" for r in rows)
                       + "</tbody></table>")
            continue

        # 引用块
        if stripped.startswith(">"):
            body = []
            while i < n and lines[i].strip().startswith(">"):
                body.append(lines[i].strip().lstrip(">").strip())
                i += 1
            inner = convert("\n".join(body))          # 允许块内再嵌语法
            out.append("<blockquote>" + inner + "</blockquote>")
            continue

        # 列表（有序 / 无序），支持续行缩进
        m = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", raw)
        if m:
            ordered = m.group(2).endswith(".")
            items: list[list[str]] = []
            while i < n:
                mm = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", lines[i])
                if mm:
                    if mm.group(2).endswith(".") != ordered:
                        break
                    items.append([mm.group(3)])
                    i += 1
                elif lines[i].strip() and lines[i][:1].isspace():
                    if items:
                        items[-1].append(lines[i].strip())
                    i += 1
                else:
                    break
            tag = "ol" if ordered else "ul"
            lis = []
            for it in items:
                # 续行合并成同一段（简单空格拼接即可读）
                lis.append("<li>" + inline(_join(it)) + "</li>")
            out.append(f"<{tag}>" + "".join(lis) + f"</{tag}>")
            continue

        # 空行
        if not stripped:
            i += 1
            continue

        # 段落（吃到空行或下一个块开始）
        para = [stripped]
        i += 1
        while i < n and lines[i].strip() and not re.match(
                r"^(\s*)(```|#{1,6}\s|\||>|[-*]\s|\d+\.\s)", lines[i]):
            para.append(lines[i].strip())
            i += 1
        out.append("<p>" + inline(_join(para)) + "</p>")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="md2html", description="极小 markdown→HTML（零依赖）")
    ap.add_argument("src")
    ap.add_argument("-o", "--out", default=None, help="缺省 = 同名 .html")
    ap.add_argument("--title", default=None)
    args = ap.parse_args(argv)
    src = pathlib.Path(args.src)
    dst = pathlib.Path(args.out) if args.out else src.with_suffix(".html")
    title = args.title or src.stem
    body = convert(src.read_text(encoding="utf-8"))
    dst.write_text(
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head>\n"
        f"<body>\n{body}\n</body></html>\n", encoding="utf-8")
    print(f"✓ {src} → {dst}（{len(body.splitlines())} 行 HTML）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
