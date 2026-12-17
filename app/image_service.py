import os
import io
import gc
import json
import time
import threading
import re
import math
import functools
import collections
import ipaddress
import tempfile
import urllib.parse
import requests
from requests.adapters import HTTPAdapter
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance, ImageChops

_IMG_HTTP_SESSION = requests.Session()
_img_adapter = HTTPAdapter(pool_connections=25, pool_maxsize=25)
_IMG_HTTP_SESSION.mount("https://", _img_adapter)
_IMG_HTTP_SESSION.mount("http://", _img_adapter)

# Global process-wide semaphore capping concurrent 2400x2400 PIL pipelines to stay safely inside Render 512MB RAM
PIL_RENDER_SEMAPHORE = threading.Semaphore(
    max(1, int(os.environ.get("PIL_MAX_CONCURRENT", "1" if os.environ.get("RENDER") else "2")))
)
_HERO_CACHE_LOCK = threading.Lock()
_RAW_IMG_CACHE_LOCK = threading.Lock()
_IMG_CACHE_MAX_ITEMS = 0 if os.environ.get("RENDER") else 2


def _trim_linux_heap():
    """Returns freed glibc Pillow arenas back to the Linux kernel (prevents 512MB RSS ratchet on Render)."""
    if os.name == "posix":
        try:
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def clear_image_caches(clear_static_frames: bool = False):
    """Thread-safe cleanup of PIL image caches to reclaim RAM after rendering."""
    with _HERO_CACHE_LOCK:
        _HERO_PRODUCT_CACHE.clear()
    with _RAW_IMG_CACHE_LOCK:
        _RAW_IMG_CACHE.clear()
    if clear_static_frames:
        try:
            with _STATIC_FRAME_LOCK:
                _STATIC_FRAME_CACHE.clear()
        except Exception:
            pass
    gc.collect()
    _trim_linux_heap()


@functools.lru_cache(maxsize=24)
def load_font(name: str, size: int):
    # 1. Project bundled fonts in app/fonts/
    bundled = os.path.join(os.path.dirname(__file__), "fonts", name)
    if os.path.exists(bundled):
        try:
            return ImageFont.truetype(bundled, size)
        except Exception as e:
            print(f"[image_service] Failed loading bundled font {bundled}: {e}")
    # 2. Windows system fonts
    win_p = os.path.join("C:\\Windows\\Fonts", name)
    if os.path.exists(win_p):
        try:
            return ImageFont.truetype(win_p, size)
        except Exception as e:
            print(f"[image_service] Failed loading Windows font {win_p}: {e}")
    # 3. Linux system fonts
    for ldir in ["/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype", "/usr/share/fonts"]:
        lp = os.path.join(ldir, name)
        if os.path.exists(lp):
            try:
                return ImageFont.truetype(lp, size)
            except Exception as e:
                print(f"[image_service] Failed loading Linux font {lp}: {e}")
    print(f"[image_service] WARNING: Falling back to default bitmap font for {name} ({size}px)")
    return ImageFont.load_default()


try:
    from PIL import features as _pil_features
    HAS_RAQM = bool(_pil_features.check("raqm"))
except Exception:
    HAS_RAQM = False

_THAI_UPPER_VOWELS = set("\u0e31\u0e34\u0e35\u0e36\u0e37")   # ั ิ ี ึ ื
_THAI_TOP_MARKS = set("\u0e48\u0e49\u0e4a\u0e4b\u0e4c")        # ่ ้ ๊ ๋ ์


def _thai_split_stacked(text):
    """Pillow without libraqm has no GPOS mark stacking, so a tone mark that follows an upper vowel
    (e.g. จี้ นิ้ว ที่ เกี่ยว) collides with the vowel and disappears.
    Returns (stripped_text, [(index_in_stripped, mark_char)]) with those tone marks pulled out so they can be
    drawn separately, raised above the vowel."""
    out = []
    marks = []
    n = len(text)
    for i, ch in enumerate(text):
        after_upper_vowel = bool(out) and out[-1] in _THAI_UPPER_VOWELS
        before_sara_am = (i + 1 < n and text[i + 1] == "\u0e33")   # น้ำ ก๊ำ : tone sits above the nikhahit
        if ch in _THAI_TOP_MARKS and (after_upper_vowel or before_sara_am):
            marks.append((len(out), ch))
        else:
            out.append(ch)
    return "".join(out), marks


def _draw_thai_text(draw, xy, text, font, fill, anchor="ls", lift_ratio=0.2):
    """draw.text() replacement: uses native HarfBuzz (libraqm) GPOS Thai shaping when available (Linux/Render),
    and falls back to manual stacked tone-mark raising only when libraqm is unavailable (Windows)."""
    if HAS_RAQM:
        draw.text(xy, text, font=font, fill=fill, anchor=anchor)
        return
    stripped, marks = _thai_split_stacked(text)
    draw.text(xy, stripped, font=font, fill=fill, anchor=anchor)
    if marks:
        lift = font.size * lift_ratio
        for idx, mk in marks:
            pen = font.getlength(stripped[:idx])
            draw.text((xy[0] + pen, xy[1] - lift), mk, font=font, fill=fill, anchor=anchor)


AUTO_SPEC_TYPO_VER = "v6hd"

PROMPT_FILES = {
    "regular": "Prompt-Regular.ttf",
    "medium": "Prompt-Medium.ttf",
    "semibold": "Prompt-SemiBold.ttf",
    "bold": "Prompt-Bold.ttf",
}

# Ultra-crisp Auto-Spec typography (Leelawadee UI Bold/Regular — open counters, zero Thai tone collision, identical on Windows & Linux)
AUTO_SPEC_FONTS = {
    "regular": "leelawad.ttf",
    "medium": "leelawdb.ttf",
    "semibold": "leelawdb.ttf",
    "bold": "leelawdb.ttf",
}


def _text_alpha_curve(p):
    """Razor-sharp S-curve for text edges: eliminates outer blur halo (<38 -> 0) and solidifies stroke core (>188 -> 255)."""
    if p < 38:
        return 0
    if p > 188:
        return 255
    t = (p - 38.0) / (188.0 - 38.0)
    v = t * t * (3.0 - 2.0 * t)
    return int(255 * (v ** 0.78))


_TEXT_LUT = [_text_alpha_curve(i) for i in range(256)]


def measure_hq(text, weight="semibold", size=30):
    """Width in logical 1200p px of text rendered with the Ultra-Crisp Auto-Spec font (same on Windows & Linux)."""
    f = load_font(AUTO_SPEC_FONTS.get(weight, "leelawdb.ttf"), int(round(size * 4)))
    return f.getlength(text) / 4.0


