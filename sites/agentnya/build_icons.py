#!/usr/bin/env python3
"""Иконки сайта Агентня: синяя плитка со светлой точкой — как знак в логотипе.

Рисует SVG и PNG (32/180/192) в одного места, чтобы иконка в закладке,
на домашнем экране и в шапке сайта совпадала. Запуск:
    python3 build_icons.py /opt/data/apps/hermes-webui/static
"""
import os
import sys

from PIL import Image, ImageDraw

OUT = sys.argv[1] if len(sys.argv) > 1 else "/opt/data/apps/hermes-webui/static"
NAME = "agentnya"
BLUE_TOP = (10, 132, 255)      # #0A84FF
BLUE_BOTTOM = (0, 92, 200)     # #005CC8
DOT = (255, 255, 255)


def tile(size, supersample=8):
    """Плитка: скруглённый квадрат с градиентом, белая точка и кольцо."""
    s = size * supersample
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    # градиент сверху вниз по маске скруглённого квадрата
    grad = Image.new("RGB", (1, s))
    px = grad.load()
    for y in range(s):
        t = y / max(1, s - 1)
        px[0, y] = tuple(round(BLUE_TOP[i] + (BLUE_BOTTOM[i] - BLUE_TOP[i]) * t) for i in range(3))
    grad = grad.resize((s, s))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=int(s * 0.225), fill=255)
    img.paste(grad, (0, 0), mask)

    d = ImageDraw.Draw(img)
    c = s / 2
    # кольцо-орбита вокруг точки
    ring_r = s * 0.315
    ring_w = max(1, int(s * 0.055))
    d.ellipse([c - ring_r, c - ring_r, c + ring_r, c + ring_r],
              outline=(255, 255, 255, 110), width=ring_w)
    # сама точка
    dot_r = s * 0.155
    d.ellipse([c - dot_r, c - dot_r, c + dot_r, c + dot_r], fill=DOT)
    return img.resize((size, size), Image.LANCZOS)


SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64" role="img" aria-label="Агентня">
  <defs>
    <linearGradient id="t" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#0A84FF"/><stop offset="1" stop-color="#005CC8"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="14.4" fill="url(#t)"/>
  <circle cx="32" cy="32" r="20.2" fill="none" stroke="#ffffff" stroke-opacity=".43" stroke-width="3.5"/>
  <circle cx="32" cy="32" r="9.9" fill="#ffffff"/>
</svg>
"""

os.makedirs(OUT, exist_ok=True)


def save(img, name):
    path = os.path.join(OUT, name)
    img.save(path)
    print(name, os.path.getsize(path), "байт")


save(tile(32), f"{NAME}-favicon-32.png")
save(tile(180), f"{NAME}-apple-touch-icon.png")
save(tile(192), f"{NAME}-favicon-192.png")
open(os.path.join(OUT, f"{NAME}-favicon.svg"), "w", encoding="utf-8").write(SVG)
print(f"{NAME}-favicon.svg", os.path.getsize(os.path.join(OUT, f"{NAME}-favicon.svg")), "байт")
