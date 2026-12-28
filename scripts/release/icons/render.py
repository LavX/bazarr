#!/usr/bin/env python3
"""Render the Bazarr+ icon set: a play mark made of dots over two subtitle arcs.

    python3 scripts/release/icons/render.py

Needs rsvg-convert and ImageMagick 7 on PATH. Every file is drawn as vector
for the size it is shown at. The dot grid gets coarser as the icon shrinks, so
dots stay separate instead of blurring together, and 32 and 16 pixels have
their own pixel-aligned drawings.
"""

import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
IMAGES = ROOT / "frontend/public/images"

# Extents of the play mark in a 512 unit box.
LEFT, RIGHT, TOP, BOTTOM = 182.0, 378.0, 125.0, 317.0
# Subtitle arcs as mirrored quadratic curves: start x, start y, control y.
ARCS = ((52.0, 314.0, 410.0), (71.0, 357.0, 445.0))

# columns, dot radius / pitch, dots per arc, arc dot radius at centre and end, orb rim
GRIDS = {
    "fine": (9, 0.27, (26, 24), (5.4, 2.6), 3),
    "medium": (7, 0.32, (19, 17), (7.4, 4.0), 5),
    "coarse": (5, 0.38, (13, 11), (11.0, 6.5), 8),
    "bold": (5, 0.40, (11, 9), (12.5, 8.5), 8),
}

DEEP, GOLD = (245, 108, 8), (255, 196, 48)
# Cream arcs belong on the dark orb and tile. The bare mark also sits on white
# pages in the light theme, where cream disappears, so its arcs are amber.
CREAM = ((255, 249, 240), (255, 194, 122))
AMBER = ((240, 140, 20), (214, 104, 16))

DEFS = (
    "<defs>"
    '<radialGradient id="orb" cx="38%" cy="30%" r="75%"><stop offset="0" stop-color="#2b2438"/>'
    '<stop offset=".4" stop-color="#1a1626"/><stop offset="1" stop-color="#0b0a12"/></radialGradient>'
    '<linearGradient id="rim" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffcf8a"/>'
    '<stop offset=".35" stop-color="#e68a00"/><stop offset="1" stop-color="#6b3300"/></linearGradient>'
    '<radialGradient id="glow" cx="53%" cy="42%" r="44%"><stop offset="0" stop-color="#ff9a30" stop-opacity=".34"/>'
    '<stop offset=".55" stop-color="#ff7638" stop-opacity=".11"/><stop offset="1" stop-color="#ff7638" stop-opacity="0"/></radialGradient>'
    '<radialGradient id="tile" cx="50%" cy="42%" r="78%"><stop offset="0" stop-color="#241d33"/>'
    '<stop offset=".6" stop-color="#15121f"/><stop offset="1" stop-color="#0b0a12"/></radialGradient>'
    "</defs>"
)


def mix(a, b, t):
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def circle(x, y, r, fill):
    return f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{r:.2f}" fill="{fill}"/>'


def play(cols, x, cy, step_x, pitch, r, mono=None):
    """Columns of dots, one fewer per column, warming from orange to gold."""
    out = []
    for c in range(cols):
        rows = cols - c
        for i in range(rows):
            up = 0.5 + ((rows - 1) / 2 - i) / (cols - 1)
            fill = mono or mix(DEEP, GOLD, 0.75 * c / (cols - 1) + 0.25 * up)
            out.append(
                circle(x + c * step_x, cy + (i - (rows - 1) / 2) * pitch, r, fill)
            )
    return "".join(out)


def mark(grid, arc_colors=CREAM, mono=None):
    cols, share, counts, (r_mid, r_end), _ = GRIDS[grid]
    # Solve for the radius that puts the outer dots exactly on the extents.
    pitch = (BOTTOM - TOP) / (cols - 1 + 2 * share)
    r = pitch * share
    step_x = (RIGHT - LEFT - 2 * r) / (cols - 1)
    out = [play(cols, LEFT + r, (TOP + BOTTOM) / 2, step_x, pitch, r, mono)]
    for (ax, ay, cy), count in zip(ARCS, counts):
        for i in range(count):
            t = i / (count - 1)
            edge = abs(2 * t - 1) ** 1.6
            x = ax + (512 - 2 * ax) * t
            y = ay * ((1 - t) ** 2 + t**2) + cy * 2 * t * (1 - t)
            out.append(
                circle(
                    x, y, r_mid + (r_end - r_mid) * edge, mono or mix(*arc_colors, edge)
                )
            )
    return "".join(out)


def svg(body, box="0 0 512 512", size=512):
    defs = DEFS if "url(#" in body else ""
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{box}" '
        f'width="{size}" height="{size}">{defs}{body}</svg>\n'
    )


def disc(cx, cy, r, rim):
    return (
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="url(#orb)"/>'
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="url(#glow)"/>'
        f'<circle cx="{cx}" cy="{cy}" r="{r - rim / 2}" fill="none" stroke="url(#rim)" stroke-width="{rim}"/>'
    )