def draw_hq(canvas, text, x, baseline, weight="semibold", size=30, color=(0, 0, 0)):
    """Draw Thai/Latin text for Auto-Spec at maximum sharpness (4x supersampled -> exact BOX area-averaging).
    Eliminates UnsharpMask halos and LUT stroke bloating so characters remain razor-sharp at both 2400px Ultra-HD and mobile screens.
    (x, baseline, size) are in logical 1200p coordinates and automatically scale to canvas resolution (e.g. 2400x2400)."""
    if not text:
        return 0
    hd_scale = canvas.width / 1200.0
    real_x = x * hd_scale
    real_baseline = baseline * hd_scale
    real_size = max(8, int(round(size * hd_scale)))

    S = 4
    f = load_font(AUTO_SPEC_FONTS.get(weight, "leelawdb.ttf"), real_size * S)
    stripped_t, _mk = (text, []) if HAS_RAQM else _thai_split_stacked(text)
    bb = f.getbbox(stripped_t, anchor="ls")
    if _mk or HAS_RAQM:
        bb = (bb[0], min(bb[1], bb[1] - int(real_size * 0.45 * S)), bb[2], bb[3])
    pad = 8
    ox = ((-bb[0]) // S + pad + 1) * S
    oy = ((-bb[1]) // S + pad + 1) * S
    w = ox + (bb[2] // S + pad + 2) * S
    h = oy + (bb[3] // S + pad + 2) * S
    layer = Image.new("L", (w, h), 0)
    _draw_thai_text(ImageDraw.Draw(layer), (ox, oy), text, f, 255, anchor="ls", lift_ratio=0.22)
    # Exact 4x4 subpixel BOX area-averaging: razor-sharp stems, smooth curves, zero halo ringing or stroke bloat
    a = layer.resize((w // S, h // S), Image.Resampling.BOX)
    tl = Image.new("RGBA", a.size, (color[0], color[1], color[2], 0))
    tl.putalpha(a)
    canvas.paste(tl, (int(round(real_x)) - ox // S, int(round(real_baseline)) - oy // S), tl)
    return (f.getlength(text) / S) / hd_scale


def fit_hq(text, weight, max_size, min_size, max_w):
    """Largest font size (<= max_size) whose rendered width fits max_w; returns (size, width)."""
    for sz in range(max_size, min_size - 1, -1):
        w = measure_hq(text, weight, sz)
        if w <= max_w:
            return sz, w
    return min_size, measure_hq(text, weight, min_size)


def split_two_lines(text):
    """Split text into 2 clean, balanced lines (prefers ' / ', before '(', or after ', ' so ranges never break awkwardly)."""
    text = str(text or "").strip()
    if " / " in text:
        parts = [p.strip() for p in text.split(" / ") if p.strip()]
        if len(parts) >= 2:
            mid = len(parts) // 2
            return " / ".join(parts[:mid]), " / ".join(parts[mid:])
    if "(" in text and text.index("(") > 0:
        i = text.index("(")
        return text[:i].strip(), text[i:].strip()
    if ", " in text:
        chunks = [c.strip() for c in text.split(", ") if c.strip()]
        if len(chunks) >= 2:
            best_c = min(
                range(1, len(chunks)),
                key=lambda k: abs(len(", ".join(chunks[:k]) + ",") - len(", ".join(chunks[k:])))
            )
            l1 = ", ".join(chunks[:best_c]) + ","
            l2 = ", ".join(chunks[best_c:])
            if min(len(l1), len(l2)) >= max(len(l1), len(l2)) * 0.35:
                return l1, l2
    words = text.split(" ")
    if len(words) < 2:
        return text, ""
    best = min(range(1, len(words)), key=lambda k: abs(len(" ".join(words[:k])) - len(" ".join(words[k:]))))
    return " ".join(words[:best]), " ".join(words[best:])


def remove_white_bg(img, threshold=235):
    """Ultra-fast exterior border floodfill (~45x faster than Python pixel BFS):
    floodfills exterior white background at ~240px and intersects with full-resolution white mask
    for pixel-exact silhouettes while protecting white interiors & blister packs."""
    img = img.convert('RGBA')
    w, h = img.size
    r, g, b, _ = img.split()
    min_rgb = ImageChops.darker(ImageChops.darker(r, g), b)
    full_white = min_rgb.point(lambda v: 255 if v >= threshold else 0, mode='L')

    scale = max(1, max(w, h) // 240)
    if scale > 1:
        sw, sh = max(1, w // scale), max(1, h // scale)
        small_white = full_white.resize((sw, sh), Image.Resampling.BOX).point(lambda v: 255 if v >= 245 else 0, mode='L')
        padded = Image.new('L', (sw + 2, sh + 2), 255)
        padded.paste(small_white, (1, 1))
        ImageDraw.floodfill(padded, (0, 0), 128, thresh=0)
        small_ext = padded.crop((1, 1, sw + 1, sh + 1)).point(lambda v: 255 if v == 128 else 0, mode='L')
        small_ext = small_ext.filter(ImageFilter.MaxFilter(5))
        ext_full = small_ext.resize((w, h), Image.Resampling.BILINEAR).point(lambda v: 255 if v > 64 else 0, mode='L')
        bg_mask = ImageChops.darker(ext_full, full_white)
    else:
        padded = Image.new('L', (w + 2, h + 2), 255)
        padded.paste(full_white, (1, 1))
        ImageDraw.floodfill(padded, (0, 0), 128, thresh=0)
        bg_mask = padded.crop((1, 1, w + 1, h + 1)).point(lambda v: 255 if v == 128 else 0, mode='L')

    alpha = ImageChops.invert(bg_mask)
    img.putalpha(alpha)

    # Clean isolated noise specks from alpha mask before computing bounding box
    alpha_clean = alpha.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))
    bbox = alpha_clean.getbbox()
    if bbox:
        return img.crop(bbox)
    bbox_raw = alpha.getbbox()
    if bbox_raw:
        return img.crop(bbox_raw)
    return img

# Shopee overlays its "ส่งฟรี" (free shipping) + "ส่วนลด" (discount) badges on the bottom-left corner of the cover.
# Measured on a 1200x1200 cover: badges occupy x 0..~700, y ~1030..1200. Keep every important element out of it.
SHOPEE_BADGE_ZONE = (0, 1030, 705, 1200)
COVER_SAFE_BOTTOM = 1012   # product / text must end above this line (x < SHOPEE_BADGE_ZONE[2])
COVER_SAFE_TOP = 135       # keep clear of the shop header


def nonwhite_bbox(img, threshold=238):
    """Bounding box (l, t, r, b) of non-white pixels of an image (None if blank)."""
    g = img.convert('L').point(lambda v: 255 if v < threshold else 0)
    return g.getbbox()


def resize_hq(img, size):
    """High-quality resize: LANCZOS (+ reducing_gap off) for crisp, alias-free scaling."""
    if img.size == tuple(size):
        return img.copy()
    return img.resize(tuple(size), Image.Resampling.LANCZOS)


def enhance_product(img, sharp=1.0, contrast=1.07, color=1.08):
    """Studio-style enhancement on RGB channels only (alpha untouched):
    sharpen edges (unsharp mask), boost contrast and color so tools look rich and glossy.
    Closes every intermediate Pillow buffer immediately so 2400px renders stay safe inside 512MB RAM."""
    if img.mode == 'RGB':
        c1 = ImageEnhance.Contrast(img).enhance(contrast)
        c2 = ImageEnhance.Color(c1).enhance(color)
        c1.close()
        out_rgb = c2.filter(ImageFilter.UnsharpMask(radius=1.2, percent=int(70 * sharp), threshold=4))
        c2.close()
        return out_rgb

    img_rgba = img if img.mode == 'RGBA' else img.convert('RGBA')
    r, g, b, a = img_rgba.split()
    if img_rgba is not img:
        img_rgba.close()
    rgb0 = Image.merge('RGB', (r, g, b))
    r.close(); g.close(); b.close()
    rgb1 = ImageEnhance.Contrast(rgb0).enhance(contrast)
    rgb0.close()
    rgb2 = ImageEnhance.Color(rgb1).enhance(color)
    rgb1.close()
    rgb3 = rgb2.filter(ImageFilter.UnsharpMask(radius=1.2, percent=int(70 * sharp), threshold=4))
    rgb2.close()
    # soften only the alpha edge (0.5px) for a smooth, natural cut-out outline
    a_blur = a.filter(ImageFilter.GaussianBlur(0.5))
    a.close()
    out = rgb3.convert('RGBA')
    rgb3.close()
    out.putalpha(a_blur)
    a_blur.close()
    return out


def make_contact_shadow(prod_rgba, opacity=0.30):
    """Thin contact shadow that only exists directly under the lowest pixels of the product.
    Shape is derived from the product's own silhouette (no long gray bar).
    Returns (shadow_rgba, offset_y_from_product_bottom)."""
    alpha = prod_rgba.split()[-1]
    w, h = alpha.size
    band_h = max(6, int(h * 0.035))
    band = alpha.crop((0, h - band_h, w, h))
    # collapse the bottom band into a flat footprint
    foot_h = 9
    foot = band.resize((w, foot_h), Image.Resampling.BILINEAR)
    foot = foot.point(lambda v: 255 if v > 90 else 0)
    pad = 14
    layer = Image.new('L', (w + pad * 2, foot_h + pad * 2), 0)
    layer.paste(foot, (pad, pad))
    layer = layer.filter(ImageFilter.GaussianBlur(4.5))
    layer = layer.point(lambda v: int(v * opacity))
    shadow = Image.new('RGBA', layer.size, (30, 30, 30, 0))
    shadow.putalpha(layer)
    return shadow, pad


def draw_aa_rounded_rect(canvas, box, radius, fill=None, outline=None, width=1):
    """Anti-aliased 4x supersampled rounded rectangle. Scales coordinates automatically with canvas resolution."""
    hd_scale = canvas.width / 1200.0
    x0 = int(round(box[0] * hd_scale))
    y0 = int(round(box[1] * hd_scale))
    x1 = int(round(box[2] * hd_scale))
    y1 = int(round(box[3] * hd_scale))
    w = x1 - x0
    h = y1 - y0
    if w <= 0 or h <= 0:
        return
    S = 3 if hd_scale >= 2.0 else 4
    pad = 4
    im = Image.new('RGBA', ((w + pad * 2) * S, (h + pad * 2) * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    r_px = int(round(radius * hd_scale * S))
    w_px = int(round(width * hd_scale * S)) if outline else 0
    d.rounded_rectangle(
        [pad * S, pad * S, (pad + w) * S - 1, (pad + h) * S - 1],
        radius=r_px,
        fill=fill,
        outline=outline,
        width=w_px
    )
    down = im.resize((w + pad * 2, h + pad * 2), Image.Resampling.LANCZOS)
    canvas.paste(down, (x0 - pad, y0 - pad), down)


def draw_smooth_hexagon(canvas, cx, cy, radius, fill_color, icon_str=None):
    """Draws an anti-aliased hexagon and optional crisp vector icon inside it (scales with canvas resolution)."""
    hd_scale = canvas.width / 1200.0
    real_cx = int(round(cx * hd_scale))
    real_cy = int(round(cy * hd_scale))
    real_r = int(round(radius * hd_scale))
    S = 4
    box_r = int(real_r * 1.15)
    sz = box_r * 2 * S
    im = Image.new('RGBA', (sz, sz), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    hcx = sz / 2.0
    hcy = sz / 2.0
    r_s = real_r * S
    pts = []
    for i in range(6):
        angle = math.radians(30 + i * 60)
        pts.append((hcx + r_s * 0.92 * math.cos(angle), hcy + r_s * 0.92 * math.sin(angle)))
    d.polygon(pts, fill=fill_color)

    if icon_str is not None:
        white = (255, 255, 255, 255)
        ic = str(icon_str or '⚡').strip()
        if '📏' in ic or '📐' in ic:
            # Crisp vector angled ruler with tick marks
            angle = math.radians(-45)
            cos_a, sin_a = math.cos(angle), math.sin(angle)
            def _rot(x, y):
                return (hcx + x * cos_a - y * sin_a, hcy + x * sin_a + y * cos_a)
            rw, rh = r_s * 0.92, r_s * 0.36
            rect_pts = [_rot(-rw/2, -rh/2), _rot(rw/2, -rh/2), _rot(rw/2, rh/2), _rot(-rw/2, rh/2)]
            d.polygon(rect_pts, fill=white)
            for t_i in range(-3, 4):
                tx = t_i * (rw / 8.0)
                th = rh * (0.55 if t_i % 2 == 0 else 0.36)
                d.line([_rot(tx, -rh/2), _rot(tx, -rh/2 + th)], fill=fill_color, width=max(2, int(r_s * 0.07)))
        elif '🔘' in ic or '⚙' in ic:
            # Crisp concentric precision rings
            r_out = r_s * 0.50
            r_mid = r_s * 0.34
            r_in = r_s * 0.20
            d.ellipse([hcx - r_out, hcy - r_out, hcx + r_out, hcy + r_out], fill=white)
            d.ellipse([hcx - r_mid, hcy - r_mid, hcx + r_mid, hcy + r_mid], fill=fill_color)
            d.ellipse([hcx - r_in, hcy - r_in, hcx + r_in, hcy + r_in], fill=white)
        elif '⏱' in ic or '🔄' in ic:
            # Crisp vector stopwatch / gauge
            r_out = r_s * 0.46
            r_in = r_s * 0.32
            oy = r_s * 0.04
            d.ellipse([hcx - r_out, hcy - r_out + oy, hcx + r_out, hcy + r_out + oy], fill=white)
            d.ellipse([hcx - r_in, hcy - r_in + oy, hcx + r_in, hcy + r_in + oy], fill=fill_color)
            bw, bh = r_s * 0.22, r_s * 0.10
            d.rectangle([hcx - bw/2, hcy - r_out - bh*0.7, hcx + bw/2, hcy - r_out + bh*0.5], fill=white)
            d.line([(hcx, hcy + oy), (hcx, hcy - r_s*0.16)], fill=white, width=max(2, int(r_s * 0.09)))
            d.line([(hcx, hcy + oy), (hcx + r_s*0.16, hcy + oy)], fill=white, width=max(2, int(r_s * 0.09)))
        elif '🛡' in ic or '✔' in ic or '✅' in ic:
            # Crisp mini checkmark
            chk = [
                (hcx - r_s * 0.28, hcy + r_s * 0.02),
                (hcx - r_s * 0.06, hcy + r_s * 0.24),
                (hcx + r_s * 0.32, hcy - r_s * 0.22)
            ]
            d.line(chk, fill=white, width=max(3, int(r_s * 0.14)), joint='curve')
        else:
            # Crisp high-voltage lightning bolt
            bolt = [
                (hcx + r_s * 0.08, hcy - r_s * 0.52),
                (hcx - r_s * 0.28, hcy + r_s * 0.04),
                (hcx - r_s * 0.02, hcy + r_s * 0.04),
                (hcx - r_s * 0.12, hcy + r_s * 0.52),
                (hcx + r_s * 0.28, hcy - r_s * 0.06),
                (hcx + r_s * 0.02, hcy - r_s * 0.06),
            ]
            d.polygon(bolt, fill=white)

    down = im.resize((box_r * 2, box_r * 2), Image.Resampling.LANCZOS)
    canvas.paste(down, (real_cx - box_r, real_cy - box_r), down)


def draw_vector_shield(canvas, cx, cy, size=52, fill_color=(239, 28, 37)):
    hd_scale = canvas.width / 1200.0
    real_cx = int(round(cx * hd_scale))
    real_cy = int(round(cy * hd_scale))
    real_size = int(round(size * hd_scale))
    scale = 4
    sz = real_size * scale
    im = Image.new('RGBA', (sz, sz), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    w = sz * 0.82
    h = sz * 0.96
    x0 = (sz - w) / 2
    y0 = (sz - h) / 2
    x1 = x0 + w
    y1 = y0 + h

    pts = [
        (x0, y0),
        (x1, y0),
        (x1, y0 + h * 0.54),
        (sz / 2, y1),
        (x0, y0 + h * 0.54)
    ]
    d.polygon(pts, fill=fill_color)

    chk = [
        (sz * 0.35, sz * 0.46),
        (sz * 0.47, sz * 0.59),
        (sz * 0.69, sz * 0.33)
    ]
    d.line(chk, fill=(255, 255, 255, 255), width=int(scale * 4.5 * hd_scale), joint='curve')

    down = im.resize((real_size, real_size), Image.Resampling.LANCZOS)
    canvas.paste(down, (real_cx - real_size // 2, real_cy - real_size // 2), down)

def _save_jpeg_atomic(img_rgb, output_path, quality=86):
    """Writes crisp baseline JPEG atomically via temp file + os.replace (~500KB at 2400x2400, zero progressive RAM spike)."""
    abs_out = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(abs_out), exist_ok=True)
    tmp_path = f"{abs_out}.{threading.get_ident()}.{int(time.time() * 1000)}.tmp"
    eff_q = min(max(int(quality or 86), 70), 86)
    try:
        img_rgb.save(tmp_path, "JPEG", quality=eff_q, subsampling=2, optimize=True)
        os.replace(tmp_path, abs_out)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def get_official_brand_logo(brand_name):
    if not brand_name:
        return None
    b_clean = re.sub(r'[^a-zA-Z0-9]', '', str(brand_name)).upper()
    if not b_clean:
        return None
    official_dir = os.path.abspath("assets/logos/official")
    candidates = [
        os.path.join(official_dir, f"{str(brand_name).lower()}_official_clean.png"),
        os.path.join(official_dir, f"{b_clean}.png"),
        os.path.join(official_dir, f"{str(brand_name).upper()}.png"),
        os.path.join(official_dir, f"{str(brand_name).lower()}.png"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    # Case-insensitive & punctuation-insensitive fallback (e.g. V-TECH <-> VTECH, WD-40 <-> WD40, DONG CHENG <-> DONGCHENG)
    try:
        if os.path.isdir(official_dir):
            for fn in os.listdir(official_dir):
                if not fn.lower().endswith(".png"):
                    continue
                stem_clean = re.sub(r'[^a-zA-Z0-9]', '', os.path.splitext(fn)[0]).upper()
                if stem_clean == b_clean:
                    return os.path.join(official_dir, fn)
    except Exception:
        pass
    return None

_HERO_PRODUCT_CACHE = collections.OrderedDict()

def _get_prepared_hero_product(raw_img_path_or_url, hd_s):
    """Returns cached (resized_prod, shadow_img, pos_x, pos_y, sh_x, sh_y) so editing cover text re-renders in <0.15s."""
    cache_key = (str(raw_img_path_or_url).strip(), int(hd_s))
    with _HERO_CACHE_LOCK:
        if cache_key in _HERO_PRODUCT_CACHE:
            _HERO_PRODUCT_CACHE.move_to_end(cache_key)
            return _HERO_PRODUCT_CACHE[cache_key]

    raw_im = fetch_image_safe(raw_img_path_or_url)
    prod_img = remove_white_bg(raw_im)
    if not prod_img:
        return None

    bbox = prod_img.getbbox()
    if bbox:
        pad = 4
        x1 = max(0, bbox[0] - pad)
        y1 = max(0, bbox[1] - pad)
        x2 = min(prod_img.width, bbox[2] + pad)
        y2 = min(prod_img.height, bbox[3] + pad)
        prod_crop = prod_img.crop((x1, y1, x2, y2))
    else:
        prod_crop = prod_img

    cw, ch = prod_crop.size
    box_left = 388 * hd_s
    box_right = 1164 * hd_s
    box_top = 140 * hd_s
    box_bottom = 985 * hd_s

    box_w = box_right - box_left
    box_h = box_bottom - box_top

    scale = min(box_w / cw, box_h / ch)
    tgt_w = int(cw * scale)
    tgt_h = int(ch * scale)

    pos_x = box_left + (box_w - tgt_w) // 2
    pos_y = box_top + (box_h - tgt_h) // 2

    resized_prod = resize_hq(prod_crop, (tgt_w, tgt_h))
    up = max(tgt_w / max(cw, 1), tgt_h / max(ch, 1))
    adaptive_sharp = 1.0 if up <= 1.0 else max(0.45, 1.2 / up)
    resized_prod = enhance_product(resized_prod, sharp=adaptive_sharp)
    shadow_img, sh_x, sh_y = None, 0, 0
    try:
        shadow_img, sh_pad = make_contact_shadow(resized_prod)
        sh_x = pos_x - sh_pad
        sh_y = pos_y + tgt_h - sh_pad - 2 * hd_s
    except Exception as e:
        print(f"Contact shadow skipped: {e}")

    res_tuple = (resized_prod, shadow_img, pos_x, pos_y, sh_x, sh_y)
    if _IMG_CACHE_MAX_ITEMS > 0:
        with _HERO_CACHE_LOCK:
            _HERO_PRODUCT_CACHE[cache_key] = res_tuple
            _HERO_PRODUCT_CACHE.move_to_end(cache_key)
            while len(_HERO_PRODUCT_CACHE) > _IMG_CACHE_MAX_ITEMS:
                _HERO_PRODUCT_CACHE.popitem(last=False)
    return res_tuple

def generate_auto_spec_cover(
    raw_img_path_or_url,
    output_path,
    brand=None,
    sku="",
    badge_text=None,
    custom_footer=None,
    shop_name="MEGATOOL",
    shop_subtitle="เมก้า ทูล",
    overwrite=True,
    custom_model=None,
    custom_category=None,
    custom_hero_pills=None,
    custom_spec_cards=None,
    custom_trust_s1=None,
    custom_trust_s2=None
):
    with PIL_RENDER_SEMAPHORE:
        return _generate_auto_spec_cover_impl(
            raw_img_path_or_url=raw_img_path_or_url,
            output_path=output_path,
            brand=brand,
            sku=sku,
            badge_text=badge_text,
            custom_footer=custom_footer,
            shop_name=shop_name,
            shop_subtitle=shop_subtitle,
            overwrite=overwrite,
            custom_model=custom_model,
            custom_category=custom_category,
            custom_hero_pills=custom_hero_pills,
            custom_spec_cards=custom_spec_cards,
            custom_trust_s1=custom_trust_s1,
            custom_trust_s2=custom_trust_s2,
        )


def _generate_auto_spec_cover_impl(
    raw_img_path_or_url,
    output_path,
    brand=None,
    sku="",
    badge_text=None,
    custom_footer=None,
    shop_name="MEGATOOL",
    shop_subtitle="เมก้า ทูล",
    overwrite=True,
    custom_model=None,
    custom_category=None,
    custom_hero_pills=None,
    custom_spec_cards=None,
    custom_trust_s1=None,
    custom_trust_s2=None
):
    """
    Auto-Spec Product Cover Template (Ultra-HD 2400x2400 Human Designer Architecture):
    - 2400x2400px (2x Ultra-HD) official shop background framing
    - Manufacturer brand logo (Makita, POLO, 3M, Dongcheng, Jasic, etc.)
    - Category Title + Model Pill + Highlight Tags with razor-sharp supersampled typography
    - 4 Authentic Spec Cards with vector hexagons and vector icons
    - Compact Trust & Warranty Guarantee Card
    - HERO PRODUCT: Auto-cropped to actual silhouette, scaled to maximum possible size
    """
    HD_S = 2
    canvas_size = 1200 * HD_S
    s_low = (shop_name or "").strip().lower()
    is_bigpower = bool(s_low and ('bigpower' in s_low or 'big power' in s_low or 'shop2' in s_low or 'shop_2' in s_low))
    is_mega = not is_bigpower and (not s_low or 'mega' in s_low or 'zonix' in s_low or 'shop1' in s_low or 'shop_1' in s_low)
    if is_bigpower:
        official_shop_name = "BIGPOWER TOOLS"
    elif is_mega:
        official_shop_name = "MEGATOOL"
    else:
        official_shop_name = shop_name.strip()

    RED = (239, 28, 37, 255)
    TOOL_NAVY = (15, 62, 104, 255)
    theme_color = TOOL_NAVY if is_bigpower else RED
    theme_rgb = (theme_color[0], theme_color[1], theme_color[2])

    canvas = generate_cover(
        "",
        None,
        badge_text=badge_text,
        shop_name=official_shop_name,
        overwrite=True,
        template_type="standard",
        return_image=True
    )
    draw = ImageDraw.Draw(canvas)

    from app.ktw_service import get_product_detail, clean_brand_name
    detail = None
    if sku:
        try:
            detail = get_product_detail(sku)
        except Exception as e:
            print(f"Error fetching detail for {sku}: {e}")

    raw_b = (brand or "").strip()
    if raw_b.upper() in ("KTW", "OTHER", "GENUINE"):
        raw_b = ""
    detected_brand = raw_b or clean_brand_name(detail.get('manufacturer') if detail else None, sku) or ""
    defaults = get_auto_cover_defaults(sku, detail=detail, shop_name=official_shop_name)

    # 1. Category title (Customizable)
    if custom_category and str(custom_category).strip():
        category_title = str(custom_category).strip()
    else:
        category_title = defaults.get("category_title", "เครื่องมือช่างคุณภาพ")

    # 2. Model Name (Customizable)
    if custom_model and str(custom_model).strip():
        model_code = str(custom_model).strip()
        model_name = f"รุ่น {model_code}" if not model_code.startswith("รุ่น") else model_code
    else:
        model_name = defaults.get("model_name", "รุ่นยอดนิยม")

    # 3. Spec Cards (Customizable with Deduplication Fallback)
    if custom_spec_cards and isinstance(custom_spec_cards, list) and len(custom_spec_cards) > 0:
        spec_cards = []
        for sp in custom_spec_cards[:4]:
            if isinstance(sp, dict) and sp.get('label') and sp.get('val'):
                spec_cards.append({
                    "icon": sp.get('icon', '⚡'),
                    "label": str(sp.get('label')).strip(),
                    "val": str(sp.get('val')).strip()
                })
        if not spec_cards:
            spec_cards = defaults.get("spec_cards", [])
    else:
        spec_cards = defaults.get("spec_cards", [])

    # 4. Hero Highlights (Sub-Pill Badges Customizable)
    if custom_hero_pills and isinstance(custom_hero_pills, list) and len(custom_hero_pills) > 0:
        hero_pills = [str(p).strip() for p in custom_hero_pills if str(p).strip()][:2]
    else:
        hero_pills = defaults.get("hero_pills", ["สินค้าของแท้ 100%"])

    # 5. Trust Card lines (Customizable)
    trust_s1 = str(custom_trust_s1).strip() if (custom_trust_s1 and str(custom_trust_s1).strip()) else defaults.get("trust_s1", "จัดส่งด่วนจากไทย 100%")
    trust_s2 = str(custom_trust_s2).strip() if (custom_trust_s2 and str(custom_trust_s2).strip()) else defaults.get("trust_s2", "สต็อกไทย ได้รับของรวดเร็ว")

    # --- HERO PRODUCT PLACEMENT (Never silently produce a blank product cover when source image fails!) ---
    if raw_img_path_or_url:
        hero_layer = _get_prepared_hero_product(raw_img_path_or_url, HD_S)
        if not hero_layer:
            raise RuntimeError(f"Failed to load hero product image for {sku}: {raw_img_path_or_url}")
        resized_prod, shadow_img, pos_x, pos_y, sh_x, sh_y = hero_layer
        if shadow_img is not None:
            canvas.paste(shadow_img, (sh_x, sh_y), shadow_img)
        canvas.paste(resized_prod, (pos_x, pos_y), resized_prod)

    # Official Brand Logo ONLY: Optical Sizing Standard (Auto-Crop + Perceived Visual Weight)
    brand_logo_p = get_official_brand_logo(detected_brand) if detected_brand else None
    if brand_logo_p and os.path.exists(brand_logo_p):
        try:
            with Image.open(brand_logo_p) as _b_src:
                b_img = _b_src.convert('RGBA')
            alpha_b = b_img.split()[-1]
            b_bbox = alpha_b.getbbox()
            # If logo has an opaque white margin (alpha fills entire canvas, e.g. TRANE.png), crop outer white padding
            if b_bbox == (0, 0, b_img.width, b_img.height):
                bg_w = Image.new('RGB', b_img.size, (255, 255, 255))
                bg_w.paste(b_img, mask=alpha_b)
                diff_w = ImageChops.difference(bg_w, Image.new('RGB', b_img.size, (255, 255, 255))).convert('L')
                vis_bb = diff_w.point(lambda p: 255 if p > 12 else 0).getbbox()
                if vis_bb:
                    b_bbox = vis_bb
            if b_bbox:
                b_img = b_img.crop(b_bbox)
            bw, bh = b_img.size
            ratio = bw / max(bh, 1)

            max_box_w = 264 * HD_S
            if ratio >= 1.6:
                max_box_h = 76 * HD_S
                target_area = 15500 * (HD_S * HD_S)
            elif ratio >= 1.15:
                max_box_h = 84 * HD_S
                target_area = 12800 * (HD_S * HD_S)
            else:
                # Tall/square badges (e.g. TRANE, EBARA): allow taller box so badge text stays clearly legible
                max_box_h = 98 * HD_S
                target_area = 14000 * (HD_S * HD_S)
            scale_area = math.sqrt(target_area / (bw * bh))
            b_scale = min(scale_area, max_box_w / bw, max_box_h / bh)

            if bh * b_scale < 52 * HD_S and bw * ((52 * HD_S) / bh) <= max_box_w:
                b_scale = (52 * HD_S) / bh

            tgt_bw = max(1, int(bw * b_scale))
            tgt_bh = max(1, int(bh * b_scale))
            brand_logo = b_img.resize((tgt_bw, tgt_bh), Image.Resampling.LANCZOS)

            logo_y = max(28 * HD_S, 32 * HD_S + (74 * HD_S - tgt_bh) // 2)
            canvas.paste(brand_logo, (44 * HD_S, logo_y), brand_logo)
        except Exception as e:
            print(f"Error placing brand logo: {e}")

    # Approved Style 2B: Razor-sharp Pure Jet-Black headings > Deep Slate-Charcoal answers across ALL shops (MEGATOOL, BigPower Tools, future shops)
    TEXT_LABEL = (0, 0, 0)
    TEXT_VAL = (55, 65, 81)
    trust_s1_color = theme_rgb if is_bigpower else (0, 0, 0)
    trust_s2_color = TEXT_VAL

    DIVIDER_COLOR = (205, 210, 218, 255)
    WHITE = (255, 255, 255, 255)
    COL_L = 44
    COL_R = 376   # clean balanced left column (product starts safely at x >= 388, zero overlap)
    max_text_w = COL_R - COL_L

    # --- Title (category): smart pixel-scan of pure white canvas space in the title band ---
    # ONLY the product category title may extend into guaranteed white space to the right (never touching product pixels, shop logo, or spec cards)
    def _find_title_white_right_limit(cv, hd_s, y0_1200=120, y1_1200=198, min_r=384, max_r=860):
        try:
            x0 = int(min_r * hd_s)
            x1 = int(max_r * hd_s)
            y0 = int(y0_1200 * hd_s)
            y1 = int(y1_1200 * hd_s)
            strip = cv.crop((x0, y0, x1, y1)).convert('RGB')
            r_c, g_c, b_c = strip.split()
            min_rgb = ImageChops.darker(ImageChops.darker(r_c, g_c), b_c)
            nonwhite = min_rgb.point(lambda v: 255 if v < 242 else 0, mode='L')
            bb = nonwhite.getbbox()
            if not bb:
                return max_r
            first_obs_1200 = min_r + (bb[0] / float(hd_s))
            return max(min_r, min(max_r, int(first_obs_1200) - 24))
        except Exception:
            return min_r

    title_right_r = _find_title_white_right_limit(canvas, HD_S, y0_1200=120, y1_1200=198, min_r=384, max_r=860)
    title_w_limit = title_right_r - COL_L
    t_sz, _tw = fit_hq(category_title, "bold", 54, 36, title_w_limit)
    if t_sz < 42 and ' ' in category_title:
        # Even if wrapping to 2 lines, scan white space across the 2-line band (y=120..238)
        title_2l_r = _find_title_white_right_limit(canvas, HD_S, y0_1200=120, y1_1200=238, min_r=384, max_r=660)
        title_2l_w = title_2l_r - COL_L
        tl1, tl2 = split_two_lines(category_title)
        s1, _ = fit_hq(tl1, "bold", 46, 36, title_2l_w)
        s2, _ = fit_hq(tl2, "bold", 46, 36, title_2l_w)
        tsz2 = min(s1, s2)
        draw_hq(canvas, tl1, COL_L, 174, "bold", tsz2, TEXT_LABEL)
        draw_hq(canvas, tl2, COL_L, 174 + int(round(tsz2 * 1.16)), "bold", tsz2, TEXT_LABEL)
        pill_top = 174 + int(round(tsz2 * 1.16)) + 16
    else:
        t_sz1, _ = fit_hq(category_title, "bold", 54, 34, title_w_limit)
        draw_hq(canvas, category_title, COL_L, 178, "bold", t_sz1, TEXT_LABEL)
        pill_top = 200

    # --- Model pill (balanced Option 2 sizing) ---
    pill_h = 64
    m_sz, m_w = fit_hq(model_name, "bold", 36, 20, max_text_w - 26)
    pill_w = min(max_text_w, int(m_w) + 28)
    draw_aa_rounded_rect(canvas, [COL_L, pill_top, COL_L + pill_w, pill_top + pill_h], radius=12, fill=theme_color)
    draw_hq(canvas, model_name, COL_L + (pill_w - m_w) / 2.0, pill_top + pill_h // 2 + int(m_sz * 0.35), "bold", m_sz, (255, 255, 255))

    # --- Highlight sub-pills (enlarged clear key feature badges under model pill) ---
    curr_y = pill_top + pill_h + 13
    sub_bg = (238, 244, 252, 255) if is_bigpower else (255, 238, 239, 255)
    sub_border = (170, 194, 224, 255) if is_bigpower else (250, 165, 168, 255)

    clean_pills = []
    for hp in hero_pills[:2]:
        hp_clean = hp.strip()
        if ',' in hp_clean and len(hp_clean) > 28:
            hp_clean = hp_clean.split(',')[0].strip()
        if len(hp_clean) > 36:
            hp_clean = hp_clean[:35].rstrip(' ,-/')
        clean_pills.append(hp_clean)

    for hp in clean_pills:
        hp_sz, hp_w = fit_hq(hp, "bold", 29, 20, max_text_w - 18)
        ph = 48
        bw_ = min(max_text_w, int(hp_w) + 22)
        draw_aa_rounded_rect(canvas, [COL_L, curr_y, COL_L + bw_, curr_y + ph], radius=9, fill=sub_bg, outline=sub_border, width=2)
        draw_hq(canvas, hp, COL_L + (bw_ - hp_w) / 2.0, curr_y + ph // 2 + int(hp_sz * 0.35), "bold", hp_sz, TEXT_LABEL)
        curr_y += ph + 8

    # --- Spec rows (Style 2B: Label 31 Pure Black > Value 25 Slate Charcoal, balanced airy spacing) ---
    spec_top = curr_y + 12
    n_rows = max(1, len(spec_cards[:4]))
    trust_card_h = 86
    bottom_limit = COVER_SAFE_BOTTOM - 4
    avail = bottom_limit - spec_top - trust_card_h - 14
    spec_row_h = max(100, min(132, avail // n_rows))

    hex_radius = 24
    hex_center_x = COL_L + hex_radius
    hex_fill = (18, 56, 88, 255) if is_bigpower else (215, 25, 33, 255)
    text_x = hex_center_x + hex_radius + 13
    val_max_w = COL_R - text_x

    # Clear typographic hierarchy: Heading (Label) is always larger & darker than Answer (Value)
    STD_LABEL_SZ = 31
    STD_VAL_SZ = 25
    STD_VAL_2LINE_SZ = 23

    for idx, sp in enumerate(spec_cards[:4]):
        r_y = spec_top + idx * spec_row_h
        h_cy = r_y + spec_row_h // 2 - 2

        draw_smooth_hexagon(canvas, hex_center_x, h_cy, hex_radius, fill_color=hex_fill, icon_str=sp.get('icon', '⚡'))

        lbl = sp.get('label', '')
        val = sp.get('val', '')
        if 'รอบ/นาที' in val and val.count('รอบ/นาที') > 1:
            speeds = [s.strip() for s in re.split(r',\s+(?=\d)', val) if s.strip()]
            if len(speeds) >= 2:
                val = f"{speeds[0]} / {speeds[-1]}"

        l_sz, _ = fit_hq(lbl, "bold", STD_LABEL_SZ, 25, val_max_w)
        val_cap_1 = min(STD_VAL_SZ, l_sz - 5)
        v_sz, v_w = fit_hq(val, "bold", val_cap_1, 21, val_max_w)
        if v_w <= val_max_w and v_sz >= 21:
            draw_hq(canvas, lbl, text_x, h_cy - 6, "bold", l_sz, TEXT_LABEL)
            draw_hq(canvas, val, text_x, h_cy + int(v_sz * 1.15) + 4, "bold", v_sz, TEXT_VAL)
        else:
            ln1, ln2 = split_two_lines(val)
            val_cap_2 = min(STD_VAL_2LINE_SZ, l_sz - 5)
            sz1, _ = fit_hq(ln1, "bold", val_cap_2, 18, val_max_w)
            sz2, _ = fit_hq(ln2, "bold", val_cap_2, 18, val_max_w) if ln2 else (val_cap_2, 0)
            v2_sz = min(sz1, sz2)
            line_step = int(round(v2_sz * 1.26))
            draw_hq(canvas, lbl, text_x, h_cy - 22, "bold", l_sz, TEXT_LABEL)
            draw_hq(canvas, ln1, text_x, h_cy + 10, "bold", v2_sz, TEXT_VAL)
            if ln2:
                draw_hq(canvas, ln2, text_x, h_cy + 10 + line_step, "bold", v2_sz, TEXT_VAL)

        div_y = r_y + spec_row_h - 2
        draw.line([(COL_L * HD_S, div_y * HD_S), (COL_R * HD_S, div_y * HD_S)], fill=DIVIDER_COLOR, width=2 * HD_S)

    # --- Trust card ---
    trust_card_y = spec_top + n_rows * spec_row_h + 14
    trust_card_w = COL_R + 8 - COL_L
    card_bg = (247, 250, 253, 255) if is_bigpower else (255, 246, 246, 255)
    card_outline = (206, 218, 234, 255) if is_bigpower else (250, 205, 207, 255)
    draw_aa_rounded_rect(canvas, [COL_L, trust_card_y, COL_L + trust_card_w, trust_card_y + trust_card_h], radius=12, fill=card_bg, outline=card_outline, width=2)

    shield_cx = COL_L + 28
    shield_cy = trust_card_y + trust_card_h // 2
    draw_vector_shield(canvas, shield_cx, shield_cy, size=38, fill_color=theme_rgb)

    trust_txt_x = COL_L + 56
    tr_max_w = COL_L + trust_card_w - 10 - trust_txt_x
    s1_sz, _ = fit_hq(trust_s1, "bold", 24, 18, tr_max_w)
    s2_sz, _ = fit_hq(trust_s2, "bold", 20, 16, tr_max_w)
    draw_hq(canvas, trust_s1, trust_txt_x, trust_card_y + int(trust_card_h * 0.43), "bold", s1_sz, trust_s1_color)
    draw_hq(canvas, trust_s2, trust_txt_x, trust_card_y + int(trust_card_h * 0.78), "bold", s2_sz, trust_s2_color)

    final_rgb = canvas.convert('RGB')
    try:
        canvas.close()
    except Exception:
        pass
    try:
        _save_jpeg_atomic(final_rgb, output_path, quality=95)
    finally:
        try:
            final_rgb.close()
        except Exception:
            pass
    gc.collect()
    _trim_linux_heap()
    return output_path


def generate_cover(
    raw_img_path_or_url,
    output_path,
    brand=None,
    sku="",
    badge_text=None,
    custom_footer=None,
    shop_name="MEGATOOL",
    shop_subtitle="เมก้า ทูล",
    overwrite=True,
    template_type="standard",
    custom_model=None,
    custom_category=None,
    custom_hero_pills=None,
    custom_spec_cards=None,
    custom_trust_s1=None,
    custom_trust_s2=None,
    return_image=False,
    hd_scale=2
):
    if template_type == "auto_spec":
        return generate_auto_spec_cover(
            raw_img_path_or_url=raw_img_path_or_url,
            output_path=output_path,
            brand=brand,
            sku=sku,
            badge_text=badge_text,
            custom_footer=custom_footer,
            shop_name=shop_name,
            shop_subtitle=shop_subtitle,
            overwrite=overwrite,
            custom_model=custom_model,
            custom_category=custom_category,
            custom_hero_pills=custom_hero_pills,
            custom_spec_cards=custom_spec_cards,
            custom_trust_s1=custom_trust_s1,
            custom_trust_s2=custom_trust_s2
        )
    if not return_image and not overwrite and output_path and os.path.exists(output_path) and os.path.getsize(output_path) > 1000:
        return output_path

    if not return_image:
        # Fetch raw product photo BEFORE acquiring PIL_RENDER_SEMAPHORE so network I/O overlaps in parallel!
        prefetched_raw = None
        if raw_img_path_or_url:
            prefetched_raw = fetch_image_safe(raw_img_path_or_url)
            if prefetched_raw is None:
                raise RuntimeError(f"Failed to load product image: {raw_img_path_or_url}")
        try:
            with PIL_RENDER_SEMAPHORE:
                return _generate_standard_cover_impl(
                    raw_img_path_or_url=raw_img_path_or_url,
                    output_path=output_path,
                    badge_text=badge_text,
                    shop_name=shop_name,
                    return_image=False,
                    hd_scale=hd_scale,
                    prefetched_raw=prefetched_raw,
                )
        finally:
            if prefetched_raw is not None:
                try:
                    prefetched_raw.close()
                except Exception:
                    pass
    return _generate_standard_cover_impl(
        raw_img_path_or_url=raw_img_path_or_url,
        output_path=output_path,
        badge_text=badge_text,
        shop_name=shop_name,
        return_image=True,
        hd_scale=hd_scale,
    )


_STATIC_FRAME_CACHE = {}
_STATIC_FRAME_LOCK = threading.Lock()
STANDARD_FRAME_LAYOUT_VER = "std_v4_center"


def _compute_standard_frame_placement(raw_img, canvas_size: int, hd_scale: int, is_bigpower: bool):
    """Computes (new_w, new_h, px, py) for placing raw_img inside the Standard Shop Frame.
    Keeps every product DEAD-CENTER horizontally (equal left/right margins) and optically centered
    vertically, while expanding as LARGE as possible right up to the template text with ZERO overlap:
      - Outer red/navy border (22*HD_S -> clean inner margin 46*HD_S so handle/base never kiss the border)
      - Top-right shop logo (MEGATOOL / BIGPOWER TOOLS)
      - Bottom-right 'ของแท้ 100%' (x >= 782*HD_S, y >= 986*HD_S)
      - Bottom-right slanted ribbon 'มีสต็อกพร้อมส่งทันที' (x >= 626*HD_S, y >= 1072*HD_S)
    """
    HD_S = 1 if hd_scale == 1 else 2
    w, h = raw_img.size
    if w <= 0 or h <= 0:
        return canvas_size, canvas_size, 0, 0

    pad = 46 * HD_S               # 92px on 2400px (44px border + 48px clean white breathing room!)
    inner_x0 = pad
    inner_x1 = canvas_size - pad
    inner_y0 = pad
    inner_y1 = 1090 * HD_S        # Keep bottom nicely above bottom border / ribbon level (never slammed to edge)

    # Exact pixel-measured forbidden zones from 2400x2400 frame PNGs (+ crisp 8-14px gap)
    logo_x0 = (470 if is_bigpower else 658) * HD_S
    logo_y1 = 142 * HD_S          # MEGATOOL ends at 138*HD_S (276px) -> 8px crisp gap!

    badge_x0 = 782 * HD_S         # 'ของแท้ 100%' starts at 789*HD_S (1578px) -> 14px gap!
    badge_y0 = 986 * HD_S         # 'ของแท้ 100%' top line at 992.5*HD_S (1985px) -> 13px gap!

    ribbon_x0 = 626 * HD_S        # Slanted ribbon starts at 634*HD_S (1268px) -> 16px gap!
    ribbon_y0 = 1072 * HD_S       # Slanted ribbon top at 1080*HD_S (2160px) -> 16px gap!

    bb = nonwhite_bbox(raw_img, threshold=242)
    if not bb:
        scale = min((inner_x1 - inner_x0) / w, (badge_y0 - logo_y1) / h)
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        px = (canvas_size - nw) // 2
        py = int(round((logo_y1 + badge_y0 - nh) / 2.0))
        return nw, nh, px, py

    bx0, by0, bx1, by1 = bb
    bw = max(1, bx1 - bx0)
    bh = max(1, by1 - by0)

    # Extract compact row-span silhouette from downsampled non-white mask (<= 160px, <0.5ms!)
    crop_tmp = raw_img.crop(bb)
    crop_g = crop_tmp.convert('L')
    crop_tmp.close()
    sample_dim = 160
    sw = max(1, min(bw, sample_dim))
    sh = max(1, min(bh, sample_dim))
    if (sw, sh) != crop_g.size:
        crop_small = crop_g.resize((sw, sh), Image.Resampling.BILINEAR)
        crop_g.close()
        crop_g = crop_small
    px_bytes = crop_g.tobytes()
    crop_g.close()
    row_spans = []
    for r in range(sh):
        row_off = r * sw
        x_min = -1
        x_max = -1
        for c in range(sw):
            if px_bytes[row_off + c] < 242:
                if x_min == -1:
                    x_min = c
                x_max = c
        if x_min != -1:
            row_spans.append((
                (r + 0.5) / sh,
                x_min / sw,
                (x_max + 1.0) / sw,
            ))

    if not row_spans:
        row_spans = [(0.0, 0.0, 1.0), (1.0, 0.0, 1.0)]

    def _fits_at(scale: float, ox: float, oy: float) -> bool:
        sbw = bw * scale
        sbh = bh * scale
        if ox < inner_x0 or (ox + sbw) > inner_x1:
            return False
        if oy < inner_y0 or (oy + sbh) > inner_y1:
            return False
        # Exact 3-zone silhouette collision check against logo, 'ของแท้ 100%', and slanted ribbon
        for yf, xf0, xf1 in row_spans:
            cy = oy + yf * sbh
            cx1 = ox + xf1 * sbw
            if cy < logo_y1 and cx1 > logo_x0:
                return False
            if cy > badge_y0 and cx1 > badge_x0:
                return False
            if cy > ribbon_y0 and cx1 > ribbon_x0:
                return False
        return True

    def _find_best_origin(scale: float):
        sbw = bw * scale
        sbh = bh * scale
        if sbw > (inner_x1 - inner_x0) + 0.5 or sbh > (inner_y1 - inner_y0) + 0.5:
            return None

        # STRICT HORIZONTAL DEAD-CENTER (equal left & right margins — NEVER pushed off-center to the left!)
        center_ox = (canvas_size - sbw) / 2.0
        # Optical vertical center sits right between top logo and bottom 'ของแท้ 100%'
        ideal_oy = max(inner_y0, min(inner_y1 - sbh, (logo_y1 + badge_y0 - sbh) / 2.0))

        if _fits_at(scale, center_ox, ideal_oy):
            return (center_ox, ideal_oy)

        # Allow ONLY subtle vertical adjustments (±65*HD_S max) so the product always looks centered vertically too!
        max_v_drift = 65 * HD_S
        y_candidates = [
            ideal_oy,
            badge_y0 - sbh,
            logo_y1,
            (inner_y0 + badge_y0 - sbh) / 2.0,
        ]
        for dy_step in (-15, 15, -30, 30, -45, 45, -60, 60):
            y_candidates.append(ideal_oy + dy_step * HD_S)

        best = None
        best_cost = float('inf')
        for cy in y_candidates:
            cy_c = max(inner_y0, min(inner_y1 - sbh, cy))
            if abs(cy_c - ideal_oy) > max_v_drift:
                continue
            if _fits_at(scale, center_ox, cy_c):
                cost = abs(cy_c - ideal_oy)
                if cost < best_cost:
                    best_cost = cost
                    best = (center_ox, cy_c)
        return best

    # Guaranteed collision-free centered baseline scale (fits strictly between logo_y1 and badge_y0)
    s_safe = min((inner_x1 - inner_x0) / bw, (badge_y0 - logo_y1) / bh)
    # Upper bound scale: expand centered product silhouette right up to the frame & text edges!
    s_max_box = min((inner_x1 - inner_x0) / bw, (inner_y1 - inner_y0) / bh)
    max_upscale = 6.0 if max(bw, bh) >= 150 else 3.0
    s_hi = min(s_max_box, max_upscale * HD_S)
    s_lo = min(s_safe, s_hi)

    best_scale = s_lo
    best_origin = _find_best_origin(s_lo)
    if best_origin is None:
        best_scale = s_safe
        best_origin = (
            (canvas_size - bw * best_scale) / 2.0,
            max(logo_y1, (logo_y1 + badge_y0 - bh * best_scale) / 2.0),
        )
    elif s_hi > s_lo * 1.005:
        hi_origin = _find_best_origin(s_hi)
        if hi_origin is not None:
            best_scale = s_hi
            best_origin = hi_origin
        else:
            lo, hi = s_lo, s_hi
            for _ in range(10):
                mid = (lo + hi) * 0.5
                orig = _find_best_origin(mid)
                if orig is not None:
                    best_scale = mid
                    best_origin = orig
                    lo = mid
                else:
                    hi = mid

    new_w = max(1, int(round(w * best_scale)))
    new_h = max(1, int(round(h * best_scale)))
    eff_k = new_w / float(w)
    px = int(round(best_origin[0] - bx0 * eff_k))
    py = int(round(best_origin[1] - by0 * eff_k))
    return new_w, new_h, px, py


def _get_cached_static_frame(is_bigpower: bool, target_size: int = 2400):
    """Loads the pre-rendered RGBA shop frame PNG (capped to 1 cached entry on Render 512MB RAM)."""
    fname = "bigpower_standard_frame.png" if is_bigpower else "megatool_standard_frame.png"
    target_sz = int(target_size)
    cache_key = (fname, target_sz)
    on_render = bool(os.environ.get("RENDER"))
    with _STATIC_FRAME_LOCK:
        if cache_key in _STATIC_FRAME_CACHE:
            return _STATIC_FRAME_CACHE[cache_key]
        if on_render:
            # Keep at most 1 active frame in RAM (~23MB max instead of 58MB across 2 shops x 2 sizes)
            _STATIC_FRAME_CACHE.clear()
        base_key = (fname, 2400)
        base_rgba = _STATIC_FRAME_CACHE.get(base_key)
        loaded_fresh_base = False
        if base_rgba is None and base_key not in _STATIC_FRAME_CACHE:
            fpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "frames", fname)
            if not os.path.exists(fpath):
                fpath = os.path.join("app", "static", "frames", fname)
            if os.path.exists(fpath):
                try:
                    with Image.open(fpath) as im_f:
                        rgba = im_f.convert("RGBA")
                        if rgba.size == (2400, 2400):
                            base_rgba = rgba
                            loaded_fresh_base = True
                            if not on_render or target_sz == 2400:
                                _STATIC_FRAME_CACHE[base_key] = base_rgba
                        else:
                            rgba.close()
                except Exception as e:
                    print(f"[image_service] static frame load warning ({fname}): {e}")
            if not on_render and base_key not in _STATIC_FRAME_CACHE:
                _STATIC_FRAME_CACHE[base_key] = None
        if base_rgba is None:
            _STATIC_FRAME_CACHE[cache_key] = None
            return None
        if target_sz == 2400:
            return base_rgba
        resized_frame = base_rgba.resize((target_sz, target_sz), Image.Resampling.LANCZOS)
        if on_render and loaded_fresh_base:
            try:
                base_rgba.close()
            except Exception:
                pass
        _STATIC_FRAME_CACHE[cache_key] = resized_frame
        return resized_frame


def _generate_standard_cover_impl(
    raw_img_path_or_url,
    output_path,
    badge_text=None,
    shop_name="MEGATOOL",
    return_image=False,
    hd_scale=2,
    prefetched_raw=None,
):
    HD_S = 1 if hd_scale == 1 else 2
    RED = (239, 28, 37, 255) # #EF1C25 (MEGATOOL Red)
    TOOL_NAVY = (15, 62, 104, 255) # #0F3E68 (BigPower Tools Navy)
    POWER_ORANGE = (245, 130, 32, 255) # #F58220 (Tool City Orange)
    WHITE = (255, 255, 255, 255)
    canvas_size = 1200 * HD_S

    is_bigpower = bool(shop_name and ('bigpower' in shop_name.lower() or 'big power' in shop_name.lower() or 'shop2' in shop_name.lower() or 'shop_2' in shop_name.lower()))
    is_mega = not is_bigpower and (not shop_name or 'mega' in shop_name.lower() or 'zonix' in shop_name.lower() or 'shop1' in shop_name.lower() or 'shop_1' in shop_name.lower())

    theme_color = TOOL_NAVY if is_bigpower else RED

    # 1. Canvas
    canvas = Image.new('RGBA', (canvas_size, canvas_size), WHITE)

    # 2. Load Product Image (use prefetched image if already downloaded outside semaphore!)
    raw_img = prefetched_raw
    if raw_img is None and raw_img_path_or_url:
        raw_img = fetch_image_safe(raw_img_path_or_url)
        if raw_img is None:
            raise RuntimeError(f"Failed to load product image: {raw_img_path_or_url}")

    if raw_img is not None:
        w, h = raw_img.size
        new_w, new_h, px, py = _compute_standard_frame_placement(
            raw_img=raw_img,
            canvas_size=canvas_size,
            hd_scale=HD_S,
            is_bigpower=is_bigpower,
        )
        # Crop ONLY the visible source region before resizing so RAM stays bounded (<= 2400x2400)
        sx0 = max(0, int(math.floor(-px * w / float(max(1, new_w)))))
        sy0 = max(0, int(math.floor(-py * h / float(max(1, new_h)))))
        sx1 = min(w, int(math.ceil((canvas_size - px) * w / float(max(1, new_w)))))
        sy1 = min(h, int(math.ceil((canvas_size - py) * h / float(max(1, new_h)))))
        if sx1 > sx0 and sy1 > sy0 and (sx0 > 0 or sy0 > 0 or sx1 < w or sy1 < h):
            vis_src = raw_img.crop((sx0, sy0, sx1, sy1))
            dest_px = int(round(px + sx0 * (new_w / float(w))))
            dest_py = int(round(py + sy0 * (new_h / float(h))))
            dest_w = max(1, int(round((sx1 - sx0) * (new_w / float(w)))))
            dest_h = max(1, int(round((sy1 - sy0) * (new_h / float(h)))))
        else:
            vis_src = raw_img
            dest_px, dest_py, dest_w, dest_h = px, py, new_w, new_h
        resized_raw = resize_hq(vis_src, (dest_w, dest_h))
        if vis_src is not raw_img:
            vis_src.close()
        raw_img.close()
        # Use lightweight RGB enhancement when photo is opaque (saves ~60% RAM & skips useless alpha blur on KTW JPEGs)
        has_transparency = False
        if resized_raw.mode == 'RGBA':
            try:
                has_transparency = resized_raw.getextrema()[3][0] < 255
            except Exception:
                has_transparency = True
        if not has_transparency and resized_raw.mode != 'RGB':
            rgb_src = resized_raw.convert('RGB')
            resized_raw.close()
            resized_raw = rgb_src
        enhanced_raw = enhance_product(resized_raw, sharp=0.8, contrast=1.05, color=1.05)
        resized_raw.close()
        canvas.paste(enhanced_raw, (dest_px, dest_py), enhanced_raw if enhanced_raw.mode == 'RGBA' else None)
        try:
            enhanced_raw.close()
        except Exception:
            pass

    # 4. Fast Path: Composite cached RGBA shop frame overlay (both 2400px export & 1200px preview!)
    display_banner_text = badge_text if (badge_text and badge_text != 'ของแท้ 100%') else "มีสต็อกพร้อมส่งทันที"
    used_static_frame = False
    if (is_bigpower or is_mega) and display_banner_text == "มีสต็อกพร้อมส่งทันที":
        static_frame = _get_cached_static_frame(is_bigpower=is_bigpower, target_size=canvas_size)
        if static_frame is not None:
            canvas.alpha_composite(static_frame)
            used_static_frame = True

    if not used_static_frame:
        draw = ImageDraw.Draw(canvas)
        # 4. Outer Red Frame (on top of image)
        border_w = 22 * HD_S
        draw.rectangle([(0, 0), (canvas_size - 1, canvas_size - 1)], outline=theme_color, width=border_w)

        # 4. Top-Right: Shop Logo (MEGATOOL Red vs BigPower Tools Navy)
        if is_bigpower:
            f_prefix = load_font('arialbd.ttf', 72 * HD_S)
            f_tool = load_font('ariblk.ttf', 72 * HD_S)

            part_prefix = "BIGPOWER "
            char_t, char_o1, char_o2, char_l, char_s = 'T', 'O', 'O', 'L', 'S'

            w_prefix = draw.textbbox((0, 0), part_prefix, font=f_prefix)[2]
            w_t = draw.textbbox((0, 0), char_t, font=f_tool)[2]
            w_o1 = draw.textbbox((0, 0), char_o1, font=f_tool)[2]
            w_o2 = draw.textbbox((0, 0), char_o2, font=f_tool)[2]
            w_l = draw.textbbox((0, 0), char_l, font=f_tool)[2]
            w_s = draw.textbbox((0, 0), char_s, font=f_tool)[2]

            total_w = w_prefix + w_t + w_o1 + w_o2 + w_l + w_s
            margin_right = 36 * HD_S
            margin_top = 30 * HD_S

            x_start = canvas_size - margin_right - total_w
            y_text = margin_top

            draw.text((x_start, y_text), part_prefix, fill=theme_color, font=f_prefix)
            xt = x_start + w_prefix
            draw.text((xt, y_text), char_t, fill=theme_color, font=f_tool)
            xo1 = xt + w_t
            draw.text((xo1, y_text), char_o1, fill=theme_color, font=f_tool)
            xo2 = xo1 + w_o1
            draw.text((xo2, y_text), char_o2, fill=theme_color, font=f_tool)
            xl = xo2 + w_o2
            draw.text((xl, y_text), char_l, fill=theme_color, font=f_tool)
            xs = xl + w_l
            draw.text((xs, y_text), char_s, fill=theme_color, font=f_tool)

            o1_box = draw.textbbox((xo1, y_text), char_o1, font=f_tool)
            o2_box = draw.textbbox((xo2, y_text), char_o2, font=f_tool)
            arc_left = o1_box[0] + 2 * HD_S
            arc_right = o2_box[2] - 2 * HD_S
            arc_top = o1_box[3] - 8 * HD_S
            arc_bot = o1_box[3] + 22 * HD_S
            draw.arc([arc_left, arc_top, arc_right, arc_bot], start=12, end=168, fill=POWER_ORANGE, width=6 * HD_S)
        elif is_mega:
            f_prefix = load_font('arialbd.ttf', 84 * HD_S)
            f_tool = load_font('ariblk.ttf', 84 * HD_S)

            is_all_caps = not shop_name or shop_name.isupper() or 'MEGATOOL' in (shop_name or '')
            if is_all_caps:
                part_prefix = 'MEGA'
                char_t, char_o1, char_o2, char_l = 'T', 'O', 'O', 'L'
            else:
                part_prefix = 'Mega'
                char_t, char_o1, char_o2, char_l = 't', 'o', 'o', 'l'

            w_prefix = draw.textbbox((0, 0), part_prefix, font=f_prefix)[2]
            w_t = draw.textbbox((0, 0), char_t, font=f_tool)[2]
            w_o1 = draw.textbbox((0, 0), char_o1, font=f_tool)[2]
            w_o2 = draw.textbbox((0, 0), char_o2, font=f_tool)[2]
            w_l = draw.textbbox((0, 0), char_l, font=f_tool)[2]

            total_w = w_prefix + w_t + w_o1 + w_o2 + w_l
            margin_right = 32 * HD_S
            margin_top = 28 * HD_S

            x_start = canvas_size - margin_right - total_w
            y_text = margin_top

            draw.text((x_start, y_text), part_prefix, fill=RED, font=f_prefix)
            xt = x_start + w_prefix
            draw.text((xt, y_text), char_t, fill=RED, font=f_tool)
            xo1 = xt + w_t
            draw.text((xo1, y_text), char_o1, fill=RED, font=f_tool)
            xo2 = xo1 + w_o1
            draw.text((xo2, y_text), char_o2, fill=RED, font=f_tool)
            xl = xo2 + w_o2
            draw.text((xl, y_text), char_l, fill=RED, font=f_tool)

            o1_box = draw.textbbox((xo1, y_text), char_o1, font=f_tool)
            o2_box = draw.textbbox((xo2, y_text), char_o2, font=f_tool)
            arc_left = o1_box[0] + 6 * HD_S
            arc_right = o2_box[2] - 6 * HD_S
            arc_top = o1_box[3] - 16 * HD_S
            arc_bot = o1_box[3] + 16 * HD_S
            draw.arc([arc_left, arc_top, arc_right, arc_bot], start=10, end=170, fill=RED, width=7 * HD_S)
        else:
            f_shop_main = load_font('arialbd.ttf', 76 * HD_S)
            margin_right = 32 * HD_S
            margin_top = 28 * HD_S
            title_text = shop_name.strip().rstrip('.')
            main_bbox = draw.textbbox((0, 0), title_text, font=f_shop_main)
            main_w = main_bbox[2] - main_bbox[0]
            x_main = canvas_size - margin_right - main_w
            draw.text((x_main, margin_top), title_text, fill=RED, font=f_shop_main)

        # 5. Bottom-Right: Slanted Red Ribbon Banner
        banner_h = 120 * HD_S
        y_top = canvas_size - banner_h
        y_bot = canvas_size

        x_slant_bot = 620 * HD_S
        x_slant_top = 685 * HD_S

        draw.polygon([
            (x_slant_bot, y_bot),
            (canvas_size, y_bot),
            (canvas_size, y_top),
            (x_slant_top, y_top)
        ], fill=theme_color)

        f_banner = load_font('tahomabd.ttf', 46 * HD_S)
        text_center_x = (x_slant_top + canvas_size - border_w) // 2
        text_center_y = y_top + (banner_h // 2) - 4 * HD_S
        draw.text((text_center_x, text_center_y), display_banner_text, fill=WHITE, font=f_banner, anchor='mm')

        # 6. Above Banner: 'ของแท้  100%'
        f_badge_thai = load_font('tahomabd.ttf', 54 * HD_S)
        f_badge_num = load_font('arialbd.ttf', 62 * HD_S)

        badge_y = y_top - 22 * HD_S

        num_str = "100%"
        thai_str = "ของแท้"

        num_box = draw.textbbox((0, 0), num_str, font=f_badge_num)
        num_w = num_box[2] - num_box[0]

        thai_box = draw.textbbox((0, 0), thai_str, font=f_badge_thai)
        thai_w = thai_box[2] - thai_box[0]

        num_x = canvas_size - 45 * HD_S - num_w
        thai_x = num_x - 30 * HD_S - thai_w

        draw.text((thai_x, badge_y), thai_str, fill=theme_color, font=f_badge_thai, anchor='ls')
        draw.text((num_x, badge_y), num_str, fill=theme_color, font=f_badge_num, anchor='ls')

        line_w = 4 * HD_S
        draw.line([(num_x - 4 * HD_S, badge_y - 64 * HD_S), (num_x + num_w + 4 * HD_S, badge_y - 64 * HD_S)], fill=theme_color, width=line_w)
        draw.line([(num_x - 4 * HD_S, badge_y + 8 * HD_S), (num_x + num_w + 4 * HD_S, badge_y + 8 * HD_S)], fill=theme_color, width=line_w)

    if return_image:
        return canvas

    # 7. Save atomically (fast lightweight q=84 for 1200px preview, Ultra-HD q=95 for 2400px export)
    final_img = canvas.convert('RGB')
    try:
        canvas.close()
    except Exception:
        pass
    try:
        _save_jpeg_atomic(final_img, output_path, quality=84 if HD_S == 1 else 95)
    finally:
        try:
            final_img.close()
        except Exception:
            pass
    gc.collect()
    _trim_linux_heap()
    return output_path


CDN_CACHE_PATH = "app/static/covers/cdn_cache.json"
CDN_CACHE_DB_PATH = "app/data/cdn_cache.json"
_CACHE_LOCK = threading.Lock()
_MEM_CACHE = {}
_CDN_DB_HYDRATED = False
_CDN_FAIL_STREAK = 0
_CDN_COOLDOWN_UNTIL = 0.0
_FREEIMAGE_PACING_LOCK = threading.Lock()
_LAST_FREEIMAGE_UPLOAD_TS = 0.0
_POMF2_COOLDOWN_UNTIL = 0.0
_POMF2_PACING_LOCK = threading.Lock()
_LAST_POMF2_UPLOAD_TS = 0.0
_FALLBACK_RR_COUNTER = 0


def _init_cdn_cache():
    global _MEM_CACHE
    merged = {}
    for p in (CDN_CACHE_PATH, CDN_CACHE_DB_PATH):
        if os.path.exists(p):
            try:
                with open(p, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                    if isinstance(d, dict):
                        merged.update(d)
            except Exception as e:
                print(f"[image_service] Warning reading CDN cache {p}: {e}")
    with _CACHE_LOCK:
        _MEM_CACHE = merged


_init_cdn_cache()


def reload_cdn_cache_from_db():
    """Authoritatively reloads _MEM_CACHE from Neon-hydrated app/data/cdn_cache.json after startup hydration."""
    global _CDN_DB_HYDRATED
    with _CACHE_LOCK:
        if os.path.exists(CDN_CACHE_DB_PATH):
            try:
                with open(CDN_CACHE_DB_PATH, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    # Neon DB entries take precedence over stale local container entries
                    _MEM_CACHE.update({k: v for k, v in d.items() if v})
                _CDN_DB_HYDRATED = True
            except Exception as e:
                print(f"[image_service] Error reloading hydrated CDN cache: {e}")
        else:
            _CDN_DB_HYDRATED = True


def _ensure_cdn_db_hydrated():
    global _CDN_DB_HYDRATED
    with _CACHE_LOCK:
        if _CDN_DB_HYDRATED:
            return
        if os.path.exists(CDN_CACHE_DB_PATH):
            try:
                with open(CDN_CACHE_DB_PATH, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    for k, v in d.items():
                        if v:
                            _MEM_CACHE.setdefault(k, v)
                _CDN_DB_HYDRATED = True
            except Exception as e:
                print(f"[image_service] Error hydrating CDN cache: {e}")


def flush_cdn_cache_to_db():
    """Persists the CDN URL cache to Neon PostgreSQL (via storage_service) so re-exports stay instant across restarts."""
    try:
        from app.storage_service import save_json_store
        _ensure_cdn_db_hydrated()
        with _CACHE_LOCK:
            snapshot = dict(_MEM_CACHE)
        save_json_store("cdn_cache.json", snapshot)
    except Exception as e:
        print("Error flushing cdn_cache to DB:", e)


def invalidate_cdn_cache(filenames=None, url_matches=None, flush_db: bool = True) -> int:
    """Removes invalidated cover filenames/URLs from _MEM_CACHE, local cdn_cache.json, AND Neon DB."""
    _ensure_cdn_db_hydrated()
    fname_set = {os.path.basename(str(fn).split("?")[0]) for fn in (filenames or []) if fn and os.path.basename(str(fn).split("?")[0])}
    url_set = {str(u).split("?")[0].strip() for u in (url_matches or []) if u and str(u).split("?")[0].strip()}
    if not fname_set and not url_set:
        return 0

    removed = 0
    with _CACHE_LOCK:
        for k in list(_MEM_CACHE.keys()):
            v_clean = str(_MEM_CACHE.get(k) or "").split("?")[0].strip()
            if k in fname_set or (v_clean and v_clean in url_set):
                del _MEM_CACHE[k]
                removed += 1
        if removed > 0:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(CDN_CACHE_PATH)), exist_ok=True)
                tmp_p = f"{CDN_CACHE_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp_p, 'w', encoding='utf-8') as f:
                    json.dump(_MEM_CACHE, f, ensure_ascii=False, indent=2)
                os.replace(tmp_p, CDN_CACHE_PATH)
            except Exception as e:
                print("Error writing invalidated cdn_cache.json:", e)

    if removed > 0 and flush_db:
        flush_cdn_cache_to_db()
    return removed


def _save_cdn_cache_threadsafe(key, url):
    global _MEM_CACHE
    with _CACHE_LOCK:
        _MEM_CACHE[key] = url
        try:
            os.makedirs(os.path.dirname(os.path.abspath(CDN_CACHE_PATH)), exist_ok=True)
            tmp_p = f"{CDN_CACHE_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp_p, 'w', encoding='utf-8') as f:
                json.dump(_MEM_CACHE, f, ensure_ascii=False, indent=2)
            os.replace(tmp_p, CDN_CACHE_PATH)
        except Exception as e:
            print("Error saving cdn cache:", e)


def _is_trusted_permanent_cdn_url(url: str) -> bool:
    """Returns True for verified permanent direct-JPEG external CDN hosts reachable by Shopee Thailand."""
    if not url or not isinstance(url, str):
        return False
    u = url.strip()
    if not u.startswith(("https://", "http://")):
        return False
    if u.startswith("https://iili.io/njU"):
        return False
    ul = u.lower()
    if "uguu.se" in ul or "onrender.com" in ul:
        return False
    return (
        ("res.cloudinary.com/" in ul)
        or ("iili.io/" in ul)
        or ("i.ibb.co/" in ul)
        or ("pomf2.lain.la/f/" in ul)
        or ("pixhost.to/images/" in ul)
    )


def _is_reusable_cached_cdn_url(url: str) -> bool:
    """When Cloudinary Tier-0 is configured, auto-upgrade legacy slow fallback URLs
    (pixhost.to / pomf2.lain.la) to fast <=580KB Cloudinary URLs on next export,
    while preserving instant 0s cache hits for res.cloudinary.com / iili.io / i.ibb.co."""
    if not _is_trusted_permanent_cdn_url(url):
        return False
    if _get_cloudinary_credentials()[0]:
        ul = str(url).strip().lower()
        if ("pixhost.to/" in ul) or ("pomf2.lain.la/" in ul):
            return False
    return True


def get_cached_cdn_url(filename: str):
    """Returns cached permanent CDN URL without touching disk or Pillow."""
    if not filename:
        return None
    _ensure_cdn_db_hydrated()
    cache_key = os.path.basename(str(filename).split("?")[0])
    with _CACHE_LOCK:
        cached_url = _MEM_CACHE.get(cache_key)
        if _is_reusable_cached_cdn_url(cached_url):
            return cached_url
    return None


def _get_cloudinary_credentials():
    """Reads Cloudinary credentials from CLOUDINARY_CLOUD_NAME/API_KEY/API_SECRET or CLOUDINARY_URL."""
    cname = (os.environ.get("CLOUDINARY_CLOUD_NAME") or "").strip()
    akey = (os.environ.get("CLOUDINARY_API_KEY") or "").strip()
    asec = (os.environ.get("CLOUDINARY_API_SECRET") or "").strip()
    if cname and akey and asec:
        return cname, akey, asec
    curl = (os.environ.get("CLOUDINARY_URL") or "").strip()
    if curl.startswith("cloudinary://"):
        try:
            parsed = urllib.parse.urlparse(curl)
            if parsed.username and parsed.password and parsed.hostname:
                return parsed.hostname.strip(), urllib.parse.unquote(parsed.username), urllib.parse.unquote(parsed.password)
        except Exception:
            pass
    return None, None, None


def _upload_to_cloudinary(filename: str, img_bytes: bytes, timeout: int = 18):
    """
    Tier-0 Enterprise Global CDN (res.cloudinary.com — Fastly/Cloudflare CDN, ~150ms, ZERO 429 rate limits).
    Uses pure stdlib SHA-1 signing + existing requests session (0 MB extra SDK RAM!).
    """
    cname, akey, asec = _get_cloudinary_credentials()
    if not (cname and akey and asec):
        return None
    try:
        import hashlib
        folder = "megatool_shopee"
        stem = os.path.splitext(os.path.basename(filename or "img"))[0]
        public_id = re.sub(r'[^a-zA-Z0-9_-]', '_', stem).strip('_')[:120] or f"img_{int(time.time())}"
        ts = str(int(time.time()))
        # Cloudinary signed params MUST be sorted alphabetically by key before appending api_secret
        sign_str = f"folder={folder}&overwrite=true&public_id={public_id}&timestamp={ts}{asec}"
        sig = hashlib.sha1(sign_str.encode("utf-8")).hexdigest()
        r = _IMG_HTTP_SESSION.post(
            f"https://api.cloudinary.com/v1_1/{cname}/image/upload",
            data={
                "api_key": akey,
                "folder": folder,
                "overwrite": "true",
                "public_id": public_id,
                "timestamp": ts,
                "signature": sig,
            },
            files={"file": (filename, io.BytesIO(img_bytes), "image/jpeg")},
            headers={"Accept": "application/json"},
            timeout=(6, timeout),
        )
        if r.status_code == 200:
            data = r.json()
            sec_url = str(data.get("secure_url") or "").strip()
            if sec_url.startswith("https://res.cloudinary.com/"):
                return sec_url
        else:
            print(f"Cloudinary upload HTTP {r.status_code}: {r.text[:160]}")
    except Exception as e:
        print(f"Cloudinary upload failed: {e}")
    return None


def _upload_to_imgbb(filename: str, img_bytes: bytes, timeout: int = 18):
    """Optional Tier-1B Cloudflare CDN (i.ibb.co) when IMGBB_API_KEY env var is configured."""
    api_key = (os.environ.get("IMGBB_API_KEY") or "").strip()
    if not api_key:
        return None
    try:
        r = _IMG_HTTP_SESSION.post(
            "https://api.imgbb.com/1/upload",
            data={"key": api_key, "name": os.path.splitext(filename)[0]},
            files={"image": (filename, io.BytesIO(img_bytes), "image/jpeg")},
            headers={
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            },
            timeout=(6, timeout),
        )
        if r.status_code == 200:
            data = r.json()
            direct_url = str((data.get("data") or {}).get("url") or "").strip()
            if direct_url and "i.ibb.co/" in direct_url.lower():
                return direct_url
        else:
            print(f"imgbb upload HTTP {r.status_code}: {r.text[:140]}")
    except Exception as e:
        print(f"imgbb upload failed: {e}")
    return None


def _upload_to_pomf2(filename: str, img_bytes: bytes, timeout: int = 18):
    """Tier-2 permanent global direct-JPEG CDN (pomf2.lain.la — verified 200 image/jpeg 2400x2400 in Thailand & globally)."""
    global _POMF2_COOLDOWN_UNTIL, _LAST_POMF2_UPLOAD_TS
    with _CACHE_LOCK:
        if time.time() < _POMF2_COOLDOWN_UNTIL:
            return None
    try:
        # Gentle 0.40s spacing so concurrent export workers do not trip pomf2's burst rate limiter
        with _POMF2_PACING_LOCK:
            now_ts = time.time()
            gap = 0.40 - (now_ts - _LAST_POMF2_UPLOAD_TS)
            if gap > 0:
                time.sleep(gap)
            _LAST_POMF2_UPLOAD_TS = time.time()

        r = _IMG_HTTP_SESSION.post(
            "https://pomf2.lain.la/upload.php",
            files={"files[]": (filename, io.BytesIO(img_bytes), "image/jpeg")},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"},
            timeout=(6, timeout),
        )
        if r.status_code == 200:
            data = r.json()
            files_list = data.get("files") or []
            if files_list and isinstance(files_list[0], dict):
                u = str(files_list[0].get("url") or "").strip()
                if u.startswith("https://pomf2.lain.la/f/"):
                    return u
        elif r.status_code in (429, 502, 503, 504):
            with _CACHE_LOCK:
                _POMF2_COOLDOWN_UNTIL = time.time() + 35.0
            print(f"pomf2.lain.la HTTP {r.status_code} -> cooling down 35s (using pixhost)")
        else:
            print(f"pomf2.lain.la upload HTTP {r.status_code}: {r.text[:140]}")
    except Exception as e:
        print(f"pomf2.lain.la upload failed: {e}")
    return None


def _upload_to_pixhost(filename: str, img_bytes: bytes, timeout: int = 18):
    """Tier-3 permanent global direct-JPEG CDN (api.pixhost.to — verified 200 image/jpeg 2400x2400 in Thailand & globally)."""
    try:
        r = _IMG_HTTP_SESSION.post(
            "https://api.pixhost.to/images",
            data={"content_type": "0", "max_th_size": "420"},
            files={"img": (filename, io.BytesIO(img_bytes), "image/jpeg")},
            headers={
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            },
            timeout=(6, timeout),
        )
        if r.status_code == 200:
            data = r.json()
            th_url = str(data.get("th_url") or "").strip()
            if th_url.startswith("https://t") and "/thumbs/" in th_url:
                direct_url = th_url.replace("://t", "://img", 1).replace("/thumbs/", "/images/", 1)
                if "pixhost.to/images/" in direct_url:
                    return direct_url
        else:
            print(f"pixhost.to upload HTTP {r.status_code}: {r.text[:140]}")
    except Exception as e:
        print(f"pixhost.to upload failed: {e}")
    return None


def _prepare_shopee_jpeg_bytes(image_path: str, max_bytes: int = 580_000, hard_max_bytes: int = 1_850_000) -> bytes:
    """
    Prepares crisp baseline JPEG bytes targeting <= max_bytes (~580KB, ~2x faster for Shopee's
    mass-upload fetcher to download) while ALWAYS preserving exact pixel dimensions (full 2400x2400
    Ultra-HD — NEVER downscales!) and strictly guarding RAM under PIL_RENDER_SEMAPHORE +
    _trim_linux_heap() so Render 512MB RAM NEVER OOMs during concurrent batch exports.
    """
    file_size = os.path.getsize(image_path)
    if file_size <= max_bytes:
        with open(image_path, 'rb') as f:
            return f.read()

    # Serialize 2400x2400 Pillow decode/encode under PIL_RENDER_SEMAPHORE (never overlap generate_cover on 512MB RAM!)
    # Use baseline JPEG (NO progressive=True!) to avoid libjpeg's ~60MB multi-scan DCT C heap buffer!
    with PIL_RENDER_SEMAPHORE:
        rgb_im = None
        need_close_rgb = False
        try:
            with Image.open(image_path) as im_opt:
                if im_opt.mode == 'RGB':
                    rgb_im = im_opt
                else:
                    rgb_im = im_opt.convert('RGB')
                    need_close_rgb = True
                best_bytes = None
                # Pass 1: Crisp visual quality range (q=86..74) targeting fast <=580KB Shopee downloads
                for q in (86, 82, 78, 74):
                    buf = io.BytesIO()
                    rgb_im.save(buf, format="JPEG", quality=q, optimize=True, subsampling=2)
                    candidate = buf.getvalue()
                    best_bytes = candidate
                    if len(candidate) <= max_bytes:
                        return candidate
                # Never degrade below q=74 if already safely under Shopee's 2MB hard limit!
                if best_bytes is not None and len(best_bytes) <= hard_max_bytes:
                    return best_bytes
                # Pass 2: Emergency squeeze only if >1.85MB (Shopee's 2MB hard limit)
                for q in (68, 60, 50, 40, 30, 22):
                    buf = io.BytesIO()
                    rgb_im.save(buf, format="JPEG", quality=q, optimize=True, subsampling=2)
                    candidate = buf.getvalue()
                    best_bytes = candidate
                    if len(candidate) <= hard_max_bytes:
                        return candidate
                return best_bytes
        finally:
            if need_close_rgb and rgb_im is not None:
                try:
                    rgb_im.close()
                except Exception:
                    pass
            gc.collect()
            _trim_linux_heap()


def upload_to_cdn(image_path, max_retries=2, force=False, fast_fail=False, timeout_override=None):
    """
    Multi-Tier Permanent Global CDN Waterfall for Shopee 2400x2400 Ultra-HD images:
      Tier 1A: Freeimage.host (iili.io — Cloudflare CDN, ~200ms, auto-recovers after 45s cooldown)
      Tier 1B: ImgBB (i.ibb.co — Cloudflare CDN, auto-enabled when IMGBB_API_KEY env is set)
      Tier 2/3: Load-balanced round-robin between pomf2.lain.la & api.pixhost.to (both verified
                permanent direct image/jpeg on Shopee) so no single origin gets overloaded!
    All images are optimized to <=580KB progressive JPEG while keeping full 2400x2400 resolution,
    cutting Shopee mass-upload download time in half and preventing per-row download timeouts.
    """
    global _CDN_FAIL_STREAK, _CDN_COOLDOWN_UNTIL, _LAST_FREEIMAGE_UPLOAD_TS, _FALLBACK_RR_COUNTER

    if not os.path.exists(image_path):
        print(f"upload_to_cdn: File not found: {image_path}")
        return None

    _ensure_cdn_db_hydrated()

    # Check in-memory/Neon cache first (instant 0.0001s; auto-upgrades legacy pixhost/pomf2 when Cloudinary is active)
    cache_key = os.path.basename(image_path)
    if not force:
        with _CACHE_LOCK:
            cached_url = _MEM_CACHE.get(cache_key)
            if _is_reusable_cached_cdn_url(cached_url):
                return cached_url

    url = 'https://freeimage.host/api/1/upload'
    api_key = os.environ.get('FREEIMAGE_API_KEY', '6d207e02198a847aa98d0a2a901485a5')
    req_timeout = timeout_override if timeout_override is not None else (14 if fast_fail else 18)
    eff_retries = max(1, int(max_retries or 2))
    cdn_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': 'application/json'
    }

    # Prepare bytes once: keep FULL 2400x2400 resolution, optimize to <=580KB (~2x faster for Shopee & Render!)
    try:
        upload_bytes = _prepare_shopee_jpeg_bytes(image_path, max_bytes=580_000)
    except Exception as prep_err:
        print(f"upload_to_cdn: failed preparing bytes for {image_path}: {prep_err}")
        return None
    if not upload_bytes:
        return None

    # Tier 0: Cloudinary Enterprise CDN (res.cloudinary.com) — primary when configured (zero 429, ~0.15s!)
    if _get_cloudinary_credentials()[0]:
        for c_try in range(2):
            cl_url = _upload_to_cloudinary(cache_key, upload_bytes, timeout=req_timeout)
            if _is_trusted_permanent_cdn_url(cl_url):
                _save_cdn_cache_threadsafe(cache_key, cl_url)
                return cl_url
            if c_try == 0:
                time.sleep(0.4)

    # Tier 1A: Freeimage.host (iili.io — Cloudflare CDN) — skip temporarily if Freeimage rate-limited Render's IP
    with _CACHE_LOCK:
        in_freeimage_cooldown = bool(time.time() < _CDN_COOLDOWN_UNTIL)

    if not in_freeimage_cooldown:
        tier1_attempts = min(eff_retries, 2) if fast_fail else eff_retries
        for attempt in range(tier1_attempts):
            try:
                # Gentle 0.55s spacing across concurrent threads to stay under Freeimage's burst rate limit
                with _FREEIMAGE_PACING_LOCK:
                    now_ts = time.time()
                    gap = 0.55 - (now_ts - _LAST_FREEIMAGE_UPLOAD_TS)
                    if gap > 0:
                        time.sleep(gap)
                    _LAST_FREEIMAGE_UPLOAD_TS = time.time()

                r = _IMG_HTTP_SESSION.post(
                    url,
                    data={'key': api_key, 'action': 'upload', 'format': 'json'},
                    files={'source': (cache_key, io.BytesIO(upload_bytes), 'image/jpeg')},
                    headers=cdn_headers,
                    timeout=(5, req_timeout)
                )
                if r.status_code == 200:
                    data = r.json()
                    res_url = data.get('image', {}).get('url')
                    if res_url and 'iili.io' in res_url:
                        with _CACHE_LOCK:
                            _CDN_FAIL_STREAK = 0
                            _CDN_COOLDOWN_UNTIL = 0.0
                        _save_cdn_cache_threadsafe(cache_key, res_url)
                        return res_url
                    else:
                        print(f"Freeimage upload attempt {attempt+1} unexpected payload:", str(data)[:160])
                elif r.status_code == 429:
                    # Respect Retry-After header when provided (clamped 15..60s), default 45s so long batches recover!
                    cooldown_sec = 45.0
                    try:
                        ra = float(r.headers.get("Retry-After", ""))
                        if ra > 0:
                            cooldown_sec = max(15.0, min(60.0, ra))
                    except Exception:
                        pass
                    with _CACHE_LOCK:
                        _CDN_COOLDOWN_UNTIL = time.time() + cooldown_sec
                    print(f"[upload_to_cdn] Freeimage HTTP 429 -> switching to fallback CDNs for {cooldown_sec:.0f}s")
                    break
                elif r.status_code in (400, 403, 413):
                    print(f"Freeimage upload rejected HTTP {r.status_code} (switching to fallback CDNs):", r.text[:160])
                    with _CACHE_LOCK:
                        _CDN_FAIL_STREAK += 1
                        if _CDN_FAIL_STREAK >= 2:
                            _CDN_COOLDOWN_UNTIL = time.time() + 45.0
                    break
                else:
                    print(f"Freeimage upload attempt {attempt+1} HTTP {r.status_code}:", r.text[:160])
            except Exception as e:
                print(f"Freeimage upload attempt {attempt+1} failed:", e)
            if attempt + 1 < tier1_attempts:
                time.sleep(0.8)

        with _CACHE_LOCK:
            _CDN_FAIL_STREAK += 1
            if _CDN_FAIL_STREAK >= 2:
                _CDN_COOLDOWN_UNTIL = time.time() + 45.0
                print("[upload_to_cdn] Freeimage failed 2x -> switching to fallback CDNs for 45s")

    # Tier 1B: Optional ImgBB (i.ibb.co — Cloudflare CDN) when IMGBB_API_KEY is configured
    if os.environ.get("IMGBB_API_KEY"):
        ibb_url = _upload_to_imgbb(cache_key, upload_bytes, timeout=req_timeout)
        if _is_trusted_permanent_cdn_url(ibb_url):
            _save_cdn_cache_threadsafe(cache_key, ibb_url)
            return ibb_url

    # Tier 2/3: Round-robin across pomf2.lain.la & api.pixhost.to so Shopee downloads are spread evenly
    # instead of piling 150+ concurrent requests onto a single origin server!
    with _CACHE_LOCK:
        rr_idx = _FALLBACK_RR_COUNTER
        _FALLBACK_RR_COUNTER += 1
        pomf_ready = bool(time.time() >= _POMF2_COOLDOWN_UNTIL)

    if not pomf_ready:
        fallback_order = ("pixhost",)
    elif rr_idx % 2 == 0:
        fallback_order = ("pomf2", "pixhost")
    else:
        fallback_order = ("pixhost", "pomf2")

    for provider in fallback_order:
        for attempt_fb in range(2):
            if provider == "pomf2":
                fb_url = _upload_to_pomf2(cache_key, upload_bytes, timeout=18)
            else:
                fb_url = _upload_to_pixhost(cache_key, upload_bytes, timeout=18)
            if _is_trusted_permanent_cdn_url(fb_url):
                _save_cdn_cache_threadsafe(cache_key, fb_url)
                return fb_url
            # If pomf2 just entered cooldown, immediately try pixhost instead of retrying
            if provider == "pomf2":
                with _CACHE_LOCK:
                    if time.time() < _POMF2_COOLDOWN_UNTIL:
                        break
            if attempt_fb == 0:
                time.sleep(0.4)

    return None


# ==============================================================================
# FEATURE 1: MULTI-IMAGE COLLAGE BUILDER ("อุปกรณ์ในกล่องครบชุด / What's in the box")
# ==============================================================================

BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
    'Accept': 'image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8',
    'Referer': 'https://shop.ktw.co.th/'
}

_RAW_IMG_CACHE = collections.OrderedDict()

_ALLOWED_REMOTE_IMAGE_HOSTS = (
    "shop.ktw.co.th",
    "ktw.co.th",
    "res.cloudinary.com",
    "iili.io",
    "i.ibb.co",
    "pomf2.lain.la",
    "pixhost.to",
    "cf.shopee.co.th",
    "down-th.img.susercontent.com",
    "susercontent.com",
    "megatool-yrho.onrender.com",
)


def _is_safe_remote_image_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").strip().lower()
        if not host or host in ("localhost", "0.0.0.0") or host.endswith(".local") or host.endswith(".internal"):
            return False
        # Block direct private / loopback / link-local IP addresses (SSRF protection)
        try:
            ip_obj = ipaddress.ip_address(host)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
                return False
        except ValueError:
            pass
        return any(host == dom or host.endswith("." + dom) for dom in _ALLOWED_REMOTE_IMAGE_HOSTS)
    except Exception:
        return False


def _is_safe_local_image_path(path_str: str) -> bool:
    try:
        real_p = os.path.realpath(path_str)
        allowed_roots = [
            os.path.realpath("app/static"),
            os.path.realpath("assets"),
            os.path.realpath(tempfile.gettempdir()),
        ]
        return any(real_p == root or real_p.startswith(root + os.sep) for root in allowed_roots)
    except Exception:
        return False


def fetch_image_safe(url_or_path):
    if not url_or_path:
        raise ValueError("Empty image path or url")

    raw_str = str(url_or_path).strip()
    # 1. Clean path prefixes
    if raw_str.startswith('/ktwcommercewebservices/v2'):
        raw_str = raw_str.replace('/ktwcommercewebservices/v2', '')

    # 2. Local static files on disk (strictly confined to app/static, assets, or temp dir)
    local_candidate = None
    if raw_str.startswith('/static/'):
        local_candidate = f"app{raw_str}".split('?')[0]
    elif raw_str.startswith('static/'):
        local_candidate = f"app/{raw_str}".split('?')[0]
    elif not raw_str.startswith(('http://', 'https://', '/')) and os.path.exists(raw_str):
        local_candidate = raw_str

    if local_candidate and os.path.exists(local_candidate):
        if not _is_safe_local_image_path(local_candidate):
            raise ValueError(f"Blocked unsafe local image path: {local_candidate}")
        with Image.open(local_candidate) as im_src:
            return im_src.convert('RGBA')

    # 3. KTW root-relative URLs
    if raw_str.startswith('/'):
        raw_str = f"https://shop.ktw.co.th{raw_str}"

    # 4. Web URLs with SSRF allowlist, thread-safe LRU cache, connection pooling, and retries
    if raw_str.startswith(('http://', 'https://')):
        if not _is_safe_remote_image_url(raw_str):
            raise ValueError(f"Blocked disallowed remote image URL: {raw_str}")
        cache_key = raw_str
        if _IMG_CACHE_MAX_ITEMS > 0:
            with _RAW_IMG_CACHE_LOCK:
                if cache_key in _RAW_IMG_CACHE:
                    _RAW_IMG_CACHE.move_to_end(cache_key)
                    return _RAW_IMG_CACHE[cache_key].copy()

        last_err = None
        last_status = 'unknown'
        for attempt in range(2):
            try:
                resp = _IMG_HTTP_SESSION.get(raw_str, headers=BROWSER_HEADERS, timeout=(5, 15))
                last_status = resp.status_code
                if resp.status_code == 200 and len(resp.content) > 100:
                    with Image.open(io.BytesIO(resp.content)) as im_opened:
                        # Cap oversized >2400px raw photos immediately so a single 4000x4000 photo can't spike 512MB RAM
                        if max(im_opened.size) > 2400:
                            im_opened.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
                        im_rgba = im_opened.convert('RGBA')
                    if _IMG_CACHE_MAX_ITEMS <= 0:
                        return im_rgba
                    with _RAW_IMG_CACHE_LOCK:
                        _RAW_IMG_CACHE[cache_key] = im_rgba
                        _RAW_IMG_CACHE.move_to_end(cache_key)
                        while len(_RAW_IMG_CACHE) > _IMG_CACHE_MAX_ITEMS:
                            _, evicted_im = _RAW_IMG_CACHE.popitem(last=False)
                            if hasattr(evicted_im, "close"):
                                try:
                                    evicted_im.close()
                                except Exception:
                                    pass
                    return im_rgba.copy()
            except Exception as e:
                last_err = e
                time.sleep(0.5)
        if last_err:
            raise last_err
        raise ValueError(f"HTTP fetch failed for {raw_str} (status {last_status})")

    raise ValueError(f"Unsupported or missing image path: {raw_str}")

def trim_white_space(im, threshold=245):
    """Trims excess whitespace borders around product images to maximize fill"""
    if im.mode != 'RGBA':
        im = im.convert('RGBA')
    gray = im.convert('L')
    bw = gray.point(lambda x: 255 if x < threshold else 0, mode='1')
    crop_box = bw.getbbox()
    if crop_box:
        pad = 8
        w, h = im.size
        x1 = max(0, crop_box[0] - pad)
        y1 = max(0, crop_box[1] - pad)
        x2 = min(w, crop_box[2] + pad)
        y2 = min(h, crop_box[3] + pad)
        return im.crop((x1, y1, x2, y2))
    return im

def smart_split_title(title: str) -> list:
    """
    Intelligently splits long Thai text into 2 balanced lines:
    1. Explicit \n or | delimiter
    2. Space near middle
    3. Natural Thai phrase/keyword boundary
    4. Middle character split fallback
    """
    title = str(title or "").strip()
    if not title:
        return []
    if "\n" in title:
        return [l.strip() for l in title.split("\n") if l.strip()][:2]
    if "|" in title:
        return [l.strip() for l in title.split("|") if l.strip()][:2]
    if " " in title:
        words = title.split(" ")
        mid = len(title) / 2
        best_diff = 999
        best_idx = 1
        curr_len = 0
        for i in range(len(words) - 1):
            curr_len += len(words[i]) + 1
            diff = abs(curr_len - mid)
            if diff < best_diff:
                best_diff = diff
                best_idx = i + 1
        l1 = " ".join(words[:best_idx]).strip()
        l2 = " ".join(words[best_idx:]).strip()
        return [l1, l2]
    keywords = ["ครบชุด", "พร้อมใช้งาน", "ในกล่อง", "พร้อม", "อุปกรณ์", "แถมฟรี", "ของแท้", "ประกัน", "รับประกัน", "ชุด", "กล่อง"]
    candidates = []
    for kw in keywords:
        pos = 0
        while True:
            idx = title.find(kw, pos)
            if idx == -1:
                break
            if 5 <= idx <= len(title) - 4:
                candidates.append(idx)
            pos = idx + len(kw)
    if candidates:
        mid = len(title) / 2
        candidates.sort(key=lambda x: abs(x - mid))
        split_pt = candidates[0]
        return [title[:split_pt].strip(), title[split_pt:].strip()]
    mid = len(title) // 2
    return [title[:mid].strip(), title[mid:].strip()]


def generate_collage(
    image_urls,
    output_path,
    title="",
    badge_text="มีสต็อกพร้อมส่งทันที",
    shop_name="MEGATOOL",
    model_text="",
    font_size=38,
    position="top-left",
    text_color="#FFFFFF",
    badge_style="solid"
):
    """
    Combines 2 to 4 product images directly inside the official MEGATOOL shop template:
    - 1200x1200px Clean White background
    - Solid Red Outer Border (#EF1C25, 22px)
    - Top-Right: MEGATOOL official red logo (with curved smile under OO)
    - Top-Left: Collage Title badge pill (e.g. 📦 อุปกรณ์มาตรฐานในกล่องครบชุด)
    - Center Safe Area: 2-4 photos with numbered red circle badges ① ② ③ ④
    - Bottom-Right: 'ของแท้ 100%' + Slanted Red Ribbon 'มีสต็อกพร้อมส่งทันที'
    - Card slots strictly avoid overlapping with the logo and ribbon!
    """
    CANVAS_SIZE = 1200
    RED = (239, 28, 37, 255)
    TOOL_NAVY = (15, 62, 104, 255)
    POWER_ORANGE = (245, 130, 32, 255)
    WHITE = (255, 255, 255, 255)

    is_bigpower = bool(shop_name and ('bigpower' in shop_name.lower() or 'big power' in shop_name.lower() or 'shop2' in shop_name.lower() or 'shop_2' in shop_name.lower()))
    is_mega = not is_bigpower and (not shop_name or 'mega' in shop_name.lower() or 'zonix' in shop_name.lower() or 'shop1' in shop_name.lower() or 'shop_1' in shop_name.lower())
    theme_color = TOOL_NAVY if is_bigpower else RED

    def _parse_rgba(color_val, default=(255, 255, 255, 255)):
        if not color_val:
            return default
        if isinstance(color_val, (tuple, list)):
            if len(color_val) == 3:
                return (color_val[0], color_val[1], color_val[2], 255)
            return tuple(color_val)
        try:
            from PIL import ImageColor
            rgb = ImageColor.getrgb(str(color_val).strip())
            if len(rgb) == 3:
                return (rgb[0], rgb[1], rgb[2], 255)
            return rgb
        except Exception:
            return default

    TEXT_COLOR = _parse_rgba(text_color, WHITE)
    b_style = (badge_style or "solid").lower().strip()
    if b_style not in ("solid", "white", "outline", "none", "transparent"):
        b_style = "solid"
    if b_style == "outline":
        b_style = "white"
    elif b_style == "transparent":
        b_style = "none"

    THEME_COLOR = _parse_rgba(text_color, RED)
    tr, tg, tb = THEME_COLOR[:3]
    tlum = 0.299 * tr + 0.587 * tg + 0.114 * tb
    is_pure_white = (tr > 240 and tg > 240 and tb > 240)

    if is_pure_white:
        solid_model_fill = RED
        solid_model_text = WHITE
        accent_color = RED
    else:
        solid_model_fill = THEME_COLOR
        solid_model_text = WHITE if tlum < 165 else (15, 23, 42, 255)
        accent_color = THEME_COLOR

    canvas = Image.new("RGBA", (CANVAS_SIZE, CANVAS_SIZE), WHITE)
    draw = ImageDraw.Draw(canvas)

    # 1. Load images
    loaded_imgs = []
    for u in image_urls[:4]:
        try:
            raw_im = fetch_image_safe(u)
            loaded_imgs.append(raw_im)
        except Exception as e:
            print("Error loading image for collage:", e)

    if not loaded_imgs:
        raise ValueError("ไม่สามารถดาวน์โหลดรูปภาพได้ กรุณาลองใหม่อีกครั้ง")

    count = len(loaded_imgs)

    # 2. Render Product Image(s)
    if count == 1:
        # Single image mode: EXACT identical scaling & centered framing as generate_cover (zero offset, zero shift!)
        img = loaded_imgs[0]
        im_w, im_h = img.size
        scale = min(CANVAS_SIZE / im_w, CANVAS_SIZE / im_h)
        new_w = int(im_w * scale)
        new_h = int(im_h * scale)
        resized_im = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        px = (CANVAS_SIZE - new_w) // 2
        py = (CANVAS_SIZE - new_h) // 2
        canvas.paste(resized_im, (px, py), resized_im if resized_im.mode == "RGBA" else None)
    else:
        # Multi-image collage mode (2-4 images): trim excess margins and arrange in grid slots
        trimmed_imgs = [trim_white_space(im) for im in loaded_imgs]
        slots = []
        gap = 20

        if count == 2:
            w_each = 530
            slots.append([45, 145, 45 + w_each, 1140])       # Left: large tool
            slots.append([45 + w_each + gap, 145, 1155, 920]) # Right: accessories (safe above ribbon)

        elif count == 3:
            w_left = 530
            h_right_each = 365
            slots.append([45, 145, 45 + w_left, 1140])                                              # Left full height
            slots.append([45 + w_left + gap, 145, 1155, 145 + h_right_each])                        # Top right
            slots.append([45 + w_left + gap, 145 + h_right_each + gap, 1155, 145 + (h_right_each * 2) + gap]) # Middle right

        else: # 4 images
            slots.append([45, 145, 585, 620])   # Slot 1: Top-Left
            slots.append([605, 145, 1155, 520])  # Slot 2: Top-Right
            slots.append([45, 640, 585, 1140])  # Slot 3: Bottom-Left
            slots.append([605, 540, 1155, 915])  # Slot 4: Bottom-Right

        font_num = load_font("tahomabd.ttf", 26)

        for idx, (slot, img) in enumerate(zip(slots, trimmed_imgs)):
            sx1, sy1, sx2, sy2 = slot
            draw.rounded_rectangle([sx1, sy1, sx2, sy2], radius=16, fill=(255, 255, 255, 255), outline=(226, 232, 240, 255), width=2)
            pad = 20

            avail_w = (sx2 - sx1) - (pad * 2)
            avail_h = (sy2 - sy1) - (pad * 2)

            im_w, im_h = img.size
            scale = min(avail_w / im_w, avail_h / im_h)
            new_w = max(10, int(im_w * scale))
            new_h = max(10, int(im_h * scale))
            resized_im = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

            px = sx1 + (sx2 - sx1 - new_w) // 2
            py = sy1 + (sy2 - sy1 - new_h) // 2
            canvas.paste(resized_im, (px, py), resized_im)

            # Number Circle Badge
            badge_r = 20
            bx = sx1 + 16
            by = sy1 + 16
            draw.ellipse([bx, by, bx + (badge_r * 2), by + (badge_r * 2)], fill=RED)
            num_str = str(idx + 1)
            nb = font_num.getbbox(num_str)
            nw = nb[2] - nb[0]
            nh = nb[3] - nb[1]
            draw.text((bx + badge_r - nw // 2, by + badge_r - nh // 2 - 2), num_str, font=font_num, fill=WHITE)

    # 4. Collage Title Badge Pill
    # Strip emojis and leading symbols that cause square tofu boxes
    clean_model = re.sub(r'[𐀀-􏿿]|[☀-➿]', '', str(model_text or '')).strip()
    clean_title = re.sub(r'[𐀀-􏿿]|[☀-➿]', '', str(title or '')).strip()

    pos = (position or "top-left").lower().strip()
    if pos not in ("top-left", "top-right", "bottom-left", "center"):
        pos = "top-left"

    base_sz = int(font_size or 38)
    base_sz = max(24, min(80, base_sz))

    if pos in ("top-left", "top-right"):
        max_total_w = 640
    elif pos == "bottom-left":
        max_total_w = 555
    else:
        max_total_w = 950
    SLATE = (15, 23, 42, 255)

    if clean_model and clean_title:
        # CASE 1: Both Model + Title -> Two-tone pill (Red on left + Slate on right)
        f_t_check = load_font("leelawdb.ttf", max(22, int(base_sz * 0.72)))
        f_m_check = load_font("leelawdb.ttf", base_sz)
        wm_check = (f_m_check.getbbox(clean_model)[2] - f_m_check.getbbox(clean_model)[0]) + 44
        wt_check = (f_t_check.getbbox(clean_title)[2] - f_t_check.getbbox(clean_title)[0]) + 40

        if ("\n" in clean_title) or ("|" in clean_title) or (wm_check + wt_check > max_total_w):
            lines = smart_split_title(clean_title)
        else:
            lines = [clean_title]

        is_multiline = len(lines) > 1

        sz_m = base_sz
        sz_t = max(18, int(base_sz * (0.68 if is_multiline else 0.75)))
        f_m = load_font("leelawdb.ttf", sz_m)
        f_t = load_font("leelawdb.ttf", sz_t)

        while True:
            bm = f_m.getbbox(clean_model)
            wm = bm[2] - bm[0]
            pad_m = max(16, int(sz_m * 0.48))
            w_left = wm + (pad_m * 2)

            line_boxes = [f_t.getbbox(l) for l in lines]
            wt = max((b[2] - b[0]) for b in line_boxes) if line_boxes else 0
            pad_t = max(16, int(sz_t * 0.55))
            w_right = wt + (pad_t * 2)

            total_w = w_left + w_right
            if total_w <= max_total_w or (sz_m <= 22 and sz_t <= 15):
                break
            if sz_m > 22:
                sz_m -= 1
            if sz_t > 15:
                sz_t -= 1
            f_m = load_font("leelawdb.ttf", sz_m)
            f_t = load_font("leelawdb.ttf", sz_t)

        if total_w > max_total_w:
            ratio = max_total_w / total_w
            w_left = int(w_left * ratio)
            w_right = max_total_w - w_left
            total_w = max_total_w

        ht_line = max((b[3] - b[1]) for b in line_boxes) if line_boxes else 20
        line_gap = max(4, int(sz_t * 0.2))
        total_lines_h = (ht_line * len(lines)) + (line_gap * (len(lines) - 1))

        pill_h = max(78, total_lines_h + 30) if is_multiline else max(52, int(sz_m * 1.55))

        if pos == "top-left":
            pill_x1 = 45
            pill_y1 = 36 if is_multiline else 39
            pill_x2 = min(pill_x1 + total_w, 645)
            total_w = pill_x2 - pill_x1
            w_right = total_w - w_left
        elif pos == "top-right":
            total_w = min(total_w, max_total_w)
            pill_x1 = max(540, CANVAS_SIZE - 45 - total_w)
            pill_y1 = 36 if is_multiline else 39
            pill_x2 = CANVAS_SIZE - 45
            total_w = pill_x2 - pill_x1
            w_right = total_w - w_left
        elif pos == "bottom-left":
            pill_x1 = 45
            pill_y1 = CANVAS_SIZE - 42 - pill_h
            pill_x2 = pill_x1 + total_w
        elif pos == "center":
            pill_x1 = (CANVAS_SIZE - total_w) // 2
            pill_y1 = (CANVAS_SIZE - pill_h) // 2
            pill_x2 = pill_x1 + total_w

        pill_y2 = pill_y1 + pill_h

        hm = bm[3] - bm[1]
        start_ty = pill_y1 + (pill_h - total_lines_h) // 2

        if b_style == "solid":
            if pos in ("center", "bottom-left"):
                draw.rounded_rectangle([pill_x1 + 3, pill_y1 + 4, pill_x2 + 3, pill_y2 + 4], radius=16, fill=(0, 0, 0, 70))
            draw.rounded_rectangle([pill_x1, pill_y1, pill_x2, pill_y2], radius=16, fill=SLATE)
            draw.rounded_rectangle([pill_x1, pill_y1, pill_x1 + w_left, pill_y2], radius=16, fill=solid_model_fill)
            draw.rectangle([pill_x1 + w_left - 16, pill_y1, pill_x1 + w_left, pill_y2], fill=solid_model_fill)

            tx_m = pill_x1 + (w_left - wm) // 2
            ty_m = pill_y1 + (pill_h - hm) // 2 - bm[1]
            draw.text((tx_m, ty_m), clean_model, font=f_m, fill=solid_model_text)

            curr_y = start_ty
            for i, l in enumerate(lines):
                b = line_boxes[i]
                lw = b[2] - b[0]
                lx = pill_x1 + w_left + (w_right - lw) // 2
                draw.text((lx, curr_y - b[1]), l, font=f_t, fill=WHITE)
                curr_y += ht_line + line_gap

        elif b_style == "white":
            if pos in ("center", "bottom-left"):
                draw.rounded_rectangle([pill_x1 + 3, pill_y1 + 4, pill_x2 + 3, pill_y2 + 4], radius=16, fill=(0, 0, 0, 35))
            draw.rounded_rectangle([pill_x1, pill_y1, pill_x2, pill_y2], radius=16, fill=WHITE, outline=accent_color, width=3)
            draw.line([(pill_x1 + w_left, pill_y1 + 8), (pill_x1 + w_left, pill_y2 - 8)], fill=(203, 213, 225, 255), width=2)

            tx_m = pill_x1 + (w_left - wm) // 2
            ty_m = pill_y1 + (pill_h - hm) // 2 - bm[1]
            draw.text((tx_m, ty_m), clean_model, font=f_m, fill=accent_color)

            curr_y = start_ty
            for i, l in enumerate(lines):
                b = line_boxes[i]
                lw = b[2] - b[0]
                lx = pill_x1 + w_left + (w_right - lw) // 2
                draw.text((lx, curr_y - b[1]), l, font=f_t, fill=SLATE)
                curr_y += ht_line + line_gap

        else:  # b_style == "none"
            tx_m = pill_x1
            ty_m = pill_y1 + (pill_h - hm) // 2 - bm[1]
            draw.text((tx_m, ty_m), clean_model, font=f_m, fill=accent_color)

            curr_y = start_ty
            for i, l in enumerate(lines):
                b = line_boxes[i]
                lw = b[2] - b[0]
                lx = pill_x1 + w_left + 16
                draw.text((lx, curr_y - b[1]), l, font=f_t, fill=SLATE)
                curr_y += ht_line + line_gap

    elif clean_model and not clean_title:
        # CASE 2: Only Model -> Single bold Red pill!
        sz_m = base_sz
        f_m = load_font("leelawdb.ttf", sz_m)
        while True:
            bm = f_m.getbbox(clean_model)
            wm = bm[2] - bm[0]
            pad_m = max(18, int(sz_m * 0.55))
            total_w = wm + (pad_m * 2)
            if total_w <= max_total_w or sz_m <= 20:
                break
            sz_m -= 1
            f_m = load_font("leelawdb.ttf", sz_m)

        total_w = min(total_w, max_total_w)
        pill_h = max(52, int(sz_m * 1.55))

        if pos == "top-left":
            pill_x1 = 45
            pill_y1 = 39
            pill_x2 = min(pill_x1 + total_w, 645)
            total_w = pill_x2 - pill_x1
        elif pos == "top-right":
            total_w = min(total_w, max_total_w)
            pill_x1 = max(540, CANVAS_SIZE - 45 - total_w)
            pill_y1 = 39
            pill_x2 = CANVAS_SIZE - 45
        elif pos == "bottom-left":
            pill_x1 = 45
            pill_y1 = CANVAS_SIZE - 42 - pill_h
            pill_x2 = pill_x1 + total_w
        elif pos == "center":
            pill_x1 = (CANVAS_SIZE - total_w) // 2
            pill_y1 = (CANVAS_SIZE - pill_h) // 2
            pill_x2 = pill_x1 + total_w

        pill_y2 = pill_y1 + pill_h

        hm = bm[3] - bm[1]
        ty_m = pill_y1 + (pill_h - hm) // 2 - bm[1]

        if b_style == "solid":
            if pos in ("center", "bottom-left"):
                draw.rounded_rectangle([pill_x1 + 3, pill_y1 + 4, pill_x2 + 3, pill_y2 + 4], radius=16, fill=(0, 0, 0, 70))
            draw.rounded_rectangle([pill_x1, pill_y1, pill_x2, pill_y2], radius=16, fill=solid_model_fill)
            tx_m = pill_x1 + (total_w - wm) // 2
            draw.text((tx_m, ty_m), clean_model, font=f_m, fill=solid_model_text)

        elif b_style == "white":
            if pos in ("center", "bottom-left"):
                draw.rounded_rectangle([pill_x1 + 3, pill_y1 + 4, pill_x2 + 3, pill_y2 + 4], radius=16, fill=(0, 0, 0, 35))
            draw.rounded_rectangle([pill_x1, pill_y1, pill_x2, pill_y2], radius=16, fill=WHITE, outline=accent_color, width=3)
            tx_m = pill_x1 + (total_w - wm) // 2
            draw.text((tx_m, ty_m), clean_model, font=f_m, fill=accent_color)

        else:  # b_style == "none"
            tx_m = pill_x1
            draw.text((tx_m, ty_m), clean_model, font=f_m, fill=accent_color)

    elif not clean_model and clean_title:
        # CASE 3: Only Title -> Single solid Slate pill!
        f_t_check = load_font("leelawdb.ttf", max(22, int(base_sz * 0.82)))
        wt_check = (f_t_check.getbbox(clean_title)[2] - f_t_check.getbbox(clean_title)[0]) + 44
        if ("\n" in clean_title) or ("|" in clean_title) or (wt_check > max_total_w):
            lines = smart_split_title(clean_title)
        else:
            lines = [clean_title]

        is_multiline = len(lines) > 1
        sz_t = max(20, int(base_sz * (0.70 if is_multiline else 0.82)))
        f_t = load_font("leelawdb.ttf", sz_t)

        while True:
            line_boxes = [f_t.getbbox(l) for l in lines]
            wt = max((b[2] - b[0]) for b in line_boxes) if line_boxes else 0
            pad_t = max(18, int(sz_t * 0.58))
            pill_w = wt + (pad_t * 2)
            if pill_w <= max_total_w or sz_t <= 16:
                break
            sz_t -= 1
            f_t = load_font("leelawdb.ttf", sz_t)

        if pill_w > max_total_w:
            pill_w = max_total_w

        ht_line = max((b[3] - b[1]) for b in line_boxes) if line_boxes else 20
        line_gap = max(4, int(sz_t * 0.2))
        total_lines_h = (ht_line * len(lines)) + (line_gap * (len(lines) - 1))
        pill_h = max(72, total_lines_h + 28) if is_multiline else max(52, int(sz_t * 1.6))

        if pos == "top-left":
            pill_x1 = 45
            pill_y1 = 36 if is_multiline else 39
            pill_x2 = min(pill_x1 + pill_w, 645)
            pill_w = pill_x2 - pill_x1
        elif pos == "top-right":
            pill_w = min(pill_w, max_total_w)
            pill_x1 = max(540, CANVAS_SIZE - 45 - pill_w)
            pill_y1 = 36 if is_multiline else 39
            pill_x2 = CANVAS_SIZE - 45
        elif pos == "bottom-left":
            pill_x1 = 45
            pill_y1 = CANVAS_SIZE - 42 - pill_h
            pill_x2 = pill_x1 + pill_w
        elif pos == "center":
            pill_x1 = (CANVAS_SIZE - pill_w) // 2
            pill_y1 = (CANVAS_SIZE - pill_h) // 2
            pill_x2 = pill_x1 + pill_w

        pill_y2 = pill_y1 + pill_h

        start_ty = pill_y1 + (pill_h - total_lines_h) // 2
        if b_style == "solid":
            if pos in ("center", "bottom-left"):
                draw.rounded_rectangle([pill_x1 + 3, pill_y1 + 4, pill_x2 + 3, pill_y2 + 4], radius=16, fill=(0, 0, 0, 70))
            draw.rounded_rectangle([pill_x1, pill_y1, pill_x2, pill_y2], radius=16, fill=SLATE if is_pure_white else solid_model_fill)
            curr_y = start_ty
            for i, l in enumerate(lines):
                b = line_boxes[i]
                lw = b[2] - b[0]
                lx = pill_x1 + (pill_w - lw) // 2
                draw.text((lx, curr_y - b[1]), l, font=f_t, fill=WHITE if is_pure_white else solid_model_text)
                curr_y += ht_line + line_gap

        elif b_style == "white":
            if pos in ("center", "bottom-left"):
                draw.rounded_rectangle([pill_x1 + 3, pill_y1 + 4, pill_x2 + 3, pill_y2 + 4], radius=16, fill=(0, 0, 0, 35))
            draw.rounded_rectangle([pill_x1, pill_y1, pill_x2, pill_y2], radius=16, fill=WHITE, outline=accent_color, width=3)
            curr_y = start_ty
            for i, l in enumerate(lines):
                b = line_boxes[i]
                lw = b[2] - b[0]
                lx = pill_x1 + (pill_w - lw) // 2
                draw.text((lx, curr_y - b[1]), l, font=f_t, fill=accent_color)
                curr_y += ht_line + line_gap

        else:  # b_style == "none"
            curr_y = start_ty
            for i, l in enumerate(lines):
                b = line_boxes[i]
                lw = b[2] - b[0]
                lx = pill_x1
                draw.text((lx, curr_y - b[1]), l, font=f_t, fill=accent_color)
                curr_y += ht_line + line_gap

    else:
        # CASE 4: Neither Model nor Title -> Clean canvas without any pill!
        pass

    # 5. Shop Logo & Outer Border (MEGATOOL Red vs BigPower Tools Navy)
    border_w = 22
    margin_top = 30 if is_bigpower else 28

    if is_bigpower:
        f_prefix = load_font('arialbd.ttf', 72)
        f_tool = load_font('ariblk.ttf', 72)
        part_prefix = "BIGPOWER "
        char_t, char_o1, char_o2, char_l, char_s = 'T', 'O', 'O', 'L', 'S'
        w_prefix = draw.textbbox((0, 0), part_prefix, font=f_prefix)[2]
        w_t = draw.textbbox((0, 0), char_t, font=f_tool)[2]
        w_o1 = draw.textbbox((0, 0), char_o1, font=f_tool)[2]
        w_o2 = draw.textbbox((0, 0), char_o2, font=f_tool)[2]
        w_l = draw.textbbox((0, 0), char_l, font=f_tool)[2]
        w_s = draw.textbbox((0, 0), char_s, font=f_tool)[2]
        total_w = w_prefix + w_t + w_o1 + w_o2 + w_l + w_s
        x_start = 36 if pos == "top-right" else (CANVAS_SIZE - 36 - total_w)
        y_text = margin_top

        draw.text((x_start, y_text), part_prefix, fill=theme_color, font=f_prefix)
        xt = x_start + w_prefix
        draw.text((xt, y_text), char_t, fill=theme_color, font=f_tool)
        xo1 = xt + w_t
        draw.text((xo1, y_text), char_o1, fill=theme_color, font=f_tool)
        xo2 = xo1 + w_o1
        draw.text((xo2, y_text), char_o2, fill=theme_color, font=f_tool)
        xl = xo2 + w_o2
        draw.text((xl, y_text), char_l, fill=theme_color, font=f_tool)
        xs = xl + w_l
        draw.text((xs, y_text), char_s, fill=theme_color, font=f_tool)

        o1_box = draw.textbbox((xo1, y_text), char_o1, font=f_tool)
        o2_box = draw.textbbox((xo2, y_text), char_o2, font=f_tool)
        arc_left = o1_box[0] + 2
        arc_right = o2_box[2] - 2
        arc_top = o1_box[3] - 8
        arc_bot = o1_box[3] + 22
        draw.arc([arc_left, arc_top, arc_right, arc_bot], start=12, end=168, fill=POWER_ORANGE, width=6)
    else:
        f_prefix = load_font('arialbd.ttf', 84)
        f_tool = load_font('ariblk.ttf', 84)
        part_prefix = 'MEGA'
        char_t, char_o1, char_o2, char_l = 'T', 'O', 'O', 'L'
        w_prefix = draw.textbbox((0, 0), part_prefix, font=f_prefix)[2]
        w_t = draw.textbbox((0, 0), char_t, font=f_tool)[2]
        w_o1 = draw.textbbox((0, 0), char_o1, font=f_tool)[2]
        w_o2 = draw.textbbox((0, 0), char_o2, font=f_tool)[2]
        w_l = draw.textbbox((0, 0), char_l, font=f_tool)[2]
        total_w = w_prefix + w_t + w_o1 + w_o2 + w_l
        x_start = 32 if pos == "top-right" else (CANVAS_SIZE - 32 - total_w)
        y_text = margin_top

        draw.text((x_start, y_text), part_prefix, fill=RED, font=f_prefix)
        xt = x_start + w_prefix
        draw.text((xt, y_text), char_t, fill=RED, font=f_tool)
        xo1 = xt + w_t
        draw.text((xo1, y_text), char_o1, fill=RED, font=f_tool)
        xo2 = xo1 + w_o1
        draw.text((xo2, y_text), char_o2, fill=RED, font=f_tool)
        xl = xo2 + w_o2
        draw.text((xl, y_text), char_l, fill=RED, font=f_tool)

        o1_box = draw.textbbox((xo1, y_text), char_o1, font=f_tool)
        o2_box = draw.textbbox((xo2, y_text), char_o2, font=f_tool)
        arc_left = o1_box[0] + 6
        arc_right = o2_box[2] - 6
        arc_top = o1_box[3] - 16
        arc_bot = o1_box[3] + 16
        draw.arc([arc_left, arc_top, arc_right, arc_bot], start=10, end=170, fill=RED, width=7)

    # 6. Bottom-Right: Slanted Ribbon Banner
    banner_h = 120
    y_top = CANVAS_SIZE - banner_h
    y_bot = CANVAS_SIZE
    x_slant_bot = 620
    x_slant_top = 685

    draw.polygon([
        (x_slant_bot, y_bot),
        (CANVAS_SIZE, y_bot),
        (CANVAS_SIZE, y_top),
        (x_slant_top, y_top)
    ], fill=theme_color)

    display_banner_text = badge_text or "มีสต็อกพร้อมส่งทันที"
    f_banner = load_font('tahomabd.ttf', 46)
    text_center_x = (x_slant_top + CANVAS_SIZE - border_w) // 2
    text_center_y = y_top + (banner_h // 2) - 4
    draw.text((text_center_x, text_center_y), display_banner_text, fill=WHITE, font=f_banner, anchor='mm')

    # 7. Above Banner: 'ของแท้ 100%'
    f_badge_thai = load_font('tahomabd.ttf', 54)
    f_badge_num = load_font('arialbd.ttf', 62)
    badge_y = y_top - 22

    num_str = "100%"
    thai_str = "ของแท้"

    num_box = draw.textbbox((0, 0), num_str, font=f_badge_num)
    num_w = num_box[2] - num_box[0]
    thai_box = draw.textbbox((0, 0), thai_str, font=f_badge_thai)
    thai_w = thai_box[2] - thai_box[0]

    num_x = CANVAS_SIZE - 45 - num_w
    thai_x = num_x - 30 - thai_w

    draw.text((thai_x, badge_y), thai_str, fill=theme_color, font=f_badge_thai, anchor='ls')
    draw.text((num_x, badge_y), num_str, fill=theme_color, font=f_badge_num, anchor='ls')

    draw.line([(num_x - 4, badge_y - 64), (num_x + num_w + 4, badge_y - 64)], fill=theme_color, width=4)
    draw.line([(num_x - 4, badge_y + 8), (num_x + num_w + 4, badge_y + 8)], fill=theme_color, width=4)

    # 8. Outer Border
    draw.rectangle([(0, 0), (CANVAS_SIZE - 1, CANVAS_SIZE - 1)], outline=theme_color, width=border_w)

    final_collage = canvas.convert('RGB')
    if final_collage.size != (2400, 2400):
        final_collage = final_collage.resize((2400, 2400), Image.Resampling.LANCZOS)
    _save_jpeg_atomic(final_collage, output_path, quality=95)
    try:
        final_collage.close()
        canvas.close()
    except Exception:
        pass
    gc.collect()
    return output_path


# ==============================================================================
# PERSISTENT COLLAGE STORAGE PER SKU
# ==============================================================================

COLLAGES_DATA_FILE = "app/data/product_collages.json"

def _load_collages_db(raise_on_corrupt: bool = False) -> dict:
    from app.storage_service import load_json_store
    data = load_json_store("product_collages.json", default=dict, raise_on_corrupt=raise_on_corrupt)
    return data if isinstance(data, dict) else {}

def _save_collages_db(data: dict):
    os.makedirs(os.path.dirname(COLLAGES_DATA_FILE), exist_ok=True)
    try:
        from app.storage_service import save_json_store
        save_json_store("product_collages.json", data)
    except Exception as e:
        print("Error saving product_collages.json:", e)

def save_custom_product_image(sku: str, image_url: str, cdn_url: str = None):
    """
    Saves a generated collage or custom image record for a SKU permanently.
    Never persists ephemeral onrender.com URLs as cdn_url.
    """
    if not sku or not image_url:
        return
    clean_cdn = cdn_url if (cdn_url and cdn_url.startswith('http') and 'onrender.com' not in cdn_url) else None
    from app.storage_service import get_store_lock
    with get_store_lock("product_collages.json"):
        db = _load_collages_db(raise_on_corrupt=True)
        if sku not in db or not isinstance(db[sku], list):
            db[sku] = []

        target_fname = os.path.basename(image_url.split('?')[0].replace('\\', '/'))
        exists = False
        dirty = False
        for item in db[sku]:
            if isinstance(item, dict):
                u = item.get("url", "")
                c = item.get("cdn_url", "")
                u_fname = os.path.basename(u.split('?')[0].replace('\\', '/'))
                if (target_fname and u_fname == target_fname) or (clean_cdn and clean_cdn == c) or (image_url == u):
                    exists = True
                    if clean_cdn and item.get("cdn_url") != clean_cdn:
                        item["cdn_url"] = clean_cdn
                        dirty = True
                    break
            elif isinstance(item, str):
                i_fname = os.path.basename(item.split('?')[0].replace('\\', '/'))
                if (target_fname and i_fname == target_fname) or item == image_url:
                    exists = True
                    break

        if not exists:
            from datetime import datetime
            entry = {
                "url": image_url,
                "cdn_url": clean_cdn or image_url,
                "created_at": datetime.now().isoformat()
            }
            db[sku].append(entry)
            dirty = True

        if dirty:
            _save_collages_db(db)

def get_custom_product_images(sku: str) -> list:
    """
    Returns list of all saved collage/custom image URLs for this SKU.
    Guarantees valid permanent external CDN URLs or verified existing disk files (never stale onrender.com).
    """
    if not sku:
        return []
    db = _load_collages_db()
    urls = []
    
    if sku in db:
        for item in db[sku]:
            if isinstance(item, dict):
                cdn_u = item.get("cdn_url") or ""
                local_u = item.get("url") or ""
                if cdn_u.startswith('http') and 'onrender.com' not in cdn_u:
                    u = cdn_u
                else:
                    u = local_u
            else:
                u = str(item)
            if u and u not in urls:
                urls.append(u)

    valid_urls = []
    for u in urls:
        if not u or u in valid_urls:
            continue
        if u.startswith('/static/covers/'):
            fname = os.path.basename(u.split('/static/covers/')[-1].split('?')[0])
            if not fname or not os.path.exists(os.path.join("app/static/covers", fname)):
                continue
        valid_urls.append(u)

    return valid_urls

def delete_custom_product_image(sku: str, image_url: str) -> bool:
    """
    Permanently deletes a specific custom collage image from JSON db, disk, and CDN cache (both local & Neon).
    Strictly guarded against empty filename / path traversal so it can NEVER wipe unrelated SKUs!
    """
    if not image_url or not str(image_url).strip():
        return False
    target_clean = str(image_url).strip().split('?')[0]
    target_fname = os.path.basename(target_clean.replace('\\', '/'))
    if not target_fname or target_fname in ('.', '..'):
        return False

    from app.storage_service import get_store_lock
    removed = False
    local_fnames_to_delete = []

    with get_store_lock("product_collages.json"):
        db = _load_collages_db(raise_on_corrupt=True)
        for k in list(db.keys()):
            if not isinstance(db[k], list):
                continue
            new_list = []
            for item in db[k]:
                u = (item.get("url", "") if isinstance(item, dict) else str(item)).split('?')[0]
                c = (item.get("cdn_url", "") if isinstance(item, dict) else "").split('?')[0]
                u_fname = os.path.basename(u.replace('\\', '/'))
                c_fname = os.path.basename(c.replace('\\', '/'))
                if (target_clean == u) or (target_clean == c) or (u_fname == target_fname) or (c_fname == target_fname):
                    removed = True
                    if u_fname and u_fname.endswith(('.jpg', '.jpeg', '.png')):
                        local_fnames_to_delete.append(u_fname)
                else:
                    new_list.append(item)
            if len(new_list) != len(db[k]):
                db[k] = new_list
                removed = True
        if removed:
            _save_collages_db(db)

    if target_fname.startswith(("collage_", "comparison_")) and target_fname.endswith((".jpg", ".jpeg", ".png")):
        local_fnames_to_delete.append(target_fname)

    # Clean memory + disk + Neon CDN cache atomically
    invalidate_cdn_cache(
        filenames=local_fnames_to_delete + [target_fname],
        url_matches=[target_clean],
        flush_db=True,
    )

    # Delete physical file strictly confined to app/static/covers/
    covers_dir = os.path.realpath("app/static/covers")
    for l_fname in set(local_fnames_to_delete):
        safe_fn = os.path.basename(l_fname)
        if not safe_fn or safe_fn != l_fname:
            continue
        disk_p = os.path.realpath(os.path.join(covers_dir, safe_fn))
        if disk_p.startswith(covers_dir + os.sep) and os.path.exists(disk_p):
            try:
                os.remove(disk_p)
                removed = True
            except Exception as e:
                print("Error removing collage file:", e)

    return removed


# ==============================================================================
# FEATURE 2: AUTO SPEC COMPARISON MATRIX CARD
# ==============================================================================

_BRAND_STRIP_PREFIX_RE = re.compile(
    r'^(?:DONG[\s\-]*CHENG|MAKITA|MAKTEC|POLO|JASIC|BOSCH|DEWALT|STANLEY|INGCO|KARCHER|IRWIN|BAHCO|FORCE|NACHI|TRANE|EBARA|MARATHON|NOVO|MITSUBISHI|HIKOKI|HITACHI|MILWAUKEE|PUMPKIN|TOTAL|ZINSANO|VALU|V[\-\s]?TECH|3M)\b[\s\-:]*',
    re.IGNORECASE,
)

def extract_model_label(name, sku, detail=None):
    clean_name = re.sub(r'\[.*?\]', '', name or '').strip()
    clean_name = _BRAND_STRIP_PREFIX_RE.sub('', clean_name).strip()
    norm_name = clean_name.replace('สวิทซ์', 'สวิทช์').replace('สวิตซ์', 'สวิทช์').replace('สวิตช์', 'สวิทช์')
    
    summary = (detail.get('summary') if detail else '') or ''
    keywords = (detail.get('keywords') if detail else []) or []
    
    UNIT_WORDS = {'MM', 'CM', 'M', 'KG', 'G', 'W', 'V', 'HP', 'L', 'BAR', 'PSI', 'PC', 'PCS', 'SET', 'INCH', 'PH', '1PH', '3PH', 'ใหม่'}
    BARE_SPEC_RE = re.compile(r'^\d+(?:\.\d+)?(?:V|W|A|MM|CM|M|KG|G|HP|L|BAR|PSI|T|PCS|PH)$', re.IGNORECASE)

    model_code = None

    # 1. Check name / summary for explicit 'รุ่น ...' (never search full description which mentions compatible batteries/accessories)
    for src in [clean_name, summary]:
        if not src:
            continue
        m_explicit = re.search(r'(?:รุ่น|โมเดล|Model)\s*[:\-]?\s*([A-Za-z0-9\+]+(?:[\-\.\_\+\/][A-Za-z0-9\+]+)*)', src, re.IGNORECASE)
        if m_explicit:
            cand = m_explicit.group(1).strip().rstrip('.,-()[]')
            if (
                cand.upper() not in UNIT_WORDS
                and not BARE_SPEC_RE.match(cand)
                and len(cand) >= 2
                and not cand.startswith('000')
            ):
                model_code = cand
                break

    if not model_code:
        # Strip leading packaging and size specifications (e.g. 4-32 MM, 10 มม., 1/2", 4", 12", 24T, etc.)
        core_text = re.sub(r'^\s*[\(\[]\s*(?:แพ็ค|กล่อง|ชุด|แถม|pack|box|set).*?[\)\]]\s*', '', norm_name, flags=re.IGNORECASE).strip()
        core_text = re.sub(r'^\s*\d+(?:[\.\-\/]\d+)?\s*(?:"|\'\'|นิ้ว|MM\b|มม\.?|CM\b|ซม\.?|M\b|เมตร|T\b)\s*', '', core_text, flags=re.IGNORECASE).strip()
        core_text = _BRAND_STRIP_PREFIX_RE.sub('', core_text).strip()

        # 2. Check if name starts with a model code (e.g. K-101, 8119-2PE, M0910B, WARRIOR140, MIG160D+, 9553NB, 3709)
        m_lead = re.match(
            r'^([A-Za-z0-9\+]+(?:[\-\_\+\/][A-Za-z0-9\+]+)+|[A-Za-z]{1,12}[0-9]+[A-Za-z0-9\+\/]*|[0-9]{2,}[A-Za-z]+[A-Za-z0-9\-\+\/]*|[0-9]{4}(?=\s|$))',
            core_text,
        )
        if m_lead:
            cand = m_lead.group(1).strip()
            if (
                cand.upper() not in UNIT_WORDS
                and not BARE_SPEC_RE.match(cand)
                and not re.match(r'^\d+/\d+$', cand)
            ):
                model_code = cand

    if not model_code:
        # 3. Check for English/Series model phrase in name (e.g. TEMFLEX 150, COMMANDER 135, GWS 060)
        core_no_brand = _BRAND_STRIP_PREFIX_RE.sub('', core_text).strip()
        m_series = re.search(r'\b([A-Z]{2,}(?:\s+[A-Z0-9\-\+\/]+)+(?:ทอง|เงิน|ดำ|แดง|เหลือง|ขาว|น้ำเงิน|เขียว)?)\b', core_no_brand)
        if m_series:
            cand = _BRAND_STRIP_PREFIX_RE.sub('', m_series.group(1).strip()).strip()
            tokens = [t for t in cand.split() if t.upper() not in UNIT_WORDS and not BARE_SPEC_RE.match(t)]
            if len(tokens) >= 1:
                model_code = ' '.join(tokens)

    if not model_code and keywords:
        # 4. Check keywords for recognized series name (e.g. 'Step Drill HSS')
        for kw in keywords:
            if kw and re.search(r'^[A-Za-z]{2,}(?:\s+[A-Za-z0-9\-\+]+)+$', kw):
                if any(w.lower() in clean_name.lower() for w in kw.split()):
                    model_code = kw.upper()
                    break

    if not model_code and sku:
        # 5. Strip supplier prefix from SKU so multi-hyphen models stay intact (e.g. DC-DSM21-100 -> DSM21-100, PAG1001B -> PAG1001B)
        s_u = sku.strip().upper()
        if s_u.startswith("PARENT_"):
            s_u = s_u[7:]
        s_clean = re.sub(r'^(?:KT-[A-Z]\d{2,4}-|[A-Z]{1,3}\d{2,4}-|DC-|MT-|MK-)', '', s_u)
        s_clean = re.sub(r'_[A-Z0-9]{1,2}$', '', s_clean).strip('-_ ')
        if len(s_clean) >= 3 and ((re.search(r'[A-Z]', s_clean) and re.search(r'[0-9]', s_clean)) or re.fullmatch(r'\d{4}', s_clean)):
            model_code = s_clean

    if not model_code:
        words = norm_name.split()
        s_u = (sku or "").strip().upper()
        if s_u.startswith("PARENT_"):
            s_u = s_u[7:]
        sku_code = re.sub(r'^(?:KT-[A-Z]\d{2,4}-|[A-Z]{1,3}\d{2,4}-|DC-|MT-|MK-)', '', s_u) or (s_u.split('-')[-1] if '-' in s_u else s_u)
        model_code = words[0] if words else sku_code

    # Strip KTW supplier prefix ONLY (3-4 digits like P171-, M011-, KT-J019-; never strip valid model prefixes like A1-100, V2-300!)
    model_code = re.sub(r'^(?:KT-[A-Z]\d{2,4}|[A-Z]{1,3}\d{3,4})[-_]', '', model_code, flags=re.IGNORECASE).strip()

    sub = ""
    # 1. Switch differentiator (e.g. สวิทช์ท้าย, สวิทช์สไลด์) - high priority differentiator!
    if 'สวิทช์ท้าย' in norm_name or ('ท้าย' in norm_name and any(q in norm_name for q in ['สวิ', 'switch'])):
        sub = "สวิทช์ท้าย"
    elif 'สวิทช์สไลด์' in norm_name or ('สไลด์' in norm_name and any(q in norm_name for q in ['สวิ', 'switch'])):
        sub = "สวิทช์สไลด์"
    elif 'สวิทช์ข้าง' in norm_name:
        sub = "สวิทช์ข้าง"
    elif 'สวิทช์ไก' in norm_name or 'ไกปืน' in norm_name:
        sub = "สวิทช์ไกปืน"
    else:
        bar_m = re.search(r'(\d+\s*บาร์)', norm_name)
        watt_m = re.search(r'(\d+\s*(?:วัตต์|W\b))', norm_name, re.IGNORECASE)
        volt_m = re.search(r'(\d+(?:\.\d+)?\s*(?:โวลต์|V\b))', norm_name, re.IGNORECASE)
        inch_m = re.search(r'(\d+(?:/\d+)?\s*(?:นิ้ว|\"))', norm_name)
        mm_m = re.search(r'(\d+(?:[\.\-]\d+)?\s*(?:มม\.?|MM\b))', norm_name, re.IGNORECASE)
        pack_m = re.search(r'(\d+\s*(?:ม้วน|ชิ้น|ดอก|แพ็ค|ชุด))', norm_name)
        
        if bar_m:
            sub = f"แรงดัน {bar_m.group(1)}"
        elif watt_m:
            sub = f"กำลังไฟ {watt_m.group(1)}"
        elif volt_m:
            sub = f"ระบบ {volt_m.group(1)}"
        elif inch_m:
            sub = f"ขนาด {inch_m.group(1)}"
        elif mm_m:
            sub = f"ขนาด {mm_m.group(1)}"
        elif pack_m:
            sub = f"บรรจุ {pack_m.group(1)}"
        elif len(norm_name.split()) > 1:
            words = norm_name.split()
            sub = " ".join(words[1:3]).strip('()[]')
            if len(sub) > 14:
                sub = sub[:12] + "..."
                
    return model_code, sub.strip('()[]')

def clean_warranty(w):
    """Formats official KTW warranty ONLY. Returns '' if KTW has no warranty ('-', 'ไม่มี', empty).
    NEVER fabricates a warranty period."""
    from app.seo_service import normalize_ktw_warranty
    w = normalize_ktw_warranty(w)
    if not w:
        return ""
    if 'motor' in w.lower() or 'มอเตอร์' in w:
        m = re.search(r'(\d+)\s*(?:ปี|year)', w, re.IGNORECASE)
        if m:
            return f"ประกันมอเตอร์ {m.group(1)} ปี"
        m = re.search(r'(\d+)\s*(?:เดือน|month)', w, re.IGNORECASE)
        if m:
            return f"ประกันมอเตอร์ {m.group(1)} เดือน"
        return w[:24]
    m = re.search(r'(\d+)\s*(?:ปี|year)', w, re.IGNORECASE)
    if m:
        return f"ประกันศูนย์ {m.group(1)} ปี"
    m = re.search(r'(\d+)\s*(?:เดือน|month)', w, re.IGNORECASE)
    if m:
        return f"ประกันศูนย์ {m.group(1)} เดือน"
    if len(w) <= 24:
        return w
    return w[:24]

def _clean_spec_label(raw_name):
    """Normalize SAP / KTW feature label into concise, natural Thai for spec cards."""
    s = str(raw_name or "").strip()
    s = re.sub(r'^[\d\.\)\-\•\*▪▫\s]+', '', s).strip()
    # Strip trailing parenthetical units like (ตัน), (ฟุต), (มม.), (เมตร), (กก.), (ลิตร/นาที), (โวลต์)
    s = re.sub(r'\s*\([^)]*(?:มม|ซม|เมตร|นิ้ว|ฟุต|ตัน|กก|กรัม|ลิตร|มล|โวลต์|วัตต์|กิโลวัตต์|แอมป์|รอบ|บาร์|เฟส|องศา|แรงม้า|mm|cm|kg|kw|kv|v|w|a|l|bar|rpm|hp|ton|ล่าง|บน)[^)]*\)', '', s, flags=re.I)
    # Strip trailing single engineering dimension code letters like " H", " B2", " L1" after Thai text
    s = re.sub(r'(?<=[\u0E00-\u0E7F])\s+[A-Z]\d?$', '', s).strip()
    s = s.replace('สูงสูด', 'สูงสุด').replace('เส้นผ่าศูนย์กลาง', 'เส้นผ่านศูนย์กลาง')
    s = re.sub(r'\s+', ' ', s).strip(' :-–—')
    return s


def _clean_spec_value(raw_val):
    """Normalize common unit abbreviations and trim whitespace in spec card values."""
    v = str(raw_val or "").strip()
    # If KTW concatenated two "label: value" pairs on one line, keep only the first clean value
    if ':' in v or '：' in v:
        m_two = re.search(r'\s+[\u0E00-\u0E7F]{2,}\s*[:：]', v)
        if m_two:
            v = v[:m_two.start()].strip()
    v = re.sub(r'\s+', ' ', v)
    v = re.sub(r'\bMM\b\.?', 'มม.', v)
    v = re.sub(r'\bCM\b\.?', 'ซม.', v, flags=re.I)
    v = re.sub(r'\bML\b\.?', 'มล.', v, flags=re.I)
    v = re.sub(r'\bKPA\b', 'kPa', v)
    v = re.sub(r'\bTON\b', 'ตัน', v, flags=re.I)
    v = re.sub(r'\.{2,}', '.', v)
    v = re.sub(r'(\d)\s*x\s*(\d)', r'\1 x \2', v, flags=re.I)
    if v == 'ไม่รวมแบตเตอรี่และแท่นชาร์จ':
        v = 'ไม่รวมแบตและแท่นชาร์จ'
    return v.strip(' ,;-')


_SPEC_NOISE_KEYS = (
    'สารบัญ', 'หมวดหมู่', 'ยี่ห้อ', 'แบรนด์', 'brand', 'manufacturer',
    'รุ่น', 'model', 'รหัส', 'sku', 'บาร์โค้ด', 'barcode', 'สี', 'color',
    'ประเทศ', 'origin', 'บรรจุภัณฑ์', 'packaging', 'อุปกรณ์มาตรฐาน', 'อุปกรณ์เสริม',
    'สัมประสิทธิ', 'ไร้ภาระ', 'no-load', 'กล่อง', 'หมายเลข', 'เงื่อนไข',
    'หมายเหตุ', 'น้ำหนักรวม', 'ประกัน', 'แถม', 'บริการ', 'คำเตือน', 'ข้อควรระวัง',
    'ขนาดกล่อง', 'กว้าง x ยาว x สูง'
)


def _is_noise_spec_key(label):
    lk = str(label or "").strip().lower()
    if not lk or len(lk) < 2 or len(lk) > 32:
        return True
    return any(nk in lk for nk in _SPEC_NOISE_KEYS)


def extract_key_specs(detail):
    specs = {}
    if not detail:
        return specs

    # 1. Layer 1: Universal SAP Classifications Harvester (canonical mapping + generic catch-all for ALL KTW categories)
    classifs = detail.get('classifications', []) or []
    dim_l, dim_w, dim_h = None, None, None
    for c in classifs:
        for f in c.get('features', []):
            name = (f.get('name') or f.get('description') or '').strip()
            code = f.get('code', '') or ''
            vals = f.get('featureValues', []) or []
            val_str = _clean_spec_value(', '.join([str(v.get('value', '')).strip() for v in vals if v.get('value')]))
            if not name or not val_str or val_str in ('-', 'N/A', 'n/a', 'None'):
                continue
            if 'current_range' in code or 'กระแสไฟเชื่อม' in name:
                specs['กระแสไฟเชื่อม'] = val_str
            elif 'wire_size' in code or 'ขนาดลวด' in name:
                specs['ขนาดลวดเชื่อม'] = val_str
            elif 'no-load' in code or 'ไร้ภาระ' in name:
                pass  # Skip no-load voltage from replacing operating voltage
            elif 'กำลังมอเตอร์' in name or 'motor_power' in code:
                specs['กำลังมอเตอร์'] = val_str
            elif 'แรงดันไฟในการเชื่อม' in name:
                specs['แรงดันไฟเชื่อม'] = val_str
            elif 'voltage' in code or 'แรงดันไฟ' in name:
                if 'แรงดันไฟฟ้า' not in specs or '220' in val_str:
                    specs['แรงดันไฟฟ้า'] = val_str
            elif 'กำลังไฟ' in name or 'power_phase' in code or 'continuous_rating' in code:
                if 'เฟส' not in name:
                    specs['กำลังไฟฟ้า'] = val_str
            elif 'ความเร็วรอบ' in name or 'no_load_speed' in code:
                specs['ความเร็วรอบ'] = val_str
            elif 'เส้นผ่านศูนย์กลาง' in name or 'grinding_diameter' in code:
                specs['ขนาดใบตัด/เจียร์'] = val_str
            elif 'น้ำหนัก' in name or 'weight' in code:
                if 'กล่อง' not in name and 'รวม' not in name:
                    specs['น้ำหนักตัวเครื่อง'] = val_str
            elif 'ขนาดแกน' in name or 'spindle' in code:
                specs['ขนาดแกนเกลียว'] = val_str
            elif 'สายไฟ' in name or 'cord' in code:
                specs['ความยาวสายไฟ'] = val_str
            elif ('แรงดัน' in name or 'pressure' in code) and 'ไฟ' not in name and 'สาย' not in name:
                specs['แรงดันสูงสุด'] = val_str
            elif 'อัตราการไหล' in name or 'ปริมาณน้ำ' in name or 'flow_rate' in code:
                specs['อัตราการไหลของน้ำ'] = val_str
            elif 'ความสามารถในการเจาะ' in name:
                if 'คอนกรีต' in name:
                    specs['เจาะคอนกรีตสูงสุด'] = val_str
                elif 'เหล็ก' in name:
                    specs['เจาะเหล็กสูงสุด'] = val_str
                elif 'ไม้' in name:
                    specs['เจาะไม้สูงสุด'] = val_str
                elif 'อิฐ' in name or 'ปูน' in name:
                    specs['เจาะอิฐสูงสุด'] = val_str
                else:
                    specs['ขนาดการเจาะ'] = val_str
            elif 'step_drill' in code or 'เจาะคว้าน' in name:
                specs['ขนาดการเจาะ'] = val_str
            elif 'grade' in code or 'เกรด' in name:
                specs['เกรดวัสดุ'] = val_str
            elif 'applications_drill' in code or 'วัสดุที่เจาะ' in name:
                specs['วัสดุที่เจาะได้'] = val_str
            elif 'overall_length' in code or 'ความยาวรวม' in name:
                specs['ความยาวรวม'] = val_str
            elif 'torque' in code or 'แรงบิด' in name:
                specs['แรงบิดสูงสุด'] = val_str
            elif 'การป้องกัน' in name or 'ip code' in name.lower() or 'ip_code' in code.lower():
                specs['มาตรฐานป้องกัน (IP)'] = val_str
            elif 'ประสิทธิภาพ' in name and '%' in val_str:
                specs['ประสิทธิภาพ'] = val_str
            elif 'ฉนวน' in name:
                specs['ระดับฉนวน'] = f"Class {val_str}" if len(val_str.strip()) <= 2 else val_str
            elif 'ความถี่' in name:
                specs['ความถี่ไฟฟ้า'] = val_str
            elif 'ความยาว' in name and not any(w in name for w in ['สาย', 'เพลา', 'บาร์', 'รวม', 'บันได']):
                m_num = re.search(r'([\d\.]+)', val_str)
                if m_num: dim_l = m_num.group(1)
            elif 'ความกว้าง' in name and 'บันได' not in name and 'หน้า' not in name:
                m_num = re.search(r'([\d\.]+)', val_str)
                if m_num: dim_w = m_num.group(1)
            elif 'ความสูง' in name and not any(w in name for w in ['บันได', 'ต่ำสุด', 'มากสุด', 'สูงสุด', 'ยก']):
                m_num = re.search(r'([\d\.]+)', val_str)
                if m_num: dim_h = m_num.group(1)
            else:
                # Universal catch-all: harvest ANY real category-specific SAP spec (ladders, jacks, pumps, compressors, saws, etc.)
                clean_lbl = _clean_spec_label(name)
                if (
                    clean_lbl
                    and not _is_noise_spec_key(clean_lbl)
                    and clean_lbl not in specs
                    and len(val_str) <= 46
                    and not re.match(r'^1\s*(?:ชิ้น|อัน|เครื่อง|ชุด)$', val_str)
                ):
                    specs[clean_lbl] = val_str
    if dim_l and dim_w and dim_h and 'ขนาดตัวเครื่อง' not in specs:
        specs['ขนาดตัวเครื่อง'] = f"{dim_l} x {dim_w} x {dim_h} มม."

    # 2. Layer 2: KTW Summary & Title Extraction (universal technical units across all tool families)
    summary_text = f"{detail.get('summary', '') or ''} {detail.get('name', '') or ''}".strip()
    desc = detail.get('description', '') or ''
    clean_desc = re.sub(r'<br\s*/?>', '\n', desc, flags=re.IGNORECASE)
    clean_desc = re.sub(r'</p>', '\n', clean_desc, flags=re.IGNORECASE)
    clean_desc = re.sub(r'<[^>]+>', '', clean_desc)
    prod_full_name = detail.get('name', '') or ''
    full_text = (prod_full_name + ' ' + summary_text + ' ' + clean_desc).replace('สวิทซ์', 'สวิทช์').replace('สวิตซ์', 'สวิทช์').replace('สวิตช์', 'สวิทช์')
    full_lower = full_text.lower()

    is_tape_or_consumable = any(k in full_lower for k in ['เทป', 'temflex', 'scotch', 'กาว', 'สายรัด', 'น้ำยา', 'ซิลิโคน', 'ถุงมือ', 'หน้ากาก', 'แว่นตา', 'ใบมีด'])
    is_cordless = any(k in full_lower for k in ['ไร้สาย', 'แบตเตอรี่', 'ไม่แบต', 'ไม่รวมแบต', 'vmax', 'cordless']) or bool(re.search(r'\b(?:12|14\.4|18|20|36|40|80)\s*v(?:max)?\b', prod_full_name + ' ' + summary_text, re.I))
    is_engine = any(k in full_lower for k in ['จังหวะ', 'เบนซิน', 'ดีเซล', 'เครื่องยนต์', 'แรงม้า', 'ตัดหญ้า', 'เลื่อยโซ่ยนต์', 'เครื่องปั่นไฟ'])

    if summary_text:
        if 'กระแสไฟเชื่อม' not in specs:
            m_cur = re.search(r'(?:กระแสไฟเชื่อม|กระแสเชื่อม|กระแสไฟ)\s*[:：]?\s*([0-9\-\.\s]+(?:\s*แอมป์|A\b))', summary_text, re.IGNORECASE)
            if m_cur:
                specs['กระแสไฟเชื่อม'] = m_cur.group(1).strip()
        if 'ขนาดลวดเชื่อม' not in specs:
            m_wire = re.search(r'ขนาดลวด(?:ที่ใช้)?\s*[:：]?\s*([0-9\-\.\s]+(?:\s*มม\.|mm\b))', summary_text, re.IGNORECASE)
            if m_wire:
                specs['ขนาดลวดเชื่อม'] = m_wire.group(1).strip()
        if 'กำลังไฟฟ้าเข้า' not in specs:
            m_kva = re.search(r'กำลังไฟ(?:ฟ้า)?เข้า?\s*[:：]?\s*([0-9\-\.\s]+(?:KVA|kVA|kva|วัตต์|W\b))', summary_text, re.IGNORECASE)
            if m_kva:
                specs['กำลังไฟฟ้าเข้า'] = m_kva.group(1).strip()
        if 'ระบบการทำงาน' not in specs:
            m_sys = re.search(r'ระบบ\s*[:：]?\s*(IGBT[a-zA-Z0-9\+\s]*|Inverter[a-zA-Z0-9\+\s]*|MMA\b|MIG\b|TIG\b)', summary_text, re.IGNORECASE)
            if m_sys:
                specs['ระบบการทำงาน'] = f"ระบบ {m_sys.group(1).strip()}"
        if 'กำลังมอเตอร์' not in specs and 'กำลังไฟฟ้า' not in specs:
            m_wat = re.search(r'([0-9,]+(?:\.\d+)?)\s*(?:วัตต์|W\b)', summary_text)
            if m_wat:
                specs['กำลังมอเตอร์'] = f"{m_wat.group(1)} วัตต์"
            else:
                m_kw = re.search(r'([0-9,]+(?:\.\d+)?)\s*(?:กิโลวัตต์|KW\b|kW\b)', summary_text)
                if m_kw:
                    specs['กำลังไฟฟ้า'] = f"{m_kw.group(1)} กิโลวัตต์"
        if 'แรงดันไฟฟ้า' not in specs and 'แรงดันแบตเตอรี่' not in specs:
            m_vol = re.search(r'แรงดันไฟ(?:ฟ้า)?\s*[:：]?\s*([0-9\-\.\s]+(?:\s*โวลต์|V\b))', summary_text, re.IGNORECASE)
            if m_vol:
                specs['แรงดันแบตเตอรี่' if is_cordless else 'แรงดันไฟฟ้า'] = m_vol.group(1).strip()
            elif is_cordless:
                m_bv = re.search(r'(\d+(?:\.\d+)?)\s*(?:โวลต์|V(?:MAX|max)?\b)', summary_text)
                if m_bv:
                    specs['แรงดันแบตเตอรี่'] = f"{m_bv.group(1)} โวลต์"
        if 'อัตราการไหลของน้ำ' not in specs:
            m_flw = re.search(r'(?:ปริมาณน้ำ|อัตราการไหล(?:ของน้ำ)?)\s*[:：]?\s*([0-9\-\.\s]+(?:\s*ลิตร\/นาที|L\/min))', summary_text, re.IGNORECASE)
            if m_flw:
                specs['อัตราการไหลของน้ำ'] = m_flw.group(1).strip()
        if 'ระยะส่งสูงสุด' not in specs:
            m_hd = re.search(r'(?:ส่งสูง(?:สุด)?|ระยะส่งสูงสุด)\s*[:：]?\s*([0-9\-\.\s]+(?:\s*ม\.|เมตร))', summary_text, re.IGNORECASE)
            if m_hd:
                specs['ระยะส่งสูงสุด'] = m_hd.group(1).strip()
        if 'ขนาดท่อส่ง' not in specs and 'ขนาดท่อออก' not in specs:
            m_pip = re.search(r'ขนาดท่อ(?:ที่ใช้ได้|ส่งออก|ออก)?\s*[:：]?\s*([^,\(\)\n]+?(?:นิ้ว|หุน|มม\.))', summary_text, re.IGNORECASE)
            if m_pip:
                specs['ขนาดท่อส่ง'] = m_pip.group(1).strip()
        if 'ขนาดการเจาะ' not in specs and not any(k.startswith('เจาะ') for k in specs):
            m_drl = re.search(r'ขนาด\s*([0-9\-\.\s]+\s*มม\.)', summary_text)
            if m_drl:
                specs['ขนาดการเจาะ'] = m_drl.group(1).strip()
        if 'ขนาดแกนเกลียว' not in specs:
            m_shk = re.search(r'แกน\s*([0-9\-\.\s]+\s*มม\.)', summary_text)
            if m_shk:
                specs['ขนาดแกนเกลียว'] = m_shk.group(1).strip()
        if 'แรงบิดสูงสุด' not in specs:
            m_tor = re.search(r'แรงบิด(?:สูงสุด)?\s*[:：]?\s*([0-9\-\.\s]+(?:\s*นิวตันเมตร|N\.m|Nm\b))', summary_text, re.IGNORECASE)
            if m_tor:
                specs['แรงบิดสูงสุด'] = m_tor.group(1).strip()
        if 'ความเร็วรอบ' not in specs:
            m_rpm = re.search(r'ความเร็วรอบ(?:ตัวเปล่า)?\s*[:：]?\s*([0-9,]+(?:\s*-\s*[0-9,]+)?\s*(?:รอบ\/นาที|รอบต่อนาที|RPM|rpm\b))', summary_text, re.IGNORECASE)
            if m_rpm:
                specs['ความเร็วรอบ'] = m_rpm.group(1).strip()
        if 'แรงดันลมสูงสุด' not in specs:
            m_airp = re.search(r'แรงดันลม(?:สูงสุด)?\s*[:：]?\s*([0-9\-\.\s]+(?:kPa|KPA|บาร์|PSI|bar))', summary_text, re.IGNORECASE)
            if m_airp:
                specs['แรงดันลมสูงสุด'] = _clean_spec_value(m_airp.group(1).strip())
        if 'กำลังเครื่องยนต์' not in specs and 'ประสิทธิภาพเครื่องยนต์' not in specs:
            m_hp = re.search(r'(\d+(?:\.\d+)?)\s*(?:แรงม้า|HP\b)', summary_text, re.IGNORECASE)
            if m_hp:
                specs['กำลังเครื่องยนต์'] = f"{m_hp.group(1)} แรงม้า"
        if 'ความจุถัง' not in specs and not any('ถัง' in k for k in specs):
            m_tank = re.search(r'(?:ถัง(?:จุ|บรรจุ|ลม|น้ำมัน|เชื้อเพลิง|เก็บฝุ่น)?|น้ำ-แห้ง[^\d]{0,16})\s*(\d+(?:\.\d+)?)\s*(?:ลิตร|L\b)', summary_text)
            if m_tank:
                specs['ความจุถัง'] = f"{m_tank.group(1)} ลิตร"
        if 'มุมการตัด' not in specs:
            m_ang = re.search(r'มุม(?:การ)?ตัด\s*[:：]?\s*([0-9\-\–\s]+(?:องศา|°))', summary_text)
            if m_ang:
                specs['มุมการตัด'] = m_ang.group(1).strip()

    # 3. Layer 2B: Description Structured Bullet Parser (Colon `k : v` + Colon-less `• Label NumberUnit` + Warning-Stop Guard)
    _STOP_SECTIONS = ('คำเตือน', 'ข้อควรระวัง', 'การบำรุงรักษา', 'การเก็บรักษา', 'เงื่อนไขการรับประกัน', 'อุปกรณ์มาตรฐาน', 'อุปกรณ์ในกล่อง', 'สินค้าในกล่อง')
    _COLONLESS_UNIT_RE = re.compile(
        r'^([\u0E00-\u0E7FA-Za-z][\u0E00-\u0E7FA-Za-z\s/\-]{1,24}?)\s+'
        r'([±~]?\d[\d,\.\-\/xX×\s]*\s*(?:วัตต์|กิโลวัตต์|แรงม้า|แอมป์|โวลต์|บาร์|ลิตร\/นาที|ลิตร\/ชม\.|ลิตร|มล\.|มม\.|ซม\.|เมตร|ม\.|นิ้ว|ฟุต|ตัน|กก\.|กรัม|รอบ\/นาที|จังหวะ|ทาง|องศา|ขั้น|ระบบ|โหมด|กิโลปาสคาล|kPa|KPA|kW|KW|kVA|KVA|HP|CC|cc|ml|ML|cm\.?|mm\.?|RPM|rpm|V\b|W\b|A\b|L\b|Bar|PSI))',
        re.IGNORECASE
    )
    _COLONLESS_BAD_PREFIX = ('ใช้', 'สามารถ', 'เหมาะ', 'ควร', 'ห้าม', 'มี', 'ให้', 'รับประกัน', 'สินค้า', 'รุ่น', 'ยี่ห้อ', 'เครื่อง', 'ผลิตจาก', 'ช่วย', 'ไม่', 'พร้อม', 'น้ำหนัก', 'และ', 'หรือ', 'เพื่อ', 'สำหรับ', 'ตัวเครื่อง')

    in_warning_section = False
    for raw_line in clean_desc.split('\n'):
        line = raw_line.strip().lstrip('•').lstrip('-').lstrip('*').lstrip('▪').strip()
        if not line:
            continue
        if any(line.startswith(sh) and len(line) <= 32 for sh in _STOP_SECTIONS):
            in_warning_section = True
            continue
        if in_warning_section:
            continue

        if ':' in line or '：' in line:
            parts = re.split(r'[:：]', line, maxsplit=1)
            k = _clean_spec_label(parts[0])
            v = _clean_spec_value(parts[1])
            if k and v and len(k) < 30 and len(v) < 50:
                # Capture generic catalog bullet points from source (excluding noise metadata)
                if k not in specs and not _is_noise_spec_key(k) and not re.match(r'^1\s*(?:ชิ้น|อัน|เครื่อง|ชุด)$', v):
                    specs[k] = v
                # Hose length (pressure washers only, NOT power cords)
                if ('สายฉีด' in k or 'สายอัดฉีด' in k or 'hose' in k.lower()) and 'ความยาวสายฉีด' not in specs:
                    m_v = re.search(r'(\d+(?:\.\d+)?)\s*(?:ม\.|เมตร|m\b)', v, re.IGNORECASE)
                    m_k = re.search(r'(\d+(?:\.\d+)?)\s*(?:ม\.|เมตร|m\b)', k, re.IGNORECASE)
                    if m_v:
                        specs['ความยาวสายฉีด'] = f"{m_v.group(1)} เมตร"
                    elif m_k:
                        specs['ความยาวสายฉีด'] = f"{m_k.group(1)} เมตร"
                    elif not any(q in v for q in ['ชิ้น', 'อัน', 'เส้น', 'ชุด', 'กล่อง']):
                        specs['ความยาวสายฉีด'] = v
                elif ('สายไฟ' in k or 'cord' in k.lower()) and 'ความยาวสายไฟ' not in specs:
                    m_v = re.search(r'(\d+(?:\.\d+)?)\s*(?:ม\.|เมตร|m\b)', v, re.IGNORECASE)
                    if m_v:
                        specs['ความยาวสายไฟ'] = f"{m_v.group(1)} เมตร"
                    else:
                        specs['ความยาวสายไฟ'] = v
                elif 'กำลังมอเตอร์' in k and 'กำลังมอเตอร์' not in specs:
                    specs['กำลังมอเตอร์'] = v
                elif ('ประเภทมอเตอร์' in k or 'ชนิดมอเตอร์' in k) and 'ประเภทมอเตอร์' not in specs:
                    specs['ประเภทมอเตอร์'] = v
                elif 'กำลังไฟ' in k and 'กำลังไฟฟ้า' not in specs and 'กำลังไฟสูงสุด' not in specs:
                    specs['กำลังไฟฟ้า'] = v
                elif ('แรงดัน' in k or 'pressure' in k.lower()) and 'สาย' not in k and 'ไฟ' not in k and 'ลม' not in k and 'แรงดันสูงสุด' not in specs:
                    specs['แรงดันสูงสุด'] = v
                elif ('ปริมาณน้ำ' in k or 'อัตราการไหล' in k or 'อัตราการฉีด' in k) and 'อัตราการไหลของน้ำ' not in specs:
                    specs['อัตราการไหลของน้ำ'] = v
                elif 'น้ำหนัก' in k and 'น้ำหนักตัวเครื่อง' not in specs and 'กล่อง' not in k:
                    specs['น้ำหนักตัวเครื่อง'] = v
                elif 'ความเร็วรอบ' in k and 'ความเร็วรอบ' not in specs:
                    specs['ความเร็วรอบ'] = v
        elif len(line) <= 58:
            # Universal colon-less technical bullet parser (e.g. "• แรงลม 9 ลิตร/นาที", "• ทางลมออก 4 ทาง", "• กำลังไฟสูงสุด 6.5 กิโลวัตต์")
            m_cl = _COLONLESS_UNIT_RE.match(line)
            if m_cl:
                ck = _clean_spec_label(m_cl.group(1))
                cv = _clean_spec_value(m_cl.group(2))
                if (
                    ck and cv
                    and not _is_noise_spec_key(ck)
                    and not any(ck.startswith(bp) for bp in _COLONLESS_BAD_PREFIX)
                    and len(ck) <= 24 and len(cv) <= 36
                    and ck not in specs
                ):
                    specs[ck] = cv
            elif re.search(r'สูบเดี่ยว\s*[24]\s*จังหวะ', line) and 'ระบบเครื่องยนต์' not in specs:
                m_eng = re.search(r'(สูบเดี่ยว\s*[24]\s*จังหวะ)', line)
                if m_eng:
                    specs['ระบบเครื่องยนต์'] = m_eng.group(1)

        # Free-text checks in line
        if 'Auto Stop' in line and 'ระบบตัดการทำงาน' not in specs:
            specs['ระบบตัดการทำงาน'] = 'ระบบ Auto Stop'
        if ('เหนี่ยวนำ' in line or 'Induction' in line) and 'ประเภทมอเตอร์' not in specs:
            specs['ประเภทมอเตอร์'] = 'มอเตอร์เหนี่ยวนำ'
        elif ('แปรงถ่าน' in line or 'Universal' in line) and 'ประเภทมอเตอร์' not in specs:
            specs['ประเภทมอเตอร์'] = 'มอเตอร์แปรงถ่าน'
        if 'ระบายความร้อนด้วยอากาศ' in line and 'ระบบระบายความร้อน' not in specs:
            specs['ระบบระบายความร้อน'] = 'ระบายความร้อนด้วยอากาศ'
        elif 'ระบายความร้อนด้วยน้ำ' in line and 'ระบบระบายความร้อน' not in specs:
            specs['ระบบระบายความร้อน'] = 'ระบายความร้อนด้วยน้ำ'

        # Free-text hose check if still missing
        if 'ความยาวสายฉีด' not in specs and ('สายอัดฉีด' in line or ('สายฉีด' in line and 'สายไฟ' not in line)):
            m_line = re.search(r'ยาว(?:ถึง)?\s*(\d+(?:\.\d+)?)\s*(?:ม\.|เมตร|m\b)', line, re.IGNORECASE)
            if m_line:
                specs['ความยาวสายฉีด'] = f"{m_line.group(1)} เมตร"

    # Universal Engine / Cordless / Saw extras when still missing
    if is_engine:
        if 'ระบบสตาร์ท' not in specs:
            if 'สตาร์ทไฟฟ้า' in full_text or 'กุญแจสตาร์ท' in full_text:
                specs['ระบบสตาร์ท'] = 'สตาร์ทไฟฟ้า'
            elif 'สตาร์ทมือดึง' in full_text or 'ลานดึง' in full_text:
                specs['ระบบสตาร์ท'] = 'สตาร์ทมือดึง (ลานดึง)'
        if 'ระบบเครื่องยนต์' not in specs and 'ประเภทเครื่องยนต์' not in specs:
            m_st = re.search(r'([24]\s*จังหวะ)', full_text)
            if m_st:
                specs['ระบบเครื่องยนต์'] = f"เครื่องยนต์ {m_st.group(1)}"
        if 'ความจุกระบอกสูบ' not in specs:
            m_cc = re.search(r'(\d+(?:\.\d+)?)\s*(?:ซีซี|CC\b|cc\b)', full_text)
            if m_cc:
                specs['ความจุกระบอกสูบ'] = f"{m_cc.group(1)} ซีซี"

    if is_cordless and 'ชุดอุปกรณ์' not in specs and 'แบตเตอรี่และแท่นชาร์จ' not in specs:
        if any(k in full_text for k in ['ไม่รวมแบต', 'ไม่แบต', 'ตัวเปล่า']):
            specs['ชุดอุปกรณ์'] = 'ตัวเครื่องเปล่า (ไม่รวมแบต)'

    # Fallback: if 'กำลังมอเตอร์' is in specs but 'กำลังไฟฟ้า' missing and vice-versa
    if 'กำลังมอเตอร์' not in specs and 'กำลังไฟฟ้า' in specs and 'วัตต์' in specs['กำลังไฟฟ้า'] and 'กิโลวัตต์' not in specs['กำลังไฟฟ้า']:
        specs['กำลังมอเตอร์'] = specs['กำลังไฟฟ้า']
        del specs['กำลังไฟฟ้า']

    # 3. Fallback from conversionUnits if weight missing (ONLY for tools / machines, NEVER for tape/consumables)
    if not is_tape_or_consumable and 'น้ำหนักตัวเครื่อง' not in specs:
        units = detail.get('conversionUnits', [])
        if units:
            u0 = units[0]
            gross_w = u0.get('conversionGross', 0)
            net_w = u0.get('netWeight', 0)
            if gross_w:
                specs['น้ำหนักตัวเครื่อง'] = f"{gross_w:.2f} กก."
            elif net_w:
                specs['น้ำหนักตัวเครื่อง'] = f"{round(net_w / 1000.0, 2)} กก."
                
    # 4. Standardize and Balance Specs
    # 4.1 Normalize Pressure (Bar + PSI across all models)
    if 'แรงดันสูงสุด' in specs:
        p_str = specs['แรงดันสูงสุด']
        m_bar = re.search(r'(\d+)\s*บาร์', p_str)
        if m_bar:
            bar_val = int(m_bar.group(1))
            psi_val = round(bar_val * 14.5038)
            specs['แรงดันสูงสุด'] = f"{bar_val} บาร์ ({psi_val:,} PSI)"

    # Switch type extraction (preserve full_text including summary_text!)
    if 'ตำแหน่งสวิตช์' not in specs:
        if 'สวิทช์ท้าย' in full_text:
            specs['ตำแหน่งสวิตช์'] = 'สวิตช์ท้าย (เปิด-ปิดท้ายเครื่อง)'
        elif 'สวิทช์สไลด์' in full_text:
            specs['ตำแหน่งสวิตช์'] = 'สวิตช์สไลด์ (เปิด-ปิดด้านบน)'
        elif 'สวิทช์ข้าง' in full_text:
            specs['ตำแหน่งสวิตช์'] = 'สวิตช์ข้าง (เปิด-ปิดด้านข้าง)'
        elif 'สวิทช์ไก' in full_text:
            specs['ตำแหน่งสวิตช์'] = 'สวิตช์ไกปืน'

    # Auto Stop ONLY for actual pressure washer machines (NOT hoses/guns/nozzles) AND only when confirmed in KTW specs/desc
    pw_name_lower = prod_full_name.lower()
    is_pw_accessory = any(k in pw_name_lower for k in ('สายฉีด', 'สายอัดฉีด', 'ปืนฉีด', 'หัวฉีด', 'ข้อต่อ', 'กระบอกโฟม', 'ด้ามปืน', 'ก้านฉีด'))
    is_pressure_washer = ('เครื่องฉีดน้ำ' in prod_full_name or 'ปั๊มอัดฉีด' in prod_full_name) and not is_pw_accessory
    if is_pressure_washer and any(k in full_lower for k in ('auto stop', 'ออโต้สต๊อป', 'ออโต้สตอป', 'หยุดทำงานอัตโนมัติ', 'ตัดการทำงานอัตโนมัติ')):
        specs['ระบบตัดการทำงาน'] = 'ระบบ Auto Stop'

    # Welding machines: extract wire size, welding modes, and built-in functions from description
    is_welder = any(k in full_text.lower() for k in ['เครื่องเชื่อม', 'ตู้เชื่อม', 'welding']) and 'คีม' not in full_text.lower()
    if is_welder:
        if 'ขนาดลวดเชื่อม' not in specs:
            m_rod = re.search(r'ลวดเชื่อม[^\d\n]{0,35}(\d+(?:\.\d+)?\s*[-–]\s*\d+(?:\.\d+)?)\s*(?:มม\.?|มิลลิเมตร|mm\b)', full_text, re.IGNORECASE)
            if m_rod:
                specs['ขนาดลวดเชื่อม'] = f"{re.sub(r'\s+', ' ', m_rod.group(1).strip())} มม."
        if 'ระบบการเชื่อม' not in specs:
            modes = []
            if re.search(r'\bMMA\b', full_text, re.I): modes.append('MMA')
            if re.search(r'Lift\s*TIG', full_text, re.I): modes.append('Lift TIG')
            elif re.search(r'\bTIG\b', full_text, re.I): modes.append('TIG')
            if re.search(r'\bMIG\b', full_text, re.I): modes.append('MIG')
            if re.search(r'\bVRD\b', full_text, re.I): modes.append('VRD')
            if modes:
                if len(modes) == 1:
                    extra_f = []
                    if re.search(r'Hot\s*Start', full_text, re.I): extra_f.append('Hot Start')
                    if re.search(r'Arc\s*Force', full_text, re.I): extra_f.append('Arc Force')
                    if re.search(r'Digital|ดิจิตอล', full_text, re.I): extra_f.append('จอดิจิตอล')
                    specs['ระบบการเชื่อม'] = ' / '.join(modes + extra_f[:2]) if extra_f else modes[0]
                else:
                    specs['ระบบการเชื่อม'] = ' / '.join(modes[:3])
        if 'ฟังก์ชันเสริม' not in specs:
            funcs = []
            if re.search(r'Hot\s*Start', full_text, re.I): funcs.append('Hot Start')
            if re.search(r'Arc\s*Force', full_text, re.I): funcs.append('Arc Force')
            if re.search(r'Anti[\s-]*Stick', full_text, re.I): funcs.append('Anti-Stick')
            if re.search(r'Digital|ดิจิตอล', full_text, re.I): funcs.append('จอดิจิตอล')
            if funcs:
                specs['ฟังก์ชันเสริม'] = ', '.join(funcs[:3])
        from app.seo_service import extract_warranty_from_detail
        ktw_war = extract_warranty_from_detail(detail)
        if ktw_war and 'การรับประกัน' not in specs:
            specs['การรับประกัน'] = ktw_war if ktw_war.startswith(('ประกัน', 'รับประกัน')) else f"ประกันศูนย์ {ktw_war}"

    # Hand tools (คีม, คีมล็อค, ประแจ, ลูกบล็อก) — match product name ONLY (not included hex-wrench accessories!)
    if any(k in prod_full_name for k in ['คีม', 'คีมล็อค', 'ประแจ', 'ลูกบล็อก']):
        m_inch = re.search(r'(\d+[\d.]*)\s*(?:นิ้ว|")', full_text)
        if m_inch and 'ขนาดความยาว' not in specs and 'ขนาด' not in specs:
            try:
                inch_v = float(m_inch.group(1))
                mm_v = round(inch_v * 25.4)
                specs['ขนาดความยาว'] = f"{inch_v:g} นิ้ว ({mm_v} มม.)"
            except Exception:
                pass
        if 'ปากตรง' in full_text and 'ลักษณะปากจับ' not in specs:
            specs['ลักษณะปากจับ'] = 'ปากตรง ยึดจับแน่น'
        elif 'ปากโค้ง' in full_text and 'ลักษณะปากจับ' not in specs:
            specs['ลักษณะปากจับ'] = 'ปากโค้ง ล็อคแน่น'
        elif 'ปากแหลม' in full_text and 'ลักษณะปากจับ' not in specs:
            specs['ลักษณะปากจับ'] = 'ปากแหลม เข้าที่แคบง่าย'
        if 'คีมล็อค' in full_text and 'ระบบล็อค' not in specs:
            specs['ระบบล็อค'] = 'ล็อคแรงบีบสูง ปรับขนาดได้'
        if 'เหมาะสำหรับงาน' not in specs:
            uses = []
            if 'โลหะ' in full_text: uses.append('งานโลหะ')
            if 'น๊อต' in full_text or 'น็อต' in full_text: uses.append('จับหัวน็อต')
            if 'เชื่อม' in full_text: uses.append('งานเชื่อม')
            if 'ท่อ' in full_text: uses.append('จับท่อ')
            if uses:
                specs['เหมาะสำหรับงาน'] = ' / '.join(uses[:3])

    # Tape and Consumable specifications (do NOT overwrite wider is_tape_or_consumable flag from line 2611!)
    is_tape_item = any(k in full_lower for k in ['เทป', 'temflex', 'scotch', 'กาว', 'สายรัด', 'น้ำยา', 'ซิลิโคน'])
    if is_tape_item:
        dim_m = re.search(r'กว้าง\s*(\d+[\d.]*)\s*มม\.?\s*ยาว\s*(\d+[\d.]*)\s*ม\.?(?:\s*หนา\s*(\d+[\d.]*)\s*มม\.?)?', clean_desc)
        if dim_m:
            specs['ขนาดหน้ากว้าง'] = f"{dim_m.group(1)} มม. x {dim_m.group(2)} ม."
            if dim_m.group(3):
                specs['ความหนาเนื้อเทป'] = f"{dim_m.group(3)} มม."
        
        volt_m = re.search(r'ทนแรงดันไฟฟ้า(?:ได้)?\s*(\d+[\d.]*)\s*(?:โวลต์|V)', clean_desc, re.IGNORECASE)
        if volt_m:
            specs['ทนแรงดันไฟฟ้า'] = f"{volt_m.group(1)} โวลต์"
            
        temp_m = re.search(r'ทนอุณหภูมิ(?:สูงสุด)?\s*(\d+[\d.]*)\s*°?\s*C', clean_desc, re.IGNORECASE)
        if temp_m:
            specs['ทนอุณหภูมิสูงสุด'] = f"{temp_m.group(1)} °C"
            
        if 'Flame Retardant' in clean_desc or 'ไม่เป็นเชื้อไฟ' in clean_desc or 'ไม่ลามไฟ' in clean_desc:
            specs['คุณสมบัติพิเศษ'] = 'ไม่ลามไฟ (Flame Retardant)'
            
        if 'แพ็ค' in (detail.get('name') or '') or 'แถม' in clean_desc:
            pack_cnt = re.search(r'(\d+)\s*(?:ม้วน|ชิ้น|แพ็ค)', (detail.get('name') or '') + ' ' + clean_desc)
            if pack_cnt:
                specs['จำนวนบรรจุ'] = f"แพ็ค {pack_cnt.group(1)} ชิ้น" if 'ชิ้น' in pack_cnt.group(0) else f"แพ็ค {pack_cnt.group(1)} ม้วน"

    # Fill 220V power supply ONLY for corded AC power tools / pressure washers (NEVER consumables, cordless, or engine tools!)
    if not is_tape_or_consumable and not is_cordless and not is_engine:
        if 'กำลังไฟฟ้า' not in specs and 'แรงดันไฟฟ้า' not in specs and ('วัตต์' in clean_desc or 'กำลังมอเตอร์' in specs or is_pressure_washer):
            specs['กำลังไฟฟ้า'] = '220 โวลต์ / 1 เฟส'

    # Motor type for pressure washers ONLY when explicitly stated in KTW specs/description (never guess!)
    if is_pressure_washer and 'ประเภทมอเตอร์' not in specs:
        if any(k in full_lower for k in ('induction', 'เหนี่ยวนำ', 'อินดักชั่น', 'ไร้แปรงถ่าน', 'brushless')):
            specs['ประเภทมอเตอร์'] = 'มอเตอร์เหนี่ยวนำ'
        elif any(k in full_lower for k in ('carbon brush', 'แปรงถ่าน', 'universal')):
            specs['ประเภทมอเตอร์'] = 'มอเตอร์แปรงถ่าน'

    # Deduplicate similar spec keys
    if 'ความเร็วรอบ' in specs and 'ความเร็วรอบตัวเปล่า' in specs:
        del specs['ความเร็วรอบตัวเปล่า']
    if 'ความเร็วรอบ' in specs and 'ความเร็วหมุนเปล่า' in specs:
        del specs['ความเร็วหมุนเปล่า']

    # Power deduplication: keep only one single watt/kW power key
    power_keys = [
        k for k in list(specs.keys())
        if any(w in k for w in ['กำลังมอเตอร์', 'กำลังไฟฟ้าที่ใช้', 'กำลังไฟฟ้า', 'กำลังไฟสูงสุด', 'กำลังวัตต์', 'กำลังไฟ'])
        and 'เข้า' not in k
        and (any(u in str(specs[k]) for u in ['วัตต์', 'กิโลวัตต์', 'kW', 'KW']) or bool(re.search(r'\d+\s*w\b', str(specs[k]), re.I)))
    ]
    if len(power_keys) > 1:
        best_p_key = 'กำลังมอเตอร์' if 'กำลังมอเตอร์' in power_keys else ('กำลังไฟสูงสุด' if 'กำลังไฟสูงสุด' in power_keys else power_keys[0])
        best_p_val = specs[best_p_key]
        for pk in power_keys:
            del specs[pk]
        specs[best_p_key] = best_p_val

    # Pressure deduplication: keep only 'แรงดันสูงสุด' with Bar + PSI
    if 'แรงดันสูงสุด' in specs and 'แรงดัน' in specs:
        del specs['แรงดัน']

    # Water flow deduplication: keep only one flow rate
    if 'อัตราการไหลของน้ำ' in specs and 'ปริมาณน้ำ' in specs:
        del specs['ปริมาณน้ำ']
    elif 'ปริมาณน้ำสูงสุด' in specs and 'ปริมาณน้ำ' in specs:
        del specs['ปริมาณน้ำ']

    # Hose and cord deduplication:
    if 'ความยาวสายฉีด' in specs:
        for hk in list(specs.keys()):
            if hk != 'ความยาวสายฉีด' and ('สายอัดฉีด' in hk or 'สายฉีด' in hk):
                del specs[hk]
    if 'ความยาวสายไฟ' in specs:
        for ck in list(specs.keys()):
            if ck != 'ความยาวสายไฟ' and 'สายไฟ' in ck:
                del specs[ck]

    # Grinding / saw disc size deduplication
    if 'ขนาดใบตัด/เจียร์' in specs:
        for dk in ['เส้นผ่านศูนย์กลางแผ่นเจีย', 'เส้นผ่าศูนย์กลางแผ่นเจีย', 'เส้นผ่านศูนย์กลางใบ', 'เส้นผ่านศูนย์กลางใบตัด', 'ขนาดแผ่นเจียร', 'ขนาดใบตัด']:
            if dk in specs and dk != 'ขนาดใบตัด/เจียร์':
                del specs[dk]
    if 'ขนาดท่อออก' in specs and 'ขนาดท่อส่ง' in specs:
        del specs['ขนาดท่อส่ง']
    if 'ขนาดท่อออก' in specs and 'ขนาดท่อส่งออก' in specs:
        del specs['ขนาดท่อส่งออก']
    if 'ระยะส่งสูงสุด' in specs and 'ส่งสูงสุด' in specs:
        del specs['ส่งสูงสุด']
    if 'ความสามารถในการยก' in specs and 'ยกได้' in specs:
        del specs['ยกได้']
    if 'ความสูงมากสุด' in specs and 'ความสูงเมื่อยกสูงสุด' in specs:
        del specs['ความสูงเมื่อยกสูงสุด']
    if 'ระบบไฟฟ้า' in specs and ('แรงดันไฟฟ้า' in specs or 'กำลังไฟฟ้า' in specs):
        del specs['ระบบไฟฟ้า']
    if 'ความจุถัง' in specs and any(k != 'ความจุถัง' and 'ความจุถัง' in k for k in specs):
        del specs['ความจุถัง']

    if 'กำลังมอเตอร์' in specs and 'กำลังไฟฟ้า' in specs and 'วัตต์' in str(specs['กำลังไฟฟ้า']) and 'กิโลวัตต์' not in str(specs['กำลังไฟฟ้า']):
        del specs['กำลังไฟฟ้า']

    return specs


def is_stale_truncated_category(saved_cat, model_code=""):
    """Detect broken auto-generated titles saved by legacy code (e.g. 'PL-411C ตัดหญ้าสะพายข้าง 2', '10R คีมล็อคปากตรง ขนาด') without touching clean manual edits."""
    s = str(saved_cat or "").strip()
    if not s:
        return True
    # 1. Ends with a dangling bare digit cut off from its unit word (e.g. 'ตัดหญ้าสะพายข้าง 2')
    if re.search(r'\s\d+$', s):
        return True
    # 2. Ends with a dangling incomplete Thai connector/preposition (e.g. 'คีมล็อคปากตรง ขนาด')
    if re.search(r'(?:^|\s)(?:ขนาด|รุ่น|แบบ|ระบบ|สี|พร้อม|สำหรับ|และ|หรือ|/|[-–+])$', s):
        return True
    # 3. Duplicates the model code at the start (e.g. 'PL-411C ...', 'SHT-30 ...', 'M5801B ...', '10R ...')
    mc = re.sub(r'^รุ่น\s*', '', str(model_code or "").strip()).strip()
    if len(mc) >= 2:
        mc_norm = re.sub(r'[\-\s_]+', '', mc).lower()
        first_tok = s.split()[0] if s.split() else ""
        first_norm = re.sub(r'[\-\s_]+', '', first_tok).lower()
        if first_norm and mc_norm and (first_norm == mc_norm or (len(mc_norm) >= 3 and first_norm.startswith(mc_norm))):
            return True
    return False


def _build_clean_category_title(prod_name, model_code, summary="", desc=""):
    """Generate a complete, clean, model-free Thai product category title across all 96,280 KTW SKUs."""
    raw_name = (prod_name or "").replace('”', '"').replace('“', '"').replace('อุตฯ', 'อุตสาหกรรม').strip()
    ctx = f"{raw_name} {summary or ''}"

    # 1. Curated high-clarity Thai category templates for major hardware families (strictly factual, no hallucination)
    if 'เจดีย์' in raw_name or 'step drill' in raw_name.lower():
        return "ชุดดอกสว่านเจดีย์" if ('ชุด' in raw_name or 'SET' in raw_name.upper() or '3 ดอก' in raw_name) else "ดอกสว่านเจดีย์"
    if 'ดอกสว่าน' in raw_name:
        return "ชุดดอกสว่าน" if ('ชุด' in raw_name or 'SET' in raw_name.upper()) else "ดอกสว่าน"
    if 'ใบตัด' in raw_name or 'ใบเจียร์' in raw_name or 'ใบเจียร' in raw_name:
        return "ใบตัด / ใบเจียร์คุณภาพ"
    if ('เครื่องเจียร์' in raw_name or 'เครื่องเจียร' in raw_name or 'ลูกหมู' in raw_name) and 'แกน' not in raw_name:
        is_gr_cordless = any(k in ctx.lower() for k in ('ไร้สาย', 'แบต', '18v', '20v', '40v', 'cordless'))
        m_sz = re.search(r'(\d+(?:\.\d+)?)\s*(?:นิ้ว|")', ctx)
        m_mm = re.search(r'(100|115|125|150|180|230)\s*(?:มม\.?|mm\b)', ctx, re.I)
        sz_txt = f" {m_sz.group(1)} นิ้ว" if m_sz else (f" {m_mm.group(1)} มม." if m_mm else "")
        return f"เครื่องเจียร์ไร้สาย{sz_txt}" if is_gr_cordless else f"เครื่องเจียร์ไฟฟ้า{sz_txt}"
    if 'เครื่องฉีดน้ำ' in raw_name and not any(k in raw_name for k in ('สาย', 'ปืน', 'หัวฉีด', 'ข้อต่อ', 'ก้าน')):
        return "เครื่องฉีดน้ำแรงดันสูง"
    if 'ตัดหญ้า' in raw_name and not any(k in raw_name for k in ('กรรไกร', 'ใบตัด', 'เอ็น', 'สายสะพาย')):
        m_st = re.search(r'([24])\s*จังหวะ', ctx)
        st_txt = f" {m_st.group(1)} จังหวะ" if m_st else ""
        if 'สะพาย' in ctx:
            return f"เครื่องตัดหญ้าสะพายข้าง{st_txt}"
        return f"เครื่องตัดหญ้า{st_txt}"
    if ('เลื่อยวงเดือน' in raw_name or 'วงเดือน' in raw_name) and 'ใบเลื่อย' not in raw_name:
        m_sz = re.search(r'(\d+(?:\.\d+)?)\s*(?:นิ้ว|")', ctx)
        is_saw_cordless = (
            any(k in ctx.lower() for k in ['ไร้สาย', 'แบต', 'ไม่รวมแบต', 'ไม่แบต', '20v', '18v', '40v', 'cordless'])
            or bool(re.search(r'(?<!รอบ)ตัวเปล่า', raw_name))
        )
        cordless_txt = "ไร้สาย" if is_saw_cordless else ""
        sz_txt = f" {m_sz.group(1)} นิ้ว" if m_sz else ""
        return f"เครื่องเลื่อยวงเดือน{cordless_txt}{sz_txt}"
    if 'เลื่อยโซ่' in raw_name:
        m_sz = re.search(r'(\d+(?:\.\d+)?)\s*(?:นิ้ว|")', ctx)
        sz_txt = f" {m_sz.group(1)} นิ้ว" if m_sz else ""
        if any(k in ctx for k in ['จังหวะ', 'ยนต์', 'เบนซิน']):
            return f"เครื่องเลื่อยโซ่ยนต์{sz_txt}"
        return f"เครื่องเลื่อยโซ่ไฟฟ้า{sz_txt}"
    if 'พัดลม' in raw_name or 'ดูดเป่า' in raw_name:
        m_sz = re.search(r'(\d+)\s*(?:นิ้ว|")', ctx)
        sz_txt = f" {m_sz.group(1)} นิ้ว" if m_sz else ""
        if 'ดูดเป่า' in ctx:
            return f"พัดลมอุตสาหกรรมดูดเป่า{sz_txt}"
        return f"พัดลมอุตสาหกรรม{sz_txt}"
    if 'คีมล็อค' in raw_name:
        jaw = "ปากตรง" if 'ปากตรง' in ctx else ("ปากโค้ง" if 'ปากโค้ง' in ctx else ("ปากแหลม" if 'ปากแหลม' in ctx else ""))
        m_sz = re.search(r'(\d+(?:\.\d+)?)\s*(?:นิ้ว|")', ctx)
        sz_txt = f" {m_sz.group(1)} นิ้ว" if m_sz else ""
        return f"คีมล็อค{jaw}{sz_txt}"
    if 'เครื่องปั่นไฟ' in raw_name:
        m_kw = re.search(r'(\d+(?:\.\d+)?)\s*(?:KW|kW|กิโลวัตต์)', ctx)
        if m_kw:
            return f"เครื่องปั่นไฟเบนซิน {m_kw.group(1)} KW" if 'เบนซิน' in ctx else f"เครื่องปั่นไฟ {m_kw.group(1)} KW"
        return "เครื่องปั่นไฟเบนซิน" if 'เบนซิน' in ctx else "เครื่องปั่นไฟ"
    if 'ปั๊มลม' in raw_name:
        m_way = re.search(r'(\d+)\s*ทาง', ctx)
        m_lt = re.search(r'(\d+)\s*(?:ลิตร|L\b)', ctx)
        if m_way:
            return f"ปั๊มลม {m_way.group(1)} ทาง"
        if m_lt:
            return f"ปั๊มลม {m_lt.group(1)} ลิตร"
        return "ปั๊มลมไฟฟ้า"
    if 'ปั๊มแช่' in raw_name:
        m_sz = re.search(r'(\d+(?:\.\d+)?)\s*(?:นิ้ว|")', ctx)
        return f"ปั๊มแช่ไฟฟ้า {m_sz.group(1)} นิ้ว" if m_sz else "ปั๊มแช่ไฟฟ้า"
    if 'ปั๊มจุ่ม' in raw_name:
        m_sz = re.search(r'(\d+(?:\.\d+)?)\s*(?:นิ้ว|")', ctx)
        return f"ปั๊มจุ่มไฟฟ้า {m_sz.group(1)} นิ้ว" if m_sz else "ปั๊มจุ่มไฟฟ้า"
    if 'ดูดฝุ่น' in raw_name and not any(k in raw_name for k in ('ถุง', 'ไส้กรอง')):
        dry_wet = " น้ำ-แห้ง" if ('น้ำ-แห้ง' in ctx or 'เปียกและแห้ง' in ctx) else ""
        m_lt = re.search(r'(\d+)\s*(?:ลิตร|L\b)', ctx)
        lt_txt = f" {m_lt.group(1)} ลิตร" if m_lt else ""
        return f"เครื่องดูดฝุ่น{dry_wet}{lt_txt}"
    if 'แม่แรง' in raw_name:
        m_ton = re.search(r'(\d+(?:\.\d+)?)\s*(?:ตัน|TON)', ctx, re.I)
        ton_txt = f" {m_ton.group(1)} ตัน" if m_ton else ""
        return f"แม่แรงตะเข้{ton_txt}" if 'ตะเข้' in ctx else f"แม่แรงยก{ton_txt}"
    if 'บันได' in raw_name:
        m_ft = re.search(r'(\d+)\s*(?:ฟุต|ขั้น)', ctx)
        ft_txt = f" {m_ft.group(0)}" if m_ft else ""
        if 'กางปรับพาด' in ctx or 'ปรับพาด' in ctx:
            return f"บันไดกางปรับพาด{ft_txt}"
        return f"บันไดอลูมิเนียม{ft_txt}" if 'อลูมิเนียม' in ctx else f"บันไดช่าง{ft_txt}"
    if 'วัดระยะ' in raw_name and 'เลเซอร์' in ctx:
        m_m = re.search(r'(\d+)\s*(?:เมตร|ม\.)', ctx)
        return f"เครื่องวัดระยะเลเซอร์ {m_m.group(1)} เมตร" if m_m else "เครื่องวัดระยะเลเซอร์"
    if 'สว่านโรตารี่' in raw_name and 'ดอก' not in raw_name:
        return "สว่านโรตารี่"
    if 'สว่าน' in raw_name and not any(k in raw_name for k in ('ดอกสว่าน', 'หัวสว่าน', 'แท่นจับ')):
        if any(k in ctx.lower() for k in ['ไร้สาย', 'แบต', '12v', '18v', '20v', '40v']):
            m_sys = re.search(r'(\d+)\s*(?:ระบบ|โหมด)', ctx)
            return f"สว่านไร้สาย {m_sys.group(1)} ระบบ" if m_sys else "สว่านไร้สาย"
        return "สว่านไฟฟ้า"
    if 'เครื่องจี้ปูน' in raw_name:
        return "เครื่องจี้ปูนไฟฟ้า"
    if ('ตู้เชื่อม' in raw_name or 'เครื่องเชื่อม' in raw_name) and not any(k in raw_name for k in ('คีม', 'สายเชื่อม', 'ลวดเชื่อม', 'หน้ากาก')):
        return "เครื่องเชื่อมไฟฟ้า"
    if 'ปั๊มน้ำ' in raw_name or 'ปั๊มอัตโนมัติ' in raw_name or 'ปั๊มหอยโข่ง' in raw_name:
        return "ปั๊มน้ำมาตรฐาน"
    if 'เทปพันสายไฟ' in raw_name or 'TEMFLEX' in raw_name.upper():
        return "เทปพันสายไฟไวนิล"

    # 2. Universal smart fallback for ANY unseen KTW product: strip model_code, colors & tags; NEVER split a number from its unit!
    clean_p = re.sub(r'^\s*[\(\[]\s*(?:แพ็ค|กล่อง|ชุด|แถม).*?[\)\]]\s*', '', raw_name).strip()
    clean_p = re.sub(r'\[.*?\]', '', clean_p)
    clean_p = re.sub(r'\([^\)]*(?:ใหม่|ลิมิเต็ด|ตัวเปล่า|ไม่รวมแบต|ไม่แบต|[A-Z0-9]{4,})[^\)]*\)', '', clean_p, flags=re.I)
    clean_p = re.sub(r'(\d+(?:\.\d+)?)\s*"', r'\1 นิ้ว', clean_p)
    # Strip model_code tokens so category never duplicates the red/navy model pill
    mc_clean = re.sub(r'^รุ่น\s*', '', str(model_code or "")).strip()
    if len(mc_clean) >= 2:
        mc_esc = re.escape(mc_clean)
        mc_nodash = re.escape(re.sub(r'[\-\s_]+', '', mc_clean))
        clean_p = re.sub(rf'(?:^|\s)(?:{mc_esc}|{mc_nodash})(?=\s|$)', ' ', clean_p, flags=re.I)
    # Strip trailing color words (สีแดง, สีดำ, etc.)
    clean_p = re.sub(r'\s+สี(?:แดง|ดำ|ขาว|น้ำเงิน|เขียว|เหลือง|ส้ม|เทา|ฟ้า|ม่วง|ชมพู|ทอง|เงิน)\b.*$', '', clean_p)
    clean_p = re.sub(r'\s+', ' ', clean_p).strip(' /-–+')

    words = clean_p.split()
    if not words:
        return "เครื่องมือช่างคุณภาพ"

    # Keep natural phrase up to 4 tokens (~34 chars), ALWAYS attaching unit word if last token is numeric or 'ขนาด'
    kept = []
    for w in words:
        if len(kept) >= 4 or (len(' '.join(kept + [w])) > 34 and len(kept) >= 2):
            break
        kept.append(w)
    idx = len(kept)
    while idx < len(words):
        last = kept[-1]
        if re.match(r'^\d+(?:\.\d+)?$', last):
            kept.append(words[idx])
            idx += 1
        elif last in ('ขนาด', 'ระบบ', 'แบบ', 'รุ่น', 'ชุด') and idx + 1 < len(words) and re.match(r'^\d', words[idx]):
            kept.extend(words[idx:idx + 2])
            idx += 2
        else:
            break
    while len(kept) > 1 and kept[-1] in ('ขนาด', 'ระบบ', 'แบบ', 'รุ่น', 'สี', 'พร้อม', 'สำหรับ', '/', '-', '+'):
        kept.pop()
    return ' '.join(kept) if kept else "เครื่องมือช่างคุณภาพ"


def enrich_spec_cards(saved_cards, default_cards, target_count=4):
    """Preserve user's existing spec cards and automatically backfill any empty slots up to 4 from KTW defaults."""
    base = [c for c in (saved_cards or []) if isinstance(c, dict) and str(c.get("label", "")).strip() and str(c.get("val", "")).strip()]
    if len(base) >= target_count:
        return base[:target_count]
    seen_labels = {str(c.get("label", "")).strip().lower() for c in base}
    seen_vals = {re.sub(r'\s+', '', str(c.get("val", ""))).lower() for c in base}
    out = list(base)
    for dc in (default_cards or []):
        if len(out) >= target_count:
            break
        if not isinstance(dc, dict) or not dc.get("label") or not dc.get("val"):
            continue
        lk = str(dc["label"]).strip().lower()
        vk = re.sub(r'\s+', '', str(dc["val"])).lower()
        if lk in seen_labels or vk in seen_vals:
            continue
        out.append(dc)
        seen_labels.add(lk)
        seen_vals.add(vk)
    return out


def get_auto_cover_defaults(sku, detail=None, shop_name="MEGATOOL"):
    from app.ktw_service import get_product_detail, clean_brand_name
    if not detail and sku:
        try:
            detail = get_product_detail(sku) or {}
        except Exception as e:
            print(f"[image_service] get_auto_cover_defaults KTW lookup failed for {sku}: {e}")
            detail = {}
    detail = detail or {}

    prod_name = detail.get('name', '') or ''
    detected_brand = clean_brand_name(detail.get('manufacturer'), sku) or ""
    specs_dict = extract_key_specs(detail)

    # 1. Model Name FIRST (so category_title never duplicates model_code)
    model_code, _ = extract_model_label(prod_name, sku, detail=detail)
    model_name = f"รุ่น {model_code}" if not model_code.startswith("รุ่น") else model_code

    # 2. Complete Smart Category Title
    category_title = _build_clean_category_title(
        prod_name, model_code, summary=detail.get('summary', '') or '', desc=detail.get('description', '') or ''
    )

    # 3. Spec cards with universal vector-supported icons and smart priority
    icon_map = {
        'ขนาด': '📏', 'แกน': '📏', 'ใบ': '📏', 'สาย': '📏', 'กว้าง': '📏', 'ยาว': '📏', 'สูง': '📏',
        'ลวด': '📏', 'ท่อ': '📏', 'บาร์': '📏', 'ระยะ': '📏', 'หนา': '📐', 'มุม': '📐', 'แม่นยำ': '📐',
        'ระบบ': '⚙️', 'ฟังก์ชัน': '⚙️', 'ล็อค': '⚙️', 'แรงบิด': '⚙️', 'ทอร์ค': '⚙️', 'โหมด': '⚙️',
        'สตาร์ท': '⚙️', 'เครื่องยนต์': '⚙️', 'จังหวะ': '⚙️', 'ชุดอุปกรณ์': '⚙️', 'รูปแบบ': '⚙️', 'ทางลม': '⚙️',
        'เหมาะสำหรับ': '✅', 'จุดเด่น': '✅', 'การใช้งาน': '✅',
        'มาตรฐาน': '🛡️', 'กันน้ำ': '🛡️', 'ประกัน': '🛡️', 'ฉนวน': '🛡️',
        'คุณสมบัติ': '🛡️', 'ไม่ลามไฟ': '🛡️', 'วัสดุ': '🛡️', 'เกรด': '🛡️', 'ระดับ': '🛡️', 'ยก': '🛡️',
        'ความเร็ว': '⏱', 'รอบ': '⏱', 'เวลา': '⏱', 'อัตรา': '⏱',
        'สวิตช์': '🔘', 'ตำแหน่ง': '🔘',
        'แรงดันไฟฟ้า': '⚡', 'แรงดันแบต': '⚡', 'กำลัง': '⚡', 'มอเตอร์': '⚡', 'วัตต์': '⚡', 'โวลต์': '⚡',
        'กระแส': '⚡', 'แอมป์': '⚡', 'KVA': '⚡', 'ประสิทธิภาพ': '⚡', 'เชื่อม': '⚡', 'แรงดัน': '⚡',
        'ถัง': '⚙️', 'ความจุ': '⚙️', 'ลม': '⚡', 'น้ำ': '⚡', 'เลเซอร์': '⚡',
    }
    def _spec_priority(item):
        k, v = item
        vs = str(v)
        if 'กระแส' in k or 'แอมป์' in vs: return 1
        if 'ความสามารถในการยก' in k or 'ระยะการวัด' in k: return 1
        if 'เจาะ' in k or 'ขนาดการเจาะ' in k: return 1
        if 'แรงบิด' in k or 'นิวตัน' in vs: return 1
        if 'มอเตอร์' in k or 'กำลังเครื่องยนต์' in k or 'ประสิทธิภาพเครื่องยนต์' in k or 'กำลังไฟสูงสุด' in k or 'วัตต์' in vs or 'กิโลวัตต์' in vs or 'KVA' in vs or bool(re.search(r'\d+\s*w\b', vs, re.I)): return 2
        if 'แรงดันสูงสุด' in k or 'แรงดันลม' in k or 'บาร์' in vs or 'kPa' in vs: return 3
        if 'ขนาดลวด' in k or 'ขนาดบาร์' in k or 'แรงดันแบตเตอรี่' in k: return 3
        if 'ความสูง' in k or 'ความแม่นยำ' in k or 'ความจุถัง' in k or 'ระยะส่ง' in k: return 3
        if 'ขนาดตัวเครื่อง' in k or k == 'ขนาด': return 13
        if 'ขนาด' in k or 'ลวด' in k or 'หัว' in k or 'ใบ' in k or 'ท่อ' in k or 'ความกว้าง' in k: return 4
        if 'ความเร็ว' in k or 'รอบ' in vs or 'แรงลม' in k: return 5
        if 'ความยาว' in k or 'เมตร' in vs or 'มุม' in k or 'ทางลม' in k: return 6
        if 'ระบบการเชื่อม' in k or 'ฟังก์ชัน' in k or 'ระบบสตาร์ท' in k or 'ระบบเครื่องยนต์' in k or 'ประเภทเครื่องยนต์' in k: return 6
        if 'อัตรา' in k or ('น้ำ' in k and 'น้ำหนัก' not in k and 'กันน้ำ' not in k): return 7
        if 'สวิตช์' in k or 'ระบบ' in k or 'ประเภท' in k or 'ระดับ' in k: return 8
        if 'เกรด' in k or 'วัสดุ' in k or 'เหมาะสำหรับ' in k: return 9
        if 'มาตรฐาน' in k or 'ประกัน' in k or 'ประสิทธิภาพ' in k: return 10
        if 'ชุดอุปกรณ์' in k or 'แบตเตอรี่และแท่นชาร์จ' in k: return 11
        if 'แรงดันไฟฟ้า' in k or '220' in vs: return 12
        if 'น้ำหนัก' in k: return 14
        return 11

    # 3. Extract Weight Pill (Pill 2: น้ำหนักสินค้า)
    weight_pill = None
    desc_raw = detail.get('description', '') or ''
    
    # 3.1 Check specific packaging in description (e.g. "น้ำหนัก (ม้วน) 40 กรัม")
    m_roll = re.search(r'น้ำหนัก\s*\(([^\)]+)\)\s*([\d\.]+)\s*(กรัม|กก|กิโลกรัม|g|kg)', desc_raw, flags=re.I)
    if m_roll:
        unit_type = m_roll.group(1).strip()
        val_w = m_roll.group(2).strip()
        u_str = m_roll.group(3).strip()
        u_th = 'กรัม' if u_str.lower() in ['g', 'กรัม'] else 'กก.'
        weight_pill = f"น้ำหนัก {val_w} {u_th}/{unit_type}"
    
    # 3.2 Free-text regex in description (ignore load-capacity like 'รับน้ำหนัก 150 กก.' and box weight!)
    if not weight_pill:
        m_desc = re.search(r'(?<!รับ)(?:น้ำหนัก(?!บรรทุก|สูงสุด|รองรับ|รวมกล่อง|รวมบรรจุ)|(?<!max\s)weight)[^\d]{0,10}([\d\.]+)\s*(กรัม|กก\.?|กิโลกรัม|g\b|kg\b)', desc_raw, flags=re.I)
        if m_desc:
            val_f = float(m_desc.group(1))
            u_str = m_desc.group(2).strip().rstrip('.').lower()
            if u_str in ['g', 'กรัม']:
                weight_pill = f"น้ำหนัก {int(round(val_f))} กรัม"
            elif val_f < 1:
                weight_pill = f"น้ำหนัก {int(round(val_f * 1000))} กรัม"
            else:
                weight_pill = f"น้ำหนัก {val_f:.1f}".rstrip('0').rstrip('.') + " กก."

    # 3.3 From specs_dict (honor explicit gram unit so '400 กรัม' NEVER turns into '400 กก.'!)
    if not weight_pill:
        for wk in ['น้ำหนัก', 'น้ำหนัก (กก.)', 'น้ำหนักสุทธิ', 'น้ำหนักตัวเครื่อง', 'น้ำหนัก (kg)']:
            if wk in specs_dict and specs_dict[wk]:
                v_str = str(specs_dict[wk])
                m_w = re.search(r'([\d\.]+)\s*(กรัม|กก\.?|กิโลกรัม|g\b|kg\b)?', v_str, flags=re.I)
                if m_w:
                    val_f = float(m_w.group(1))
                    unit_raw = (m_w.group(2) or '').strip().rstrip('.').lower()
                    if unit_raw in ['g', 'กรัม']:
                        weight_pill = f"น้ำหนัก {int(round(val_f))} กรัม"
                    elif val_f < 1:
                        weight_pill = f"น้ำหนัก {int(round(val_f * 1000))} กรัม"
                    else:
                        weight_pill = f"น้ำหนัก {val_f:.1f}".rstrip('0').rstrip('.') + " กก."
                else:
                    weight_pill = f"น้ำหนัก {v_str}"
                break

    # 3.4 From conversionUnits (gross or net)
    if not weight_pill:
        units = detail.get('conversionUnits') or []
        for u in units:
            gw = u.get('conversionGross') or u.get('conversionNet')
            if gw and float(gw) > 0:
                f_gw = float(gw)
                if 'แพ็ค' in prod_name or 'ม้วน' in prod_name:
                    if f_gw < 1:
                        weight_pill = f"น้ำหนัก {int(round(f_gw * 1000))} กรัม/ม้วน"
                    else:
                        weight_pill = f"น้ำหนัก {f_gw:.1f}".rstrip('0').rstrip('.') + " กก./แพ็ค"
                elif f_gw < 1:
                    weight_pill = f"น้ำหนัก {int(round(f_gw * 1000))} กรัม"
                else:
                    weight_pill = f"น้ำหนัก {f_gw:.1f}".rstrip('0').rstrip('.') + " กก."
                break

    # 4. Extract Feature Pill (Pill 1: strictly factual features confirmed in KTW name/description — NO hallucinations!)
    desc_lower = desc_raw.lower()
    name_lower = prod_name.lower()
    combined_lower = f"{name_lower} {desc_lower}"
    feat_pill = None

    if ('เทปพันสายไฟ' in name_lower or 'temflex' in name_lower) and any(k in combined_lower for k in ('ไม่ลามไฟ', 'flame retardant', 'ไม่เป็นเชื้อไฟ')):
        feat_pill = "ไม่ลามไฟ ปลอดภัยสูง"
    elif ('เครื่องเชื่อม' in name_lower or 'ตู้เชื่อม' in name_lower or 'welding' in name_lower) and 'คีม' not in name_lower:
        if 'igbt' in combined_lower:
            feat_pill = "ระบบ IGBT แท้ เสถียรสูง"
        else:
            feat_pill = "เครื่องเชื่อมอินเวอร์เตอร์แท้"
    elif ('เครื่องฉีดน้ำ' in name_lower or 'ปั๊มอัดฉีด' in name_lower) and not any(k in name_lower for k in ('สาย', 'ปืน', 'หัวฉีด', 'ข้อต่อ')):
        if any(k in combined_lower for k in ('ดูดน้ำจากถัง', 'ดูดน้ำเอง', 'self-priming', 'self priming')):
            feat_pill = "ดูดน้ำจากถังได้อัตโนมัติ"
        elif any(k in combined_lower for k in ('auto stop', 'ออโต้สต๊อป', 'หยุดทำงานอัตโนมัติ')):
            feat_pill = "ระบบ Auto Stop ปลอดภัยสูง"
        else:
            feat_pill = "แรงดันสูง ทนทานมาตรฐาน"
    elif ('พัดลม' in name_lower or 'ดูดเป่า' in name_lower or 'blower' in name_lower) and 'ปืนเป่าลม' not in name_lower:
        if 'อลูมิเนียม' in combined_lower:
            feat_pill = "ใบพัดอลูมิเนียม ลมแรงสูง"
        else:
            feat_pill = "ระบายอากาศเยี่ยม ลมแรงดี"
    elif ('เครื่องตัดหญ้า' in name_lower or 'เครื่องยนต์' in name_lower) and 'กรรไกร' not in name_lower:
        feat_pill = "กำลังแรง ทนทานงานหนัก"
    elif 'ดอกสว่าน' in name_lower or 'step drill' in name_lower or 'ดอกเจาะ' in name_lower:
        if ('ไทเทเนียม' in combined_lower or 'titanium' in combined_lower) and 'hss' in combined_lower:
            feat_pill = "เคลือบไทเทเนียม HSS แท้"
        elif 'hss' in combined_lower:
            feat_pill = "เหล็กไฮสปีด HSS แท้"
        else:
            feat_pill = "เจาะคม เที่ยงตรง ทนทาน"
    elif 'คีม' in name_lower or 'ประแจ' in name_lower or 'ลูกบล็อก' in name_lower:
        if 'cr-v' in combined_lower or 'chrome vanadium' in combined_lower:
            feat_pill = "เหล็ก CR-V ชุบแข็งพิเศษ"
        else:
            feat_pill = "เหล็กเกรดพรีเมียม แข็งแรง"
    elif any(k in name_lower for k in ['เครื่องเจียร์', 'เครื่องเจียร', 'สว่าน', 'เลื่อยวงเดือน', 'ขัดกระดาษทราย', 'ทริมเมอร์', 'เร้าเตอร์']) and not any(k in name_lower for k in ('ใบ', 'ดอก', 'หัวสว่าน', 'เลื่อยมือ', 'เลื่อยโซ่ยนต์')):
        if any(k in combined_lower for k in ('ไร้แปรงถ่าน', 'brushless', '-bl')):
            feat_pill = "มอเตอร์ Brushless ทนทาน"
        elif 'ทองแดงแท้' in combined_lower or 'ขดลวดทองแดง' in combined_lower:
            feat_pill = "มอเตอร์ทองแดงแท้ 100%"
        else:
            feat_pill = "กำลังแรง ทนทานงานช่าง"
    elif 'ปั๊มน้ำ' in name_lower or 'ปั๊มจุ่ม' in name_lower or 'ปั๊มแช่' in name_lower:
        if any(k in combined_lower for k in ('thermal', 'ป้องกันมอเตอร์ไหม้', 'ตัดไฟอัตโนมัติ')):
            feat_pill = "ระบบป้องกันมอเตอร์ไหม้"
        else:
            feat_pill = "ส่งน้ำแรง ทนทานต่อเนื่อง"
    elif 'บันได' in name_lower:
        if 'อลูมิเนียม' in combined_lower or 'aluminium' in combined_lower or 'aluminum' in combined_lower:
            feat_pill = "อลูมิเนียมหนา แข็งแรงทนทาน"
        elif 'ไฟเบอร์กลาส' in combined_lower or 'fiberglass' in combined_lower:
            feat_pill = "ไฟเบอร์กลาส กันไฟดูดปลอดภัย"
        else:
            feat_pill = "โครงสร้างแข็งแรง ปลอดภัยสูง"
    elif 'แม่แรง' in name_lower:
        feat_pill = "โครงสร้างเหล็กหนา ปลอดภัยสูง"
    else:
        if 'ไม่ลามไฟ' in combined_lower or 'flame retardant' in combined_lower:
            feat_pill = "ไม่ลามไฟ ปลอดภัยสูง"
        elif 'ทองแดงแท้' in combined_lower:
            feat_pill = "มอเตอร์ทองแดงแท้ 100%"
        elif 'cr-v' in combined_lower or 'chrome vanadium' in combined_lower:
            feat_pill = "เหล็ก CR-V ชุบแข็งพิเศษ"
        elif 'สเตนเลส' in combined_lower or 'สแตนเลส' in combined_lower or 'stainless' in combined_lower:
            feat_pill = "สแตนเลสแท้ ทนสนิม"
        elif 'ฉนวน' in desc_lower:
            feat_pill = "ฉนวนสองชั้น ปลอดภัยสูง"
        else:
            feat_pill = "มาตรฐานสากล ทนทานสูง"

    # Assemble hero_pills (Pill 1: Key Feature, Pill 2: Weight or Standout Value)
    hero_pills = []
    if feat_pill:
        hero_pills.append(feat_pill)
    if weight_pill:
        hero_pills.append(weight_pill)
    elif len(specs_dict) >= 1 and len(hero_pills) < 2:
        hero_pills.append("สินค้าของแท้ 100%")
    if not hero_pills:
        hero_pills = ["สินค้าของแท้ 100%"]

    # 5. Spec cards with STRICT BIDIRECTIONAL DEDUPLICATION
    # (Never duplicate weight from Pill 2, feature concepts from Pill 1, or same metric types across cards)
    sorted_specs = sorted(specs_dict.items(), key=_spec_priority)
    spec_cards = []
    seen_values = set()
    seen_types = set()
    feat_lower_check = (feat_pill or '').lower()

    for k, v in sorted_specs:
        if len(spec_cards) >= 4:
            break
        val_clean = str(v).strip()
        val_norm = re.sub(r'\s+', '', val_clean).lower()
        k_lower = k.lower()

        if val_norm in seen_values:
            continue

        # 5.1 Strict Anti-Duplication against Pill 2 (Weight)
        if weight_pill and ('น้ำหนัก' in k_lower or 'weight' in k_lower):
            continue

        # 5.2 Strict Anti-Duplication against Pill 1 (Feature)
        if 'igbt' in feat_lower_check and 'igbt' in (k_lower + ' ' + val_norm):
            continue
        if 'ไม่ลามไฟ' in feat_lower_check and ('ไม่ลามไฟ' in (k_lower + ' ' + val_norm) or 'เชื้อไฟ' in (k_lower + ' ' + val_norm)):
            continue
        if 'ดูดน้ำ' in feat_lower_check and 'ดูดน้ำ' in (k_lower + ' ' + val_norm):
            continue
        if 'ทองแดง' in feat_lower_check and 'ทองแดง' in (k_lower + ' ' + val_norm):
            continue
        if 'cr-v' in feat_lower_check and 'cr-v' in (k_lower + ' ' + val_norm):
            continue
        if 'ไทเทเนียม' in feat_lower_check and ('ไทเทเนียม' in (k_lower + ' ' + val_norm) or 'hss' in (k_lower + ' ' + val_norm)):
            continue

        # 5.3 Metric Type Deduplication (Never allow two pressure, power, speed, or flow cards)
        m_type = None
        if 'บาร์' in val_norm or 'psi' in val_norm or bool(re.search(r'\d\s*bar\b', val_clean, re.I)):
            m_type = 'pressure'
        elif any(u in val_norm for u in ['ลิตร/นาที', 'ลิตร/ชม', 'flow', 'l/min', 'l/hr']):
            m_type = 'flow'
        elif any(u in val_norm for u in ['วัตต์', 'กิโลวัตต์', 'kva', 'kw']) or bool(re.search(r'\d\s*w\b', val_clean, re.I)):
            m_type = 'power'
        elif any(u in val_norm for u in ['รอบ/นาที', 'รอบต่อนาที', 'rpm']):
            m_type = 'speed'
        elif 'แอมป์' in val_norm or bool(re.search(r'\d\s*amp\b', val_clean, re.I)):
            m_type = 'current'
        elif 'สายฉีด' in k:
            m_type = 'hose'
        elif 'สายไฟ' in k:
            m_type = 'cord'

        if m_type and m_type in seen_types:
            continue

        # 5.4 Skip pure accessory package pieces (e.g. "1 ชิ้น") if technical specs are available
        if '1 ชิ้น' in val_clean and len(sorted_specs) > 4:
            continue

        # 5.5 Skip 220V power supply card ONLY if we already have >= 4 other usable non-weight specs
        usable_non_220 = sum(
            1 for sk, sv in sorted_specs
            if not (weight_pill and ('น้ำหนัก' in sk.lower() or 'weight' in sk.lower()))
            and not ('220' in str(sv) or 'แรงดันไฟฟ้า' in sk)
        )
        if ('220' in str(v) or 'แรงดันไฟฟ้า' in k) and any(t in seen_types for t in ['power', 'current']) and usable_non_220 >= 4:
            continue

        # Determine icon (always vector-supported)
        matched_icon = '⚡'
        for ik, iv in icon_map.items():
            if ik in k:
                matched_icon = iv
                break

        spec_cards.append({"icon": matched_icon, "label": k, "val": val_clean})
        seen_values.add(val_norm)
        if m_type:
            seen_types.add(m_type)
        m_w = re.search(r'(\d+)\s*(?:วัตต์|w\b)', val_clean, re.I)
        if m_w:
            seen_values.add(m_w.group(1))

    # Clean description for display & Layer 4 backfill
    clean_desc = re.sub(r'<br\s*/?>', '\n', detail.get('description', '') or '', flags=re.IGNORECASE)
    clean_desc = re.sub(r'</p>', '\n', clean_desc, flags=re.IGNORECASE)
    clean_desc = re.sub(r'<[^>]+>', '', clean_desc).strip()

    # Layer 4: Universal KTW Feature/Attribute Backfill (ONLY when < 4 cards from SAP + numeric extraction)
    if len(spec_cards) < 4:
        existing_blob = ' '.join([f"{c['label']} {c['val']}" for c in spec_cards] + hero_pills).lower()
        ctx_all = f"{prod_name} {detail.get('summary', '') or ''} {clean_desc}"
        backfill_candidates = []
        # 4a. Structured universal attributes detected directly from KTW text
        if ('น้ำ-แห้ง' in ctx_all or 'เปียกและแห้ง' in ctx_all) and 'น้ำ' not in existing_blob:
            backfill_candidates.append(('⚙️', 'รูปแบบการใช้งาน', 'ดูดได้ทั้งน้ำและแห้ง'))
        if ('กางปรับพาด' in ctx_all or 'ปรับพาด' in ctx_all) and 'กาง' not in existing_blob:
            backfill_candidates.append(('⚙️', 'รูปแบบบันได', 'กางใช้งาน / ปรับพาดได้'))
        m_modes = re.search(r'(\d+)\s*(?:ระบบ|โหมด)', ctx_all)
        if m_modes and 'โหมด' not in existing_blob and 'ระบบการทำงาน' not in existing_blob:
            backfill_candidates.append(('⚙️', 'โหมดการทำงาน', f"ปรับได้ {m_modes.group(1)} ระบบ"))
        if 'ซ้าย-ขวา' in ctx_all and 'ซ้าย-ขวา' not in existing_blob:
            backfill_candidates.append(('⚙️', 'ฟังก์ชันเสริม', 'ปรับหมุนซ้าย-ขวาได้'))
        if ('ใบพัดอลูมิเนียม' in ctx_all or 'อลูมิเนียม' in ctx_all) and 'อลูมิเนียม' not in existing_blob:
            backfill_candidates.append(('🛡️', 'วัสดุตัวเครื่อง', 'อลูมิเนียมคุณภาพสูง'))
        elif ('สแตนเลส' in ctx_all or 'สเตนเลส' in ctx_all) and 'สแตนเลส' not in existing_blob and 'สเตนเลส' not in existing_blob:
            backfill_candidates.append(('🛡️', 'วัสดุตัวเครื่อง', 'สแตนเลสแท้ ทนสนิม'))
        elif ('เหล็กกล้า' in ctx_all or 'เหล็กคุณภาพดี' in ctx_all or 'เหล็กชุบแข็ง' in ctx_all) and 'เหล็ก' not in existing_blob:
            backfill_candidates.append(('🛡️', 'วัสดุผลิต', 'เหล็กกล้าคุณภาพสูง ทนทาน'))
        if 'ระบบกรอง' in ctx_all or 'HEPA' in ctx_all.upper():
            if 'hepa' in ctx_all.lower() and 'hepa' not in existing_blob:
                backfill_candidates.append(('🛡️', 'ระบบกรองฝุ่น', 'ฟิลเตอร์กรองฝุ่น HEPA'))
        if 'ปรับความเร็ว' in ctx_all and 'ปรับความเร็ว' not in existing_blob:
            backfill_candidates.append(('⚙️', 'การควบคุม', 'ปรับระดับความเร็วได้'))
        if 'ตัดแต่งกิ่งไม้' in ctx_all and 'กิ่งไม้' not in existing_blob:
            backfill_candidates.append(('✅', 'เหมาะสำหรับงาน', 'ตัดไม้ / ตัดแต่งกิ่งไม้'))

        # 4b. Short, factual non-warning KTW bullet lines from description (never hallucinated!)
        _WARN_HDRS = ('คำเตือน', 'ข้อควรระวัง', 'การบำรุงรักษา', 'เงื่อนไข', 'หมายเหตุ', 'อุปกรณ์มาตรฐาน', 'อุปกรณ์ในกล่อง')
        _SKIP_BULLET = ('ห้าม', 'โปรด', 'รับประกัน', 'ติดต่อ', 'ราคา', 'ส่งฟรี', 'รุ่น ', 'ไม่รวมแบต', 'รายละเอียดสินค้า', 'ลักษณะพิเศษ', 'คุณสมบัติ', 'ข้อมูลจำเพาะ')
        stop_b = False
        bullet_lbls = ['คุณสมบัติเด่น', 'จุดเด่นสินค้า', 'การใช้งาน']
        b_idx = 0
        for raw_ln in clean_desc.split('\n'):
            ln = raw_ln.strip().lstrip('•').lstrip('-').lstrip('*').lstrip('▪').strip()
            if not ln:
                continue
            if any(ln.startswith(wh) and len(ln) <= 32 for wh in _WARN_HDRS):
                stop_b = True
                continue
            if stop_b or ':' in ln or '：' in ln:
                continue
            if 10 <= len(ln) <= 36 and not any(sb in ln for sb in _SKIP_BULLET):
                ln_low = ln.lower()
                # Skip if already represented in title, pills, or existing cards
                if ln_low not in existing_blob and prod_name.lower()[:12] not in ln_low:
                    lbl_pick = bullet_lbls[min(b_idx, len(bullet_lbls) - 1)]
                    backfill_candidates.append(('✅', lbl_pick, ln))
                    b_idx += 1
                    if b_idx >= 2:
                        break

        seen_bf_lbls = {c['label'].strip().lower() for c in spec_cards}
        seen_bf_vals = {re.sub(r'\s+', '', c['val']).lower() for c in spec_cards}
        for ic, bl, bv in backfill_candidates:
            if len(spec_cards) >= 4:
                break
            if bl.lower() in seen_bf_lbls or re.sub(r'\s+', '', bv).lower() in seen_bf_vals:
                continue
            spec_cards.append({"icon": ic, "label": bl, "val": bv})
            seen_bf_lbls.add(bl.lower())
            seen_bf_vals.add(re.sub(r'\s+', '', bv).lower())

    is_bigpower = bool(shop_name and ('bigpower' in shop_name.lower() or 'big power' in shop_name.lower() or 'shop2' in shop_name.lower() or 'shop_2' in shop_name.lower()))
    official_shop_name = "BIGPOWER TOOLS" if is_bigpower else "MEGATOOL"

    # Formatted classifications for display
    raw_classifs = []
    for c in (detail.get('classifications') or []):
        c_name = c.get('name') or 'คุณสมบัติทางเทคนิค'
        feats = []
        for f in c.get('features', []):
            f_name = f.get('name') or f.get('description') or ''
            vals = ', '.join([v.get('value', '') for v in f.get('featureValues', []) if v.get('value')])
            if f_name and vals and vals != '-':
                feats.append({'name': f_name, 'value': vals})
        if feats:
            raw_classifs.append({'category': c_name, 'features': feats})

    # Check if this SKU has saved persistent customizations
    custom_saved = None
    custom_file = "app/data/cover_customizations.json"
    if os.path.exists(custom_file) and sku:
        try:
            import json
            with open(custom_file, "r", encoding="utf-8") as f:
                cdata = json.load(f)
                custom_saved = cdata.get(sku)
        except Exception:
            pass

    if isinstance(custom_saved, dict):
        changed_saved = False
        custom_saved = dict(custom_saved)
        saved_cards = [c for c in (custom_saved.get("custom_spec_cards") or []) if isinstance(c, dict) and c.get("label") and c.get("val")]
        if len(saved_cards) < 4 and len(spec_cards) > len(saved_cards):
            custom_saved["custom_spec_cards"] = enrich_spec_cards(saved_cards, spec_cards)
            changed_saved = True
        saved_cat = custom_saved.get("custom_category")
        if saved_cat and is_stale_truncated_category(saved_cat, custom_saved.get("custom_model") or model_code):
            custom_saved["custom_category"] = category_title
            changed_saved = True
        saved_mod = (custom_saved.get("custom_model") or "").strip()
        # Auto-heal stale Thai product-type model badges (e.g. 'รุ่น เครื่องเจียร์4"') when real alphanumeric model exists (e.g. 'DSM21-100')
        if saved_mod and re.search(r'[A-Za-z]', model_code) and re.search(r'\d', model_code):
            sm_body = re.sub(r'^รุ่น\s*', '', saved_mod).strip()
            if re.search(r'[\u0E00-\u0E7F]', sm_body) and not re.search(r'[A-Za-z]', sm_body):
                custom_saved["custom_model"] = model_name
                changed_saved = True
        _ = changed_saved

    return {
        "category_title": category_title,
        "model_name": model_name,
        "hero_pills": hero_pills,
        "spec_cards": spec_cards,
        "trust_s1": "จัดส่งด่วนจากไทย 100%",
        "trust_s2": "สต็อกไทย ได้รับของรวดเร็ว",
        "badge_text": "มีสต็อกพร้อมส่งทันที",
        "shop_name": official_shop_name,
        "all_specs": specs_dict,
        "saved_customizations": custom_saved,
        "ktw_raw": {
            "name": detail.get('name', ''),
            "sku": sku,
            "brand": detected_brand,
            "summary": detail.get('summary', ''),
            "description": clean_desc,
            "classifications": raw_classifs,
            "price": detail.get('price', {}).get('value') if isinstance(detail.get('price'), dict) else detail.get('price'),
            "stock": detail.get('stock', {}).get('stockLevel') if isinstance(detail.get('stock'), dict) else detail.get('stock')
        }
    }

def generate_comparison_card(
    items,
    output_path,
    parent_title="เปรียบเทียบสเปกและฟังก์ชันแต่ละรุ่น",
    shop_name="MEGATOOL"
):
    from app.ktw_service import get_product_detail, extract_product_images

    CANVAS_SIZE = 1200
    canvas = Image.new("RGBA", (CANVAS_SIZE, CANVAS_SIZE), (255, 255, 255, 255))
    draw = ImageDraw.Draw(canvas)

    BORDER_W = 16
    draw.rectangle([0, 0, CANVAS_SIZE - 1, CANVAS_SIZE - 1], outline=(239, 28, 37, 255), width=BORDER_W)

    font_title = load_font("leelawdb.ttf", 34)
    font_sub = load_font("leelawdb.ttf", 20)
    font_model = load_font("leelawdb.ttf", 20)
    font_model_sub = load_font("leelawdb.ttf", 20)
    font_price = load_font("tahomabd.ttf", 26)
    font_label = load_font("leelawdb.ttf", 20)
    font_val = load_font("leelawdb.ttf", 18)
    font_footer = load_font("leelawdb.ttf", 19)

    # 1. Header (y: 30 to 115)
    header_box = [30, 30, CANVAS_SIZE - 30, 115]
    draw.rounded_rectangle(header_box, radius=18, fill=(15, 23, 42, 255))

    # Clean shop name: remove STORE
    clean_shop_name = re.sub(r'\s*STORE\s*$', '', str(shop_name), flags=re.IGNORECASE).strip()
    shop_str = clean_shop_name
    sb = font_sub.getbbox(shop_str)
    sw = sb[2] - sb[0]
    draw.text((CANVAS_SIZE - 70 - sw, 60), shop_str, font=font_sub, fill=(249, 115, 22, 255))

    # Format concise clean title: e.g. [POLO แท้ 100%] ตารางเปรียบเทียบเครื่องฉีดน้ำแรงดันสูง
    clean_raw = re.sub(r'[\U00010000-\U0010ffff]|[\u2600-\u27bf]', '', str(parent_title)).strip()
    brand_match = re.search(r'\[(.*?)\]', clean_raw)
    if brand_match:
        brand_tag = f"[{brand_match.group(1)}]"
    else:
        first_brand = items[0].get('brand') if items else 'POLO'
        brand_tag = f"[{first_brand} แท้ 100%]" if first_brand else "[ของแท้ 100%]"

    combined_text = clean_raw + ' ' + ' '.join([i.get('name', '') for i in items])
    if 'เครื่องฉีดน้ำ' in combined_text:
        clean_parent_title = f"{brand_tag} ตารางเปรียบเทียบเครื่องฉีดน้ำแรงดันสูง"
    elif 'เครื่องเจียร์' in combined_text or 'ลูกหมู' in combined_text:
        clean_parent_title = f"{brand_tag} ตารางเปรียบเทียบเครื่องเจียร์"
    elif 'สว่าน' in combined_text:
        clean_parent_title = f"{brand_tag} ตารางเปรียบเทียบสว่านไฟฟ้า / สว่านโรตารี่"
    elif 'ปั๊มจุ่ม' in combined_text or 'ไดโว่' in combined_text:
        clean_parent_title = f"{brand_tag} ตารางเปรียบเทียบปั๊มจุ่ม / ปั๊มแช่"
    elif 'เครื่องตัดหญ้า' in combined_text:
        clean_parent_title = f"{brand_tag} ตารางเปรียบเทียบเครื่องตัดหญ้า"
    elif 'ตู้เชื่อม' in combined_text or 'เครื่องเชื่อม' in combined_text:
        clean_parent_title = f"{brand_tag} ตารางเปรียบเทียบเครื่องเชื่อมไฟฟ้า"
    else:
        short_name = re.sub(r'\[.*?\]', '', clean_raw).strip()
        words = short_name.split()
        tool_name = ' '.join(words[:3]) if words else 'สินค้าคุณภาพ'
        clean_parent_title = f"{brand_tag} ตารางเปรียบเทียบ{tool_name}"

    # Dynamic scaling for title to ensure it fits perfectly without truncation
    max_title_w = (CANVAS_SIZE - 70 - sw) - 80
    cur_font_title = font_title
    tb = cur_font_title.getbbox(clean_parent_title)
    tw = tb[2] - tb[0]
    if tw > max_title_w:
        scaled_size = max(22, int(34 * max_title_w / tw))
        cur_font_title = load_font("leelawdb.ttf", scaled_size)
        tb = cur_font_title.getbbox(clean_parent_title)
        tw = tb[2] - tb[0]

    draw.text((60, 42 + (34 - (tb[3] - tb[1])) // 2), clean_parent_title, font=cur_font_title, fill=(255, 255, 255, 255))
    draw.text((60, 82), "ตารางเปรียบเทียบสเปกเพื่อให้คุณเลือกรุ่นที่ตอบโจทย์งานที่สุด", font=font_sub, fill=(203, 213, 225, 255))

    processed_items = []
    all_spec_keys = []
    preferred_order = [
        'ตำแหน่งสวิตช์', 'แรงดันสูงสุด', 'กำลังมอเตอร์', 'ประเภทมอเตอร์', 'ระบบตัดการทำงาน',
        'ขนาดใบตัด/เจียร์', 'ความเร็วรอบ', 'อัตราการไหลของน้ำ', 'ความยาวสายฉีด',
        'ความยาวสายไฟ', 'น้ำหนักตัวเครื่อง'
    ]

    for item in items[:4]:
        sku = item.get('sku')
        detail = get_product_detail(sku)
        specs = extract_key_specs(detail)
        raw_w = (detail.get('warrenty') or detail.get('warranty')) if detail else None
        cleaned_w = clean_warranty(raw_w)
        
        for k in specs.keys():
            if k not in all_spec_keys:
                all_spec_keys.append(k)
        
        # Reliable Image Fetching: use extract_product_images if available
        img_url = item.get('image') or item.get('selected_image')
        if detail:
            imgs = extract_product_images(detail)
            if imgs:
                img_url = imgs[0]
        
        thumb_im = None
        if img_url:
            raw_im = None
            try:
                raw_im = fetch_image_safe(img_url)
                trimmed = trim_white_space(raw_im)
                if trimmed is raw_im:
                    thumb_im = trimmed.copy()
                else:
                    thumb_im = trimmed
                if max(thumb_im.size) > 420:
                    thumb_im.thumbnail((420, 420), Image.Resampling.LANCZOS)
            except Exception as e:
                print(f"Error fetching thumb for {sku}:", e)
            finally:
                if raw_im is not None:
                    try:
                        raw_im.close()
                    except Exception:
                        pass

        raw_name = item.get('name') or item.get('raw_name') or item.get('opt_name') or (detail.get('name') if detail else sku)
        model_code, model_sub = extract_model_label(raw_name, sku, detail=detail)

        raw_price = item.get('price') or item.get('sale_price') or 0
        try:
            parsed_price = float(str(raw_price).replace(',', '').replace('฿', '').strip())
        except Exception:
            parsed_price = 0.0

        processed_items.append({
            'sku': sku,
            'name': raw_name,
            'model_code': model_code,
            'model_sub': model_sub,
            'price': parsed_price,
            'specs': specs,
            'warranty': cleaned_w,
            'thumb': thumb_im
        })

    # Sort specs by preferred order (Exclude 'กำลังไฟฟ้า', include 'ระบบตัดการทำงาน' and 'น้ำหนักตัวเครื่อง')
    all_spec_keys = [k for k in all_spec_keys if k != 'กำลังไฟฟ้า']
    ordered_keys = [k for k in preferred_order if k in all_spec_keys and k != 'กำลังไฟฟ้า']
    for k in all_spec_keys:
        if k not in ordered_keys and k != 'กำลังไฟฟ้า':
            ordered_keys.append(k)
    ordered_keys = ordered_keys[:7]

    if not ordered_keys:
        ordered_keys = ['กำลังไฟฟ้า', 'ความเร็วรอบ / แรงดัน', 'ขนาด / ความจุ', 'น้ำหนักตัวเครื่อง']

    tbl_top = 135
    tbl_bottom = 1115
    tbl_left = 30
    tbl_right = CANVAS_SIZE - 30
    tbl_w = tbl_right - tbl_left

    label_col_w = 260
    num_models = max(1, len(processed_items))
    model_col_w = (tbl_w - label_col_w) // num_models

    draw.rounded_rectangle([tbl_left, tbl_top, tbl_right, tbl_bottom], radius=16, fill=(255, 255, 255, 255), outline=(226, 232, 240, 255), width=2)

    thumb_row_h = 290
    draw.rounded_rectangle([tbl_left, tbl_top, tbl_right, tbl_top + thumb_row_h], radius=16, fill=(248, 250, 252, 255))
    draw.line([tbl_left, tbl_top + thumb_row_h, tbl_right, tbl_top + thumb_row_h], fill=(226, 232, 240, 255), width=2)

    draw.text((tbl_left + 25, tbl_top + 115), "เปรียบเทียบ", font=font_title, fill=(30, 41, 59, 255))
    draw.text((tbl_left + 25, tbl_top + 160), "สเปกแต่ละรุ่น", font=font_label, fill=(100, 116, 139, 255))

    for idx, m in enumerate(processed_items):
        col_x = tbl_left + label_col_w + (idx * model_col_w)
        draw.line([col_x, tbl_top, col_x, tbl_bottom], fill=(226, 232, 240, 255), width=2)

        # 1. Product Thumbnail
        if m['thumb']:
            tw, th = m['thumb'].size
            max_th = 135
            scale = min((model_col_w - 35) / tw, max_th / th)
            new_w = int(tw * scale)
            new_h = int(th * scale)
            r_im = m['thumb'].resize((new_w, new_h), Image.Resampling.LANCZOS)
            px = col_x + (model_col_w - new_w) // 2
            py = tbl_top + 12 + (max_th - new_h) // 2
            canvas.paste(r_im, (px, py), r_im)

        # 2. Model Code Tag (Line 1: Bold Model Name Pill)
        m_code = m['model_code']
        pill_w = min(model_col_w - 16, 220)
        pill_x1 = col_x + (model_col_w - pill_w) // 2
        pill_y1 = tbl_top + 155
        draw.rounded_rectangle([pill_x1, pill_y1, pill_x1 + pill_w, pill_y1 + 32], radius=8, fill=(234, 88, 12, 255))
        
        cur_font_model = font_model
        nb = cur_font_model.getbbox(m_code)
        nw = nb[2] - nb[0]
        if nw > pill_w - 16:
            scaled_size = max(12, int(20 * (pill_w - 20) / nw))
            cur_font_model = load_font("leelawdb.ttf", scaled_size)
            nb = cur_font_model.getbbox(m_code)
            nw = nb[2] - nb[0]
        draw.text((pill_x1 + (pill_w - nw) // 2, pill_y1 + (32 - (nb[3] - nb[1])) // 2), m_code, font=cur_font_model, fill=(255, 255, 255, 255))

        # Line 2: Subtitle / Spec tag (Enlarged & Highlighted in Red Badge as requested)
        if m['model_sub']:
            sub_text = m['model_sub'].strip('()[]')
            sb = font_model_sub.getbbox(sub_text)
            sw = sb[2] - sb[0]
            sh = sb[3] - sb[1]
            
            badge_w = min(model_col_w - 20, sw + 26)
            badge_h = 30
            badge_x = col_x + (model_col_w - badge_w) // 2
            badge_y = tbl_top + 194
            
            # Highlight badge: soft red background with subtle red border
            draw.rounded_rectangle(
                [badge_x, badge_y, badge_x + badge_w, badge_y + badge_h],
                radius=6,
                fill=(254, 242, 242, 255),
                outline=(248, 113, 113, 255),
                width=1
            )
            cur_font_sub = font_model_sub
            if sw > badge_w - 12:
                scaled_sub_size = max(12, int(20 * (badge_w - 14) / sw))
                cur_font_sub = load_font("leelawdb.ttf", scaled_sub_size)
                sb = cur_font_sub.getbbox(sub_text)
                sw = sb[2] - sb[0]
                sh = sb[3] - sb[1]
                
            draw.text(
                (badge_x + (badge_w - sw) // 2, badge_y + (badge_h - sh) // 2 - 1),
                sub_text,
                font=cur_font_sub,
                fill=(220, 38, 38, 255)
            )

        # Price (only draw if price > 0, otherwise skip cleanly without showing an empty '-' dash)
        if m['price'] and m['price'] > 0:
            price_str = f"฿{m['price']:,.0f}"
            pb = font_price.getbbox(price_str)
            pw = pb[2] - pb[0]
            draw.text((col_x + (model_col_w - pw) // 2, tbl_top + 235), price_str, font=font_price, fill=(239, 28, 37, 255))

    rows_h = (tbl_bottom - (tbl_top + thumb_row_h))
    row_count = len(ordered_keys) + 1
    row_h = rows_h // row_count

    for r_idx, key in enumerate(ordered_keys):
        ry1 = tbl_top + thumb_row_h + (r_idx * row_h)
        ry2 = ry1 + row_h
        
        # Check if values in this row are DIFFERENT across models (key differentiator!)
        row_vals = [m['specs'].get(key, "-") for m in processed_items]
        non_empty_vals = [v for v in row_vals if v and v != "-"]
        is_diff_row = len(set(non_empty_vals)) > 1
        
        if is_diff_row:
            bg_color = (254, 242, 242, 255)
        else:
            bg_color = (255, 255, 255, 255) if r_idx % 2 == 0 else (248, 250, 252, 255)
            
        draw.rectangle([tbl_left + 2, ry1, tbl_right - 2, ry2], fill=bg_color)
        draw.line([tbl_left, ry2, tbl_right, ry2], fill=(226, 232, 240, 255), width=1)

        label_color = (220, 38, 38, 255) if is_diff_row else (51, 65, 85, 255)
        draw.text((tbl_left + 25, ry1 + (row_h - 22) // 2), f"• {key}", font=font_label, fill=label_color)

        for idx, m in enumerate(processed_items):
            col_x = tbl_left + label_col_w + (idx * model_col_w)
            val = m['specs'].get(key, "-")
            
            # Dynamic fitting: do not arbitrarily cut with len > 28
            max_val_w = model_col_w - 20
            cur_font_val = font_val
            vb = cur_font_val.getbbox(val)
            vw = vb[2] - vb[0]
            
            # If text is wider than column, scale down font first so full text is visible
            if vw > max_val_w:
                scaled_size = max(13, int(20 * (max_val_w - 8) / vw))
                cur_font_val = load_font("leelawdb.ttf", scaled_size)
                vb = cur_font_val.getbbox(val)
                vw = vb[2] - vb[0]
                
            # Only truncate if it still exceeds after scaling down to minimum size (fix infinite loop!)
            if vw > max_val_w and len(val) > 4:
                base_val = val
                cut = len(base_val) - 2
                while cut >= 2 and vw > max_val_w:
                    val = base_val[:cut] + ".."
                    vb = cur_font_val.getbbox(val)
                    vw = vb[2] - vb[0]
                    cut -= 1
                    
            val_color = (220, 38, 38, 255) if is_diff_row else (15, 23, 42, 255)
            vh = vb[3] - vb[1]
            draw.text((col_x + (model_col_w - vw) // 2, ry1 + (row_h - vh) // 2 - 1), val, font=cur_font_val, fill=val_color)

    last_ry1 = tbl_top + thumb_row_h + (len(ordered_keys) * row_h)
    draw.rectangle([tbl_left + 2, last_ry1, tbl_right - 2, tbl_bottom - 2], fill=(241, 245, 249, 255))
    has_any_warranty = any(bool(m.get('warranty')) for m in processed_items)
    row_footer_label = "• การรับประกันศูนย์" if has_any_warranty else "• มาตรฐานสินค้า"
    draw.text((tbl_left + 25, last_ry1 + (row_h - 22) // 2), row_footer_label, font=font_label, fill=(51, 65, 85, 255))
    for idx, m in enumerate(processed_items):
        col_x = tbl_left + label_col_w + (idx * model_col_w)
        w_text = (m.get('warranty') or "-") if has_any_warranty else "ของแท้ 100%"
        cur_w_font = font_val
        wb = cur_w_font.getbbox(w_text)
        ww = wb[2] - wb[0]
        if ww > model_col_w - 20:
            scaled_w_size = max(13, int(20 * (model_col_w - 28) / ww))
            cur_w_font = load_font("leelawdb.ttf", scaled_w_size)
            wb = cur_w_font.getbbox(w_text)
            ww = wb[2] - wb[0]
        wh = wb[3] - wb[1]
        draw.text((col_x + (model_col_w - ww) // 2, last_ry1 + (row_h - wh) // 2 - 1), w_text, font=cur_w_font, fill=(16, 185, 129, 255) if w_text != "-" else (148, 163, 184, 255))

    for idx in range(num_models):
        col_x = tbl_left + label_col_w + (idx * model_col_w)
        draw.line([col_x, tbl_top + thumb_row_h, col_x, tbl_bottom], fill=(226, 232, 240, 255), width=2)

    footer_box = [30, 1130, CANVAS_SIZE - 30, 1175]
    draw.rounded_rectangle(footer_box, radius=12, fill=(241, 245, 249, 255))
    footer_text = f"{clean_shop_name} • สินค้าของแท้ 100% พร้อมจัดส่งด่วน • มีศูนย์บริการรองรับมาตรฐานสากล"
    ft_b = font_footer.getbbox(footer_text)
    ft_w = ft_b[2] - ft_b[0]
    draw.text(((CANVAS_SIZE - ft_w) // 2, 1142), footer_text, font=font_footer, fill=(71, 85, 105, 255))

    for m in processed_items:
        t_im = m.get('thumb')
        if t_im is not None and hasattr(t_im, 'close'):
            try:
                t_im.close()
            except Exception:
                pass
            m['thumb'] = None

    with PIL_RENDER_SEMAPHORE:
        rgb_small = canvas.convert('RGB')
        try:
            canvas.close()
        except Exception:
            pass
        if rgb_small.size != (2400, 2400):
            final_comp = rgb_small.resize((2400, 2400), Image.Resampling.LANCZOS)
            rgb_small.close()
        else:
            final_comp = rgb_small
        try:
            _save_jpeg_atomic(final_comp, output_path, quality=95)
        finally:
            try:
                final_comp.close()
            except Exception:
                pass
    gc.collect()
    _trim_linux_heap()
    return output_path
