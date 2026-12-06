"""Draws storyBoard's app icon (1024x1024 PNG): a 2x2 storyboard of frames on the UI's dark
panel colour, one frame in the accent colour with a play mark. Usage: make_icon.py out.png"""

import sys

from PIL import Image, ImageDraw, ImageFilter

S = 1024
BG_TOP, BG_BOTTOM = (38, 42, 51), (22, 24, 29)   # --card to --bg
FRAME, ACCENT, INK = (232, 234, 240), (242, 181, 68), (27, 20, 0)

img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

# macOS icon grid: the rounded square sits at 100..924 with a soft shadow under it.
pad, radius = 100, 185
shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
ImageDraw.Draw(shadow).rounded_rectangle((pad, pad + 14, S - pad, S - pad + 14), radius, fill=(0, 0, 0, 120))
img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(18)))

grad = Image.new("RGBA", (S, S))
gd = ImageDraw.Draw(grad)
for y in range(S):
    t = y / (S - 1)
    gd.line((0, y, S, y), fill=tuple(round(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM)) + (255,))
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle((pad, pad, S - pad, S - pad), radius, fill=255)
img.paste(grad, (0, 0), mask)

d = ImageDraw.Draw(img)
# four 16:9 frames
fw, fh, gap = 300, 169, 44
x0 = (S - (2 * fw + gap)) // 2
y0 = (S - (2 * fh + gap)) // 2 - 20
for row in range(2):
    for col in range(2):
        x, y = x0 + col * (fw + gap), y0 + row * (fh + gap)
        if (row, col) == (0, 0):
            d.rounded_rectangle((x, y, x + fw, y + fh), 22, fill=ACCENT)
            cx, cy, r = x + fw / 2, y + fh / 2, 46
            d.polygon([(cx - r * 0.6, cy - r), (cx - r * 0.6, cy + r), (cx + r, cy)], fill=INK)
        else:
            d.rounded_rectangle((x, y, x + fw, y + fh), 22, outline=FRAME, width=16)
# a line under the boards, like the caption strip on a storyboard sheet
ly = y0 + 2 * fh + gap + 62
d.rounded_rectangle((x0, ly, x0 + 2 * fw + gap, ly + 22), 11, fill=(139, 147, 165))
d.rounded_rectangle((x0, ly, x0 + 330, ly + 22), 11, fill=ACCENT)

img.save(sys.argv[1])