def orb(grid):
    # The disc is centred on the mark and wide enough that the ends of the
    # subtitle arcs stay clear of the rim.
    return svg(disc(256, 266, 246, GRIDS[grid][4]) + mark(grid), "6 16 500 500")


def tile(grid, scale):
    """Opaque square. Phones crop and round it themselves."""
    return svg(
        '<rect width="512" height="512" fill="url(#tile)"/>'
        '<rect width="512" height="512" fill="url(#glow)"/>'
        f'<g transform="translate(256 256) scale({scale}) translate(-256 -264)">{mark(grid)}</g>'
    )


def arc(px, x, y, control, width):
    return (
        f'<path d="M{x} {y}Q{px / 2} {control} {px - x} {y}" fill="none" '
        f'stroke="#fff1dc" stroke-width="{width}" stroke-linecap="round"/>'
    )


def orb32():
    # 3 pixel dots on a 4 pixel pitch, centred on pixel centres.
    body = disc(16, 16, 15.75, 1) + play(4, 11.5, 12.5, 4, 4, 1.5)
    body += arc(32, 5.5, 20.5, 25.5, 1.35) + arc(32, 7.5, 23.8, 28.4, 1.35)
    return svg(body, "0 0 32 32", 32)


def orb16():
    # Dots cannot survive at this size: solid play, one arc.
    body = disc(8, 8, 7.75, 0.8)
    body += (
        '<path d="M5 2.9 12.2 6.5 5 10.1Z" fill="#ff9a1f" stroke="#ff9a1f" '
        'stroke-width=".9" stroke-linejoin="round"/>'
    )
    return svg(body + arc(16, 4, 10.8, 13.8, 1.2), "0 0 16 16", 16)


def png(source, size, *targets):
    for target in targets:
        subprocess.run(
            ["rsvg-convert", "-w", str(size), "-h", str(size), "-o", str(target)],
            input=source.encode(),
            check=True,
        )


def main():
    bare = {
        "logo_no_orb": lambda grid: svg(mark(grid, AMBER)),
        "logo_minimal_w": lambda grid: svg(mark(grid, mono="#ffffff")),
        "logo_minimal_b": lambda grid: svg(mark(grid, mono="#000000")),
    }
    (IMAGES / "logo.svg").write_text(orb("fine"))
    png(orb("fine"), 512, IMAGES / "logo.png", IMAGES / "pwa-512x512.png")
    for name, draw in bare.items():
        (IMAGES / f"{name}.svg").write_text(draw("fine"))
        png(draw("fine"), 512, IMAGES / f"{name}.png")
        # The app shows the 128 pixel file at 36 and 64 pixels.
        png(draw("bold"), 128, IMAGES / f"{name}128.png")
        png(draw("bold"), 64, IMAGES / f"{name}64.png")
    png(
        svg(mark("bold", AMBER)),
        128,
        ROOT / "frontend/src/assets/images/logo_no_orb128.png",
    )

    png(orb("medium"), 192, IMAGES / "pwa-192x192.png")
    png(orb("medium"), 150, IMAGES / "mstile-150x150.png")
    # Stores and the site show this one between 32 and 128 pixels.
    logo128 = IMAGES / "logo128.png"
    png(
        orb("coarse"),
        128,
        logo128,
        ROOT / "site/screenshots/logo128.png",
        ROOT / "packaging/casaos/Apps/BazarrPlus/icon.png",
    )
    png(orb("coarse"), 96, IMAGES / "android-chrome-96x96.png")
    png(orb("coarse"), 64, IMAGES / "logo64.png", IMAGES / "pwa-64x64.png")

    png(
        tile("medium", 1.0),
        180,
        IMAGES / "apple-touch-icon-180x180.png",
        ROOT / "site/apple-touch-icon.png",
    )
    # Everything stays inside the 80 percent circle that launchers may crop to.
    png(tile("medium", 0.9), 512, IMAGES / "maskable-icon-512x512.png")

    png(orb32(), 32, IMAGES / "favicon-32x32.png")
    png(orb16(), 16, IMAGES / "favicon-16x16.png")
    with tempfile.TemporaryDirectory() as tmp:
        png(orb("coarse"), 48, Path(tmp) / "48.png")
        for target in (IMAGES / "favicon.ico", ROOT / "site/favicon.ico"):
            subprocess.run(
                [
                    "magick",
                    IMAGES / "favicon-16x16.png",
                    IMAGES / "favicon-32x32.png",
                    Path(tmp) / "48.png",
                    target,
                ],
                check=True,
            )
    subprocess.run(
        [
            "magick",
            logo128,
            "-background",
            "white",
            "-flatten",
            "-strip",
            "-quality",
            "92",
            ROOT / "packaging/runtipi/bazarr-plus/metadata/logo.jpg",
        ],
        check=True,
    )


if __name__ == "__main__":
    main()
