"""Build the README logo (docs/assets/logo-dark.svg, logo-light.svg).

Text is converted to paths, so viewers need no font. The portrait is the Hermes
Agent mascot (hermes-agent/assets/nous-girl-white.svg, Nous Research, MIT).
Needs fontTools and the Inter / Inter Display fonts.
Usage: python scripts/demo/build-logo.py docs/assets
"""
import math
import re
import sys
from pathlib import Path

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

FONTS = Path.home() / ".local/share/fonts/Inter"
GIRL = Path.home() / ".hermes/hermes-agent/assets/nous-girl-white.svg"
OUT = Path(sys.argv[1])

W, H = 1200, 360


def text_path(font_file, text, size, x, y, tracking=0.0, anchor="start"):
    font = TTFont(font_file)
    glyphs = font.getGlyphSet()
    cmap = font.getBestCmap()
    upm = font["head"].unitsPerEm
    scale = size / upm
    names = [cmap.get(ord(ch), ".notdef") for ch in text]
    width = sum(glyphs[n].width * scale for n in names) + tracking * (len(names) - 1)
    if anchor == "middle":
        x -= width / 2
    pen = SVGPathPen(glyphs)
    cursor = x
    for n in names:
        tpen = TransformPen(pen, (scale, 0, 0, -scale, cursor, y))
        glyphs[n].draw(tpen)
        cursor += glyphs[n].width * scale + tracking
    return pen.getCommands(), width


def girl_inner():
    src = GIRL.read_text(encoding="utf-8")
    vb = re.search(r'viewBox="([^"]+)"', src).group(1)
    body = src[src.index(">", src.index("<svg")) + 1: src.rindex("</svg>")]
    body = re.sub(r"<sodipodi:namedview[\s\S]*?</sodipodi:namedview>", "", body)
    body = re.sub(r"<(sodipodi|inkscape):[^>]*?/>", "", body)
    body = re.sub(r'\s(inkscape|sodipodi):[\w-]+="[^"]*"', "", body)
    # namespace ids so they cannot clash with ours
    body = re.sub(r'id="([^"]+)"', r'id="g-\1"', body)
    body = re.sub(r"url\(#([^)]+)\)", r"url(#g-\1)", body)
    body = re.sub(r'href="#([^"]+)"', r'href="#g-\1"', body)
    return vb, body


def build(theme):
    dark = theme == "dark"
    title_fill = "#EDEBF5" if dark else "#14121D"
    sub_fill = "#ADA8BF" if dark else "#4B465F"
    acc = "#A98BFF" if dark else "#7A5AF0"
    cx, cy, r = 182, 180, 112

    # memory graph orbiting the portrait: extended memory around the core
    cats = ["#FFB547", "#FF6B78", "#5BD69B", "#6CB6FF", "#E39BFF", "#5FE3D0", "#A98BFF", "#FF9A5C"]
    orbit = 146
    nodes = []
    for i, colour in enumerate(cats):
        a = math.radians(-100 + i * 45 + (8 if i % 2 else 0))
        rr = orbit + (10 if i % 3 == 0 else -4)
        nodes.append((cx + rr * math.cos(a), cy + rr * math.sin(a), 7 if i % 3 else 10, colour))
    links = []
    for i in range(len(nodes)):
        x1, y1, *_ = nodes[i]
        x2, y2, *_ = nodes[(i + 1) % len(nodes)]
        links.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}"/>')
    for i in (0, 3, 5):
        x1, y1, *_ = nodes[i]
        a = math.atan2(y1 - cy, x1 - cx)
        links.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{cx + r * math.cos(a):.1f}" y2="{cy + r * math.sin(a):.1f}"/>')
    dots = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{rad}" fill="{c}"/>'
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{rad + 5}" fill="{c}" opacity="0.18"/>'
        for x, y, rad, c in nodes
    )

    vb, girl = girl_inner()
    size = 2 * r + 20
    tx = 384
    title, tw = text_path(FONTS / "InterDisplay-Bold.ttf", "LanceDB Memory", 84, tx, 170, tracking=-1.0)
    tag, _ = text_path(FONTS / "InterDisplay-SemiBold.ttf", "STORE  \u00b7  LINK  \u00b7  RECALL", 26, tx + 3, 225, tracking=5.5)
    sub, _ = text_path(FONTS / "Inter-Medium.ttf", "extended memory for Hermes Agent", 24, tx + 2, 272, tracking=0.3)

    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" aria-label="LanceDB Memory Suite for Hermes Agent">
  <title>LanceDB Memory Suite for Hermes Agent</title>
  <defs>
    <radialGradient id="halo" cx="50%" cy="50%" r="50%">
      <stop offset="0" stop-color="{acc}" stop-opacity="{0.45 if dark else 0.28}"/>
      <stop offset="0.55" stop-color="{acc}" stop-opacity="{0.12 if dark else 0.08}"/>
      <stop offset="1" stop-color="{acc}" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="plate" cx="50%" cy="38%" r="65%">
      <stop offset="0" stop-color="#2A2440"/>
      <stop offset="1" stop-color="#0D0B14"/>
    </radialGradient>
    <clipPath id="disc"><circle cx="{cx}" cy="{cy}" r="{r - 3}"/></clipPath>
  </defs>
  <circle cx="{cx}" cy="{cy}" r="{r + 70}" fill="url(#halo)"/>
  <g stroke="{acc}" stroke-width="1.6" stroke-opacity="0.55" fill="none">{"".join(links)}</g>
  <circle cx="{cx}" cy="{cy}" r="{r}" fill="url(#plate)" stroke="{acc}" stroke-width="3"/>
  <g clip-path="url(#disc)">
    <svg x="{cx - size / 2 + 14}" y="{cy - size / 2 + 6}" width="{size}" height="{size}" viewBox="{vb}" preserveAspectRatio="xMidYMid meet">{girl}</svg>
  </g>
  <circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{acc}" stroke-width="3"/>
  {dots}
  <path d="{title}" fill="{title_fill}"/>
  <path d="{tag}" fill="{acc}"/>
  <path d="{sub}" fill="{sub_fill}"/>
  <rect x="{tx + 2}" y="290" width="64" height="4" rx="2" fill="{acc}"/>
</svg>
'''


OUT.mkdir(parents=True, exist_ok=True)
for theme in ("dark", "light"):
    (OUT / f"logo-{theme}.svg").write_text(build(theme), encoding="utf-8")
    print(OUT / f"logo-{theme}.svg")
