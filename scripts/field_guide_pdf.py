"""Build the field setup guide PDF from docs/field-setup-guide.md, one chapter per page.

uv run --no-project --with markdown --with weasyprint scripts/field_guide_pdf.py
"""

import re
import sys
from pathlib import Path

import markdown
from weasyprint import HTML

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "field-setup-guide.md"
FONT = '"Helvetica Neue", Helvetica, Arial, sans-serif'
CSS = f"""
@page {{ size: A4; margin: 20mm 18mm;
  @top-right {{ content: string(chapter); font: 8.5pt {FONT}; color: #59636e; }}
  @bottom-center {{ content: counter(page); font: 8.5pt {FONT}; color: #59636e; }} }}
@page :first {{ @top-right {{ content: none }} @bottom-center {{ content: none }} }}
body {{ font: 10pt/1.45 {FONT}; color: #1f2328; }}
.cover {{ page-break-after: always; padding-top: 50mm; }}
.cover h1 {{ font-size: 28pt; margin: 0 0 2mm; }}
.cover > p {{ color: #59636e; margin-bottom: 20mm; }}
.toc {{ list-style: none; padding: 0; }}
.toc li {{ padding: 2.2mm 0; border-bottom: 1px solid #eef1f4; font-size: 11pt; }}
.toc a {{ color: inherit; text-decoration: none; }}
.toc a::after {{ content: leader('.') target-counter(attr(href), page); color: #59636e; }}
.toc span, .num {{ color: #59636e; font-size: 9.5pt; }}
.toc span {{ display: inline-block; width: 26mm; }}
.chapter {{ page-break-before: always; }}
.num {{ text-transform: uppercase; letter-spacing: .12em; color: #0969da; }}
h2 {{ string-set: chapter content(); font-size: 20pt; margin: 1mm 0 6mm; padding-bottom: 3mm; border-bottom: 2px solid #1f2328; }}
h3 {{ font-size: 13pt; margin: 7mm 0 2mm; }}
h4 {{ font-size: 10.5pt; margin: 5mm 0 2mm; }}
h3, h4 {{ page-break-after: avoid; }}
p {{ margin: 0 0 2.5mm; }}
ul, ol {{ margin: 0 0 3mm; padding-left: 6mm; page-break-inside: avoid; }}
li {{ margin-bottom: 1.2mm; }} li p {{ margin: 0; }}
li.check {{ list-style: none; margin-left: -5mm; padding-left: 4mm; text-indent: -4mm; }}
li.check ul {{ text-indent: 0; margin: 1mm 0 0; }} li.check li {{ margin-bottom: .4mm; }}
code {{ font: 8.6pt Menlo, Consolas, monospace; background: #f1f4f8; padding: 0 .5mm; }}
p code, li code {{ white-space: nowrap; }}
pre {{ background: #f1f4f8; padding: 3mm; white-space: pre-wrap; page-break-inside: avoid; }}
pre code {{ padding: 0; font-size: 8.3pt; }}
table {{ width: 100%; border-collapse: collapse; margin: 1mm 0 4mm; font-size: 8.8pt; }}
th, td {{ border: 1px solid #d0d7de; padding: 1.6mm 2mm; vertical-align: top; text-align: left; }}
th {{ background: #f1f4f8; }} tr {{ page-break-inside: avoid; }}
img {{ width: 100%; }}
img[src$=".png"] {{ width: auto; max-width: 100%; max-height: 215mm; display: block; margin: 2mm auto 4mm; border: 1px solid #d0d7de; page-break-inside: avoid; }}
a {{ color: #0969da; }}
.chapter a[href^="#"] {{ color: inherit; text-decoration: none; border-bottom: 1px dotted #0969da; }}
.chapter a[href^="#"]::after {{ content: " (p. " target-counter(attr(href), page) ")"; color: #59636e; }}
"""


def build(out):
    body = markdown.markdown(SOURCE.read_text(), extensions=["tables", "fenced_code", "toc"])
    body = re.sub(r"<p><strong>([^<]*)</strong></p>", r"<h4>\1</h4>", body)
    body = re.sub(r"<li>(\s*<p>)?\[ \] ", r'<li class="check">\1&#9744; ', body)
    cover, *chapters = re.split(r"(?=<h2)", body)
    toc, pages = [], []
    for n, chapter in enumerate(chapters, 1):
        title = re.match(r"<h2[^>]*>(.*?)</h2>", chapter)[1]
        toc.append(f'<li><a href="#ch{n}"><span>Chapter {n}</span> {title}</a></li>')
        pages.append(f'<section class="chapter" id="ch{n}"><div class="num">Chapter {n}</div>{chapter}</section>')
    html = (
        f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><style>{CSS}</style></head><body>'
        f'<section class="cover">{cover}<h4>Contents</h4><ol class="toc">{"".join(toc)}</ol></section>'
        f'{"".join(pages)}</body></html>'
    )
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    HTML(string=html, base_url=str(SOURCE.parent)).write_pdf(out)


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else ROOT / "dist" / "field-setup-guide.pdf")
