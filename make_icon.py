"""Generate icon.png and icon.ico for Billing App.

Text-only build step: the binary icon files do not need to be committed
or pushed. GitHub Actions runs this before PyInstaller.

Design: navy rounded square, white receipt with zigzag bottom,
blue "B", grey bill lines and one green total line.
"""
import os

from PIL import Image, ImageDraw, ImageFont

SIZES = (16, 24, 32, 48, 64, 128, 256)
NAVY_TOP = (13, 71, 161, 255)      # #0d47a1
NAVY_BOTTOM = (10, 46, 107, 255)   # #0a2e6b
BLUE = (13, 71, 161, 255)
GREY_LINE = (176, 196, 222, 255)
GREEN = (27, 122, 46, 255)
WHITE = (255, 255, 255, 255)

_FONT_CANDIDATES = (
    # Windows (GitHub Actions)
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\segoeuib.ttf",
    # Linux
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    # macOS
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)


def _font(size):
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def render_icon(size=1024):
    """Draw the icon at the given square size, return an RGBA Image."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    s = size / 1024.0

    def xy(v):
        return v * s

    # Navy rounded square with a soft vertical gradient.
    radius = int(xy(180))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, size - 1, size - 1], radius=radius, fill=255)
    gradient = Image.new("RGBA", (size, size))
    gdraw = ImageDraw.Draw(gradient)
    for y in range(size):
        t = y / max(size - 1, 1)
        color = tuple(int(NAVY_TOP[i] + (NAVY_BOTTOM[i] - NAVY_TOP[i]) * t)
                      for i in range(4))
        gdraw.line([(0, y), (size, y)], fill=color)
    img.paste(gradient, (0, 0), mask)
    draw = ImageDraw.Draw(img)

    # White receipt with zigzag bottom edge.
    left, right, top = xy(272), xy(752), xy(150)
    body_bottom = xy(800)
    teeth = 7
    tooth_w = (right - left) / teeth
    points = [(left, top), (right, top), (right, body_bottom)]
    for i in range(teeth):
        x_peak = right - tooth_w * (i + 0.5)
        x_valley = right - tooth_w * (i + 1)
        points.append((x_peak, xy(845)))
        points.append((x_valley, body_bottom))
    draw.polygon(points, fill=WHITE)

    # Blue "B" on the receipt.
    font = _font(int(xy(330)))
    draw.text((xy(512), xy(300)), "B", font=font, fill=BLUE, anchor="mm")

    # Bill lines: three grey, one green total line.
    lines = [(520, 0.72, GREY_LINE), (585, 0.55, GREY_LINE),
             (650, 0.72, GREY_LINE), (715, 0.72, GREEN)]
    for y, frac, color in lines:
        x0 = xy(345)
        x1 = x0 + xy(334) * frac / 0.72
        draw.rounded_rectangle(
            [x0, xy(y), x1, xy(y + 34)], radius=xy(17), fill=color)
    return img


def make_icons(out_dir=None):
    """Write icon.png (1024) and multi-size icon.ico; return their paths."""
    out_dir = out_dir or os.path.dirname(os.path.abspath(__file__))
    os.makedirs(out_dir, exist_ok=True)
    png_path = os.path.join(out_dir, "icon.png")
    ico_path = os.path.join(out_dir, "icon.ico")
    img = render_icon(1024)
    img.save(png_path)
    img.save(ico_path, format="ICO",
             sizes=[(n, n) for n in SIZES])
    return png_path, ico_path


if __name__ == "__main__":
    png, ico = make_icons()
    print("Wrote", png)
    print("Wrote", ico)
