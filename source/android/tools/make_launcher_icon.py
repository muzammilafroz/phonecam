"""Build PhoneCam's adaptive launcher icon layers from the existing artwork (icon-512.png).

Run from source/android when the artwork changes (needs Pillow):

    python tools/make_launcher_icon.py ../phonecam/web/phone/icon-512.png app/src/main/res

foreground: the white camera (with its blue lens rings) on transparent, the 512 px artwork
            scaled to the 72 dp visible area of the 108 dp adaptive canvas;
monochrome: the camera's white parts as alpha (Android 13+ themed icons; lens rings are holes).
The background is a vector gradient in the app's resources (drawable/ic_launcher_background.xml).
"""
import sys
from collections import deque
from pathlib import Path
from PIL import Image

src = Path(sys.argv[1])
res = Path(sys.argv[2])
art = Image.open(src).convert("RGBA")
assert art.size == (512, 512), art.size
W = H = 512
px = art.load()

# The artwork's background: the blue (and the transparent corners) connected to the edge.
# Pure white (R >= 245) stops the fill, so the lens rings inside the camera body stay.
bg = [[False] * W for _ in range(H)]
q = deque()
for x in range(W):
    q.append((x, 0)); q.append((x, H - 1))
for y in range(H):
    q.append((0, y)); q.append((W - 1, y))
while q:
    x, y = q.popleft()
    if bg[y][x]:
        continue
    r, g, b, a = px[x, y]
    if a == 255 and r >= 245:
        continue
    bg[y][x] = True
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        nx, ny = x + dx, y + dy
        if 0 <= nx < W and 0 <= ny < H and not bg[ny][nx]:
            q.append((nx, ny))


def whiteness(r, a):
    # The blue background has R <= 64; white is 255. Anti-aliased edges fall in between.
    if a == 0:
        return 0
    return max(0, min(255, round((r - 70) * 255 / 185))) * a // 255


fg = Image.new("RGBA", (W, H))
mono = Image.new("RGBA", (W, H))
fpx, mpx = fg.load(), mono.load()
for y in range(H):
    for x in range(W):
        r, g, b, a = px[x, y]
        w = whiteness(r, a)
        mpx[x, y] = (255, 255, 255, w)
        fpx[x, y] = (255, 255, 255, w) if bg[y][x] else (r, g, b, a)

densities = {"mdpi": 1.0, "hdpi": 1.5, "xhdpi": 2.0, "xxhdpi": 3.0, "xxxhdpi": 4.0}
for name, scale in densities.items():
    canvas = round(108 * scale)
    inner = round(72 * scale)
    offset = (canvas - inner) // 2
    out_dir = res / f"mipmap-{name}"
    out_dir.mkdir(parents=True, exist_ok=True)
    for layer, file in ((fg, "ic_launcher_foreground.png"), (mono, "ic_launcher_monochrome.png")):
        # Resample with premultiplied alpha so the white edges don't pick up dark fringes.
        small = layer.convert("RGBa").resize((inner, inner), Image.LANCZOS).convert("RGBA")
        out = Image.new("RGBA", (canvas, canvas))
        out.paste(small, (offset, offset))
        out.save(out_dir / file, optimize=True)
    print(name, canvas, inner)
