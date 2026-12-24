#!/usr/bin/env python3
"""Bangun halaman minishop dari ledger: produk yang punya video YouTube.

Sumber: state/lazada_yt_ledger.jsonl (unggahan) + state/lazada_bot_ledger.jsonl (data produk).
Foto produk diunduh dari Telegram (file_id) ke minishop/assets/; kalau tidak ada,
pakai thumbnail YouTube. Output: minishop/index.html (atomik).
Dipanggil cron rebuild tiap 20 menit via scripts/minishop_build.sh.
"""
import html
import json
import os
import re
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = str(Path(__file__).resolve().parent.parent)
MINI_DIR = Path(BASE)
ASSETS = MINI_DIR / "assets"
YT = os.path.join(BASE, "state", "lazada_yt_ledger.jsonl")
BOT = os.path.join(BASE, "state", "lazada_bot_ledger.jsonl")
DISCOVERY = os.path.join(BASE, "state", "lazada_discovery_ledger.jsonl")
EXTRA = os.path.join(BASE, "state", "lazada_yt_extra_ledger.jsonl")
OUT = MINI_DIR / "index.html"
ENV = os.path.join(BASE, ".env")
VIEWS_CACHE = os.path.join(BASE, "state", "minishop_views.json")
FEED = os.path.join(BASE, "state", "lazada_feed_snapshot.json")
VIEW_TTL = 6 * 3600
FEED_MAX_AGE = 26 * 3600
TARGET = 11
_FEED_CACHE = None
POOL = os.path.join(BASE, "state", "minishop_feed_pool.json")
CATALOG = os.path.join(BASE, "state", "minishop_catalog.json")
ACCESSTRADE_LEDGER = os.path.join(BASE, "state", "accesstrade_bot_ledger.jsonl")
ACCESSTRADE_FEED = os.path.join(BASE, "state", "accesstrade_feed_items.json")
STATE_QUALITY = os.path.join(BASE, "state", "minishop_quality.json")
EXCLUDE_PIDS = {"52210425631"}
NON_PRODUCT_NAME = re.compile(
    r"\b(lakban|selotip|bubble[\s-]*wrap|bubblewrap|packing[\s-]*tape|tape[\s-]*packing|seal[\s-]*tape|stretch[\s-]*(?:film|wrap)|polymailer|poly[\s-]*mailer)\b",
    re.I,
)
CAT_MAP = {
    "3509": "Kecantikan & Perawatan",
    "62541004": "Fashion & Aksesoris",
    "62540802": "Fashion & Aksesoris",
    "62188201": "Fashion & Aksesoris",
    "62541201": "Fashion & Aksesoris",
    "62540402": "Fashion & Aksesoris",
    "42062201": "Rumah, Dapur & Elektronik",
    "3297": "Rumah, Dapur & Elektronik",
    "332": "Fashion & Aksesoris",
    "11949": "Fashion & Aksesoris",
    "7229": "Bayi, Mainan & Buku",
    "13386": "Bayi, Mainan & Buku",
    "13361": "Bayi, Mainan & Buku",
    "16332": "Rumah, Dapur & Elektronik",
    "16336": "Rumah, Dapur & Elektronik",
    "16333": "Rumah, Dapur & Elektronik",
    "10100869": "Kesehatan & Makanan",
    "9645": "Kesehatan & Makanan",
    "6970": "Lainnya",
    "15820": "Lainnya",
}
CAT_ORDER = [
    "Kecantikan & Perawatan",
    "Fashion & Aksesoris",
    "Rumah, Dapur & Elektronik",
    "Kesehatan & Makanan",
    "Bayi, Mainan & Buku",
    "Lainnya",
]
# feed akun afiliasi (AccessTrade/Shopee) belum membawa categoryL1
CAT_PID_OVERRIDES = {
    "1835009883": "3509",
    "14776749929": "3509",
    "57219899921": "3509",
    "23904494379": "3509",
    "28169257360": "3509",
    "40054818179": "3509",
    "49508792101": "3509",
    "51458316235": "3509",
    "27313579195": "3509",
    "18855140762": "62541004",
    "8681088332": "62541004",
}
POOL_REFRESH = 20 * 60
POOL_MAX_AGE = 2 * 3600
MAIN_SIZE = 2000  # naik; batas sebenarnya tetap rotasi GitHub 99%
PAGE_SIZE = 50
# GitHub Pages: site published maks 1 GB; repo source recommended 1 GB.
# 99% dipakai sebagai ambang rotasi, supaya tidak kena batas penuh.
GITHUB_LIMIT_BYTES = int(os.environ.get("MINISHOP_GITHUB_LIMIT_BYTES", 1_000_000_000))
GITHUB_TRIM_RATIO = 0.99
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def read_jsonl(path):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    return rows


def rupiah(v):
    try:
        return "Rp" + f"{int(v):,}".replace(",", ".")
    except Exception:
        return "Harga lihat di Lazada"


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def feed_data():
    """Snapshot feed Lazada, di-cache satu proses build."""
    global _FEED_CACHE
    if _FEED_CACHE is None:
        try:
            with open(FEED, encoding="utf-8") as f:
                _FEED_CACHE = json.load(f)
        except Exception:
            _FEED_CACHE = {}
        if not isinstance(_FEED_CACHE, dict):
            _FEED_CACHE = {}
    return _FEED_CACHE


def feed_fresh():
    """(fresh?, umur jam). Feed basi = jangan pakai untuk swap stok."""
    try:
        age = time.time() - os.path.getmtime(FEED)
    except OSError:
        return False, None
    return age <= FEED_MAX_AGE, age / 3600


def feed_stock_ok(e):
    """True = aman, False = habis, None = data tidak ada."""
    if not isinstance(e, dict):
        return None
    if e.get("outOfStock"):
        return False
    s = e.get("stock")
    if s is None:
        return True
    try:
        return int(s) > 0
    except Exception:
        return True


def notify(text):
    """Kirim notifikasi Telegram singkat; gagal tidak menggagalkan build."""
    token = env_value("TG_AFF_BOT_TOKEN")
    chat = env_value("TG_AFF_CHAT_ID")
    if not token or not chat:
        return
    try:
        data = urllib.parse.urlencode(
            {"chat_id": chat, "text": text[:4000]}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        urllib.request.urlopen(req, timeout=15)
    except Exception:
        pass


def sumber_berita(text, pool, sumber_map):
    """Tambah label sumber kalau teks memakai nama produk yang dikenal."""
    best_pid, best_len = None, 0
    for pid, it in pool.items():
        nm = str(it["b"].get("nama") or it["f"].get("productName") or "")
        if nm and len(nm) > best_len and nm in text:
            best_pid, best_len = pid, len(nm)
    if not best_pid:
        return text
    src = sumber_map.get(str(best_pid))
    return f"{text} — {src}" if src else text


def maybe_notify_stale(age_h):
    """Peringatan feed basi maksimal sekali per 24 jam."""
    p = os.path.join(BASE, "state", "minishop_stale_notified.json")
    last = read_json(p, {})
    if time.time() - float(last.get("ts") or 0) < 86400:
        return
    write_json(p, {"ts": time.time()})
    umur = f"{age_h:.1f}" if isinstance(age_h, (int, float)) else "?"
    notify(f"Minishop: feed Lazada umur {umur} jam; swap stok dibatalkan.")


def video_id_of(u):
    vid = str(u.get("video_id") or "")
    if vid:
        return vid
    m = re.search(r"(?:youtu\.be/|v=|embed/)([\w-]{11})", str(u.get("url") or ""))
    return m.group(1) if m else ""


def fetch_views(vid):
    try:
        out = subprocess.run(
            ["curl", "-s", "-L", "--max-time", "15", "-A", UA,
             f"https://www.youtube.com/watch?v={vid}"],
            capture_output=True, text=True, timeout=20,
        ).stdout
        m = re.search(r'"viewCount":"([0-9]+)"', out)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def load_views(vids):
    cache = read_json(VIEWS_CACHE, {})
    if not isinstance(cache, dict):
        cache = {}
    now = time.time()
    for vid in vids:
        entry = cache.get(vid)
        if (isinstance(entry, dict) and entry.get("views") is not None
                and now - float(entry.get("ts") or 0) < VIEW_TTL):
            continue
        v = fetch_views(vid)
        if v is not None:
            cache[vid] = {"views": v, "ts": now}
    write_json(VIEWS_CACHE, cache)
    return {vid: (cache.get(vid, {}).get("views")) for vid in vids}


def env_value(name):
    """Baca satu nilai .env. Tidak pernah dicetak."""
    try:
        with open(ENV, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == name:
                    return v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return ""


def bot_token():
    """Baca TELEGRAM_BOT_TOKEN dari .env. Nilainya tidak pernah dicetak."""
    return env_value("TELEGRAM_BOT_TOKEN")


def get_bytes(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def image_ext(data):
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def image_size(path):
    """(width, height) dari header JPEG/PNG; (0, 0) kalau tidak terbaca."""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
        if head[:3] == b"\xff\xd8\xff":
            with open(path, "rb") as f:
                f.seek(2)
                while True:
                    b = f.read(2)
                    if len(b) < 2:
                        return (0, 0)
                    if b[0] != 0xFF:
                        continue
                    m = b[1]
                    if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                             0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        f.read(3)
                        return struct.unpack(">HH", f.read(4))
                    ln = struct.unpack(">H", f.read(2))[0]
                    f.seek(ln - 2, 1)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
    except Exception:
        pass
    return (0, 0)


def save_bytes(dest, data):
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def existing_asset(prefix):
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        p = ASSETS / f"{prefix}{ext}"
        try:
            if p.is_file() and p.stat().st_size > 2000:
                return p
        except OSError:
            pass
    return None


def tg_file_url(file_id, token):
    if not token or not file_id:
        return None
    q = urllib.parse.quote(str(file_id), safe="")
    try:
        data = json.loads(get_bytes(f"https://api.telegram.org/bot{token}/getFile?file_id={q}", 20))
        path = data.get("result", {}).get("file_path")
        if not path:
            return None
        return f"https://api.telegram.org/file/bot{token}/{path}"
    except Exception:
        return None


def feed_picture_urls(pid, snap=None):
    """URL foto produk dari feed (snapshot atau pool); utamakan non-catalog."""
    if snap is None:
        snap = feed_data()
    e = snap.get(str(pid)) if isinstance(snap, dict) else None
    # support keduanya: entri feed mentah atau wrapper {"b","f","video"}
    if isinstance(e, dict) and isinstance(e.get("f"), dict):
        e = e["f"]
    if not isinstance(e, dict):
        return []
    pics = e.get("pictures") or []
    if not pics or not pics[0]:
        return []
    url = str(pics[0])
    out = [url]
    if url.endswith("-catalog.jpg"):
        out.insert(0, url[:-len("-catalog.jpg")] + ".jpg")
    return out


def product_photo(pid, file_id, token, vid="", pool_items=None):
    """Foto produk: feed/pool dulu (URL langsung), fallback Telegram. None kalau tak ada."""
    snap_early = pool_items if pool_items is not None else feed_data()
    for u in feed_picture_urls(pid, snap_early):
        if u.startswith(("http://", "https://")):
            return u
    p = existing_asset(f"prod-{pid}")
    if p:
        # foto feed Lazada kadang cuma versi kecil (<200px); pakai thumbnail video
        if vid and min(image_size(p)) < 200:
            yt = video_thumb(vid)
            if yt and min(image_size(yt)) > min(image_size(p)):
                try:
                    os.remove(p)
                except OSError:
                    pass
                return yt
        return p
    urls = []
    snap = pool_items if pool_items is not None else feed_data()
    for u in feed_picture_urls(pid, snap):
        urls.append(u)
    if file_id and token:
        u = tg_file_url(file_id, token)
        if u:
            urls.append(u)
    for url in urls:
        try:
            data = get_bytes(url, 25)
        except Exception:
            continue
        if len(data) < 2000:
            continue
        if data[4:8] == b"ftyp":  # video, bukan foto
            continue
        ext = image_ext(data)
        if not ext:
            continue
        dest = ASSETS / f"prod-{pid}{ext}"
        save_bytes(dest, data)
        # foto feed Lazada kadang cuma versi kecil (<200px); pakai thumbnail video
        if vid and min(image_size(dest)) < 200:
            yt = video_thumb(vid)
            if yt and min(image_size(yt)) > min(image_size(dest)):
                try:
                    os.remove(dest)
                except OSError:
                    pass
                return yt
        return dest
    return None


def video_thumb(vid):
    p = ASSETS / f"vid-{vid}.jpg"
    if p.exists() and p.stat().st_size > 5000:
        return p
    for q in ("maxresdefault", "hqdefault", "mqdefault", "default"):
        try:
            data = get_bytes(f"https://i.ytimg.com/vi/{vid}/{q}.jpg", 15)
        except Exception:
            continue
        if len(data) > 5000 and data[:3] == b"\xff\xd8\xff":
            save_bytes(p, data)
            return p
    return None


def price_html(b):
    harga = b.get("harga")
    try:
        harga = int(harga)
    except Exception:
        harga = 0
    harga_asli = None
    for k in ("harga_asli", "harga_lama", "list_price", "original_price", "price_original"):
        v = b.get(k)
        if v:
            try:
                harga_asli = int(v)
            except Exception:
                harga_asli = None
            break
    if harga_asli and harga_asli > harga:
        return f'<s>{html.escape(rupiah(harga_asli))}</s> {html.escape(rupiah(harga))}'
    return html.escape(rupiah(harga))


def img_src(img):
    s = str(img)
    if s.startswith(("http://", "https://")):
        return html.escape(s, quote=True)
    return html.escape(os.path.relpath(s, str(MINI_DIR)), quote=True)


def card_html(b, vid, img, video_url, eager=False, badge=None):
    name = html.escape(str(b.get("nama") or "Produk"))
    pid_attr = html.escape(str(b.get("pid") or ""), quote=True)
    if img:
        load = "eager" if eager else "lazy"
        fetch = ' fetchpriority="high"' if eager else ""
        inner = f'<img src="{img_src(img)}" alt="{name}" loading="{load}" decoding="async"{fetch}>'
    else:
        inner = '<div class="thumb-empty">Tanpa foto</div>'
    badge_html = ""
    if badge:
        cls = "badge red" if badge == "Terlaris" else "badge"
        badge_html = f'<span class="{cls}">{html.escape(badge)}</span>'
    if vid and video_url:
        thumb = (
            f'<a class="thumb" href="{html.escape(video_url, quote=True)}" '
            f'data-video-id="{html.escape(str(vid), quote=True)}" '
            f'target="_blank" rel="noopener" '
            f'aria-label="Tonton video: {name}">{inner}{badge_html}'
            '<span class="play"><span aria-hidden="true">▶</span> Tonton</span></a>'
        )
    else:
        thumb = f'<div class="thumb">{inner}{badge_html}</div>'
    return (
        f'  <article class="card" data-pid="{pid_attr}" '
        f'data-name="{html.escape(str(b.get("nama") or "Produk"), quote=True)}">\n'
        f'    {thumb}\n'
        '    <div class="card-body">\n'
        f'      <h2>{name}</h2>\n'
        f'      <p class="price">{price_html(b)}</p>\n'
        '      <div class="buy-links">\n'
        f'{buttons_html(b)}\n'
        '      </div>\n'
        '    </div>\n'
        '  </article>'
    )


def hero_html(b, vid, img, video_url, eager=True):
    name = html.escape(str(b.get("nama") or "Produk"))
    if img:
        load = "eager" if eager else "lazy"
        fetch = ' fetchpriority="high"' if eager else ""
        media = f'<img src="{img_src(img)}" alt="{name}" loading="{load}" decoding="async"{fetch}>'
    else:
        media = '<div class="hero-fallback">BARANG YUNIK</div>'
    video_btn = ""
    if vid and video_url:
        media += (
            f'<a class="play play-hero" href="{html.escape(video_url, quote=True)}" '
            f'data-video-id="{html.escape(str(vid), quote=True)}" '
            f'target="_blank" rel="noopener"><span aria-hidden="true">▶</span> Tonton video</a>'
        )
        video_btn = (
            f'<a class="text-link" href="{html.escape(video_url, quote=True)}" '
            f'data-video-id="{html.escape(str(vid), quote=True)}" '
            f'target="_blank" rel="noopener">'
            '<span aria-hidden="true">▶</span> Tonton video pembelian</a>'
        )
    return (
        '  <section class="hero">\n'
        f'    <div class="hero-media">{media}</div>\n'
        '    <div class="hero-body">\n'
        '      <p class="kicker">Pilihan</p>\n'
        f'      <h2>{name}</h2>\n'
        f'      <p class="price price-lg">{price_html(b)}</p>\n'
        '      <div class="buy-links">\n'
        f'{buttons_html(b, extra="btn-lg")}\n'
        '      </div>\n'
        f'      {video_btn}\n'
        '    </div>\n'
        '  </section>'
    )


CSS = """
:root{
  --red:#d02a2a; --red-dark:#b32323; --ink:#171717; --muted:#66665f;
  --line:#e7e7e2; --bg:#f4f4f1; --card:#ffffff; --radius:18px;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{
  margin:0;background:var(--bg);color:var(--ink);line-height:1.5;font-size:16px;
  font-family:system-ui,-apple-system,"Segoe UI",Roboto,Inter,Arial,sans-serif;
  -webkit-font-smoothing:antialiased;
}
img{max-width:100%}
.wrap{width:100%;max-width:1080px;margin:0 auto;padding:0 16px}
.site-header{background:#fff;border-bottom:1px solid var(--line)}
.header-inner{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding-top:16px;padding-bottom:14px;flex-wrap:wrap}
.brand{margin:0;font-size:18px;font-weight:800;letter-spacing:-.01em}
.brand span{color:var(--red)}
.tagline{margin:2px 0 0;font-size:13.5px;color:var(--muted)}
.header-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.btn.small{min-height:38px;padding:8px 12px;font-size:13px;border-radius:10px}
.pill{flex:0 0 auto;margin:0;font-size:11px;font-weight:700;color:#7a3b2e;
  background:#fdecea;border:1px solid #f6d2cc;border-radius:999px;padding:5px 9px}
main{padding:18px 0 44px}
.stats{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin:14px 0 2px}
@media(min-width:700px){.stats{grid-template-columns:repeat(4,1fr)}}
.stat{background:#fff;border:1px solid var(--line);border-radius:14px;padding:12px 14px}
.stat .n{font-size:22px;font-weight:900;color:var(--red);line-height:1.1}
.stat .l{font-size:11.5px;font-weight:700;color:var(--muted);margin-top:2px}
.hero{display:grid;grid-template-columns:1fr;gap:16px;background:var(--card);
  border:1px solid var(--line);border-radius:22px;padding:14px;
  box-shadow:0 12px 30px rgba(23,23,23,.06)}
@media(min-width:820px){
  .hero{grid-template-columns:1.05fr .95fr;align-items:center;padding:20px;gap:22px}
}
.hero-media{position:relative;margin:0;border-radius:16px;overflow:hidden;
  background:#fff;aspect-ratio:4/3}
.hero-media img{display:block;width:100%;height:100%;object-fit:cover}
.hero-fallback{display:grid;place-items:center;height:100%;min-height:220px;color:#fff;
  font-weight:800;background:linear-gradient(135deg,#d02a2a,#8f1d1d)}
.hero-body{padding:4px 4px 6px}
.kicker{margin:0;font-size:11.5px;font-weight:800;letter-spacing:.08em;
  text-transform:uppercase;color:var(--red)}
.hero h2{margin:6px 0 4px;font-size:clamp(20px,2.4vw,27px);line-height:1.22;
  letter-spacing:-.01em}
.price{margin:0;font-size:19px;font-weight:800}
.price s{font-weight:500;color:var(--muted);font-size:15px;margin-right:6px}
.price-lg{font-size:22px}
.meta{margin:2px 0 0;font-size:11.5px;color:var(--muted);display:flex;
  justify-content:space-between;gap:8px}
.sold{color:#0b7a3b;font-weight:700}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;
  background:var(--red);color:#fff;text-decoration:none;font-weight:700;font-size:15px;
  padding:13px 18px;border-radius:13px;min-height:48px;border:0;cursor:pointer}
.btn:hover{background:var(--red-dark)}
.btn-lg{width:100%;font-size:16px;margin-top:10px}
.buy-links{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.buy-links .btn{flex:1 1 160px;margin-top:0}
.buy-links .btn.soft{background:#fff;color:var(--ink);border:1px solid var(--line)}
.buy-links .btn.muted{background:#eee;color:var(--muted);cursor:default}
.buy-links .btn-lg{flex:1 1 180px}
@media(max-width:420px){.buy-links .btn{flex:1 1 100%}}
.text-link{display:inline-flex;align-items:center;gap:6px;margin-top:10px;color:#4b4b45;
  font-size:13.5px;font-weight:600;text-decoration:none;
  border-bottom:1px solid #cfcec7;align-self:flex-start}
.text-link:hover{color:var(--red);border-color:var(--red)}
.section-label{margin:26px 0 10px;font-size:12px;font-weight:800;letter-spacing:.08em;
  text-transform:uppercase;color:var(--muted)}
.all-link{margin:18px 0 0;text-align:center}
.all-link a{display:inline-flex;align-items:center;gap:6px;background:#fff;color:var(--ink);
  text-decoration:none;font-size:14px;font-weight:700;border:1px solid var(--line);
  border-radius:999px;padding:10px 16px}
.all-link a:hover{border-color:var(--red);color:var(--red)}
.back{margin:0 0 12px;font-size:14px}
.back a{color:#4b4b45;text-decoration:none;border-bottom:1px solid #cfcec7}
.back a:hover{color:var(--red);border-color:var(--red)}
.pager{display:flex;gap:8px;justify-content:center;margin:18px 0 0;flex-wrap:wrap}
.pager a,.pager span{border:1px solid var(--line);border-radius:999px;padding:7px 12px;
  text-decoration:none;font-size:13px;color:#4b4b45}
.pager .current{background:#171717;color:#fff;border-color:#171717}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}
@media(min-width:480px){.grid{gap:10px}}
@media(min-width:860px){.grid{grid-template-columns:repeat(3,1fr);gap:12px}}
@media(min-width:1120px){.grid{grid-template-columns:repeat(4,1fr);gap:12px}}
@media(max-width:479px){
  .card-body{padding:9px 10px 12px}
  .card h2{font-size:12.5px;min-height:2.6em}
  .card .price{font-size:14px}
  .card .btn{font-size:12px;padding:9px 10px;min-height:38px}
  .badge{font-size:9px;padding:4px 6px}
  .meta{font-size:10.5px}
}
section[id]{scroll-margin-top:64px}
.catnav{position:sticky;top:0;z-index:30;display:flex;gap:8px;overflow-x:auto;padding:10px 0;
  background:var(--bg);border-bottom:1px solid var(--line);scrollbar-width:none;-ms-overflow-style:none}
.catnav::-webkit-scrollbar{display:none}
.catnav a{flex:0 0 auto;white-space:nowrap;display:inline-flex;align-items:center;background:#fff;
  color:#4b4b45;text-decoration:none;font-size:13px;font-weight:700;border:1px solid var(--line);
  border-radius:999px;padding:9px 14px}
.catnav a:hover{border-color:var(--red);color:var(--red)}
.cat{margin-top:26px}
.cat-head{display:flex;align-items:baseline;justify-content:space-between;gap:10px;
  margin:0 0 10px;padding-bottom:8px;border-bottom:1px solid var(--line)}
.cat-head h2{margin:0;font-size:18px;letter-spacing:-.01em}
.cat-count{font-size:12px;color:var(--muted);white-space:nowrap}
.badge{position:absolute;left:10px;top:10px;z-index:2;display:inline-flex;align-items:center;
  background:rgba(23,23,23,.84);color:#fff;font-size:10px;font-weight:800;letter-spacing:.05em;
  text-transform:uppercase;padding:5px 8px;border-radius:999px}
.badge.red{background:var(--red)}
.card{display:flex;flex-direction:column;background:var(--card);
  border:1px solid var(--line);border-radius:var(--radius);overflow:hidden}
.thumb{position:relative;display:block;aspect-ratio:1/1;background:#111;overflow:hidden}
.thumb img{display:block;width:100%;height:100%;object-fit:cover;transition:transform .25s ease}
.card:hover .thumb img{transform:scale(1.04)}
.play{position:absolute;right:10px;bottom:10px;display:inline-flex;align-items:center;gap:5px;
  background:rgba(0,0,0,.72);color:#fff;text-decoration:none;font-size:11px;font-weight:700;
  padding:6px 9px;border-radius:999px;backdrop-filter:blur(4px)}
.play-hero{left:12px;bottom:12px;font-size:12.5px;padding:9px 12px;background:rgba(0,0,0,.78)}
.card-body{display:flex;flex-direction:column;gap:4px;padding:12px 13px 14px;flex:1}
.card h2{margin:0;font-size:14px;line-height:1.35;display:-webkit-box;
  -webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:2.7em}
.card .price{font-size:16px;margin-top:2px;color:var(--red)}
.card{transition:box-shadow .2s ease,transform .2s ease}
.card:hover{box-shadow:0 10px 24px rgba(23,23,23,.08);transform:translateY(-2px)}
.card .btn{width:100%;margin-top:8px;padding:11px 12px;font-size:13.5px;
  min-height:42px;border-radius:11px}
.buy-links{gap:6px}.buy-links .btn,.buy-links .btn-lg{flex:1 1 100%;width:auto;white-space:nowrap;font-size:12.5px;padding-left:8px;padding-right:8px}
.thumb-empty{display:grid;place-items:center;height:100%;color:#fff;font-size:13px;
  background:linear-gradient(135deg,#3a3a3a,#111)}
.video-dialog{border:0;padding:0;background:transparent;max-width:min(960px,92vw);width:100%}
.video-dialog::backdrop{background:rgba(0,0,0,.72)}
.video-dialog-box{position:relative;background:#111;border-radius:16px;overflow:hidden}
.video-frame{position:relative;aspect-ratio:16/9;background:#000}
.video-frame iframe{position:absolute;inset:0;width:100%;height:100%;border:0}
.video-close{position:absolute;right:10px;top:10px;z-index:2;width:38px;height:38px;border:0;
  border-radius:50%;background:rgba(0,0,0,.72);color:#fff;font-size:22px;line-height:1;cursor:pointer}
.video-close:hover{background:rgba(0,0,0,.9)}
.video-fallback{display:block;text-align:center;padding:12px 16px;color:#fff;text-decoration:none;
  font-size:14px;background:#111}
.video-fallback:hover{background:#1b1b1b}
@media(max-width:520px){.video-dialog{max-width:94vw}}
.site-footer{border-top:1px solid var(--line);background:#fff;padding:18px 0 28px}
.site-footer p{margin:0;font-size:12px;line-height:1.6;color:var(--muted)}
.searchbar{display:flex;align-items:center;gap:12px;margin:14px 0 4px}
.search-input{flex:1 1 auto;min-width:0;height:46px;border:1px solid var(--line);border-radius:12px;
  background:#fff;padding:0 14px;font:inherit;font-size:15px;color:var(--ink)}
.search-input:focus{outline:none;border-color:var(--red);box-shadow:0 0 0 3px rgba(208,42,42,.12)}
.search-status{font-size:12.5px;color:var(--muted);white-space:nowrap}
.search-empty{margin:18px 0;text-align:center;padding:28px 16px;background:#fff;border:1px solid var(--line);
  border-radius:16px;color:var(--muted)}
.is-hidden{display:none!important}
@media(max-width:520px){.searchbar{flex-wrap:wrap}.search-status{flex:1 1 100%}}
@media(prefers-reduced-motion:reduce){.thumb img{transition:none}}
"""

PAGE_HEAD = """<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mini Shop — BARANG YUNIK</title>
<meta name="description" content="Kumpulan produk pilihan dari BARANG YUNIK. Pesan lewat Lazada/Shopee sesuai tombol.">
<meta name="theme-color" content="#ffffff">
<meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
<style>
""" + CSS + """
</style>
</head>
<body>
<header class="site-header">
  <div class="wrap header-inner">
    <div class="brand-block">
      <p class="brand">BARANG <span>YUNIK</span></p>
      <p class="tagline">Dashboard produk pilihan</p>
    </div>
    <div class="header-actions">
      <a class="btn small" href="semua.html">Semua produk</a>
    </div>
  </div>
</header>
<main>
  <div class="wrap">
    <div class="searchbar" role="search">
      <input id="minishop-search" class="search-input" type="search" placeholder="Cari produk..." autocomplete="off" aria-label="Cari produk">
      <span class="search-status" id="search-status" role="status" aria-live="polite"></span>
    </div>
    <div class="search-empty" id="search-empty" hidden></div>
"""

FOOTER = r"""  </div>
</main>
<footer class="site-footer">
  <div class="wrap">
    <p>Mini shop.</p>
  </div>
</footer>
<dialog class="video-dialog" id="video-dialog" aria-label="Pemain video">
  <div class="video-dialog-box">
    <button type="button" class="video-close" id="video-close" aria-label="Tutup video">×</button>
    <div class="video-frame">
      <iframe id="video-iframe" title="Video produk" src="about:blank"
        allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share"
        allowfullscreen></iframe>
    </div>
    <a class="video-fallback" id="video-fallback" href="#" target="_blank" rel="noopener">Buka di YouTube</a>
  </div>
</dialog>
<script>
(function () {
  var input = document.getElementById('minishop-search');
  if (!input) return;
  var cards = Array.prototype.slice.call(document.querySelectorAll('.card'));
  var cats = Array.prototype.slice.call(document.querySelectorAll('.cat'));
  var status = document.getElementById('search-status');
  var empty = document.getElementById('search-empty');
  var total = cards.filter(function (c) { return c.closest('.cat'); }).length;

  function apply() {
    var q = input.value.trim();
    var terms = q ? q.toLowerCase().split(/\s+/) : [];
    var shown = 0;
    cards.forEach(function (card) {
      var cat = card.closest('.cat');
      var hay = ((card.getAttribute('data-name') || '') + ' ' +
                 (cat ? cat.getAttribute('data-cat') || '' : '')).toLowerCase();
      var hit = terms.every(function (t) { return hay.indexOf(t) !== -1; });
      card.classList.toggle('is-hidden', !hit);
      if (hit && cat) shown++;
    });
    cats.forEach(function (cat) {
      cat.classList.toggle('is-hidden', q !== '' && !cat.querySelector('.card:not(.is-hidden)'));
    });
    if (status) status.textContent = q ? (shown + ' dari ' + total + ' produk') : '';
    if (empty) {
      empty.hidden = !(q !== '' && shown === 0);
      if (q !== '' && shown === 0) {
        empty.textContent = 'Tidak ada produk untuk “' + q + '”.';
      }
    }
  }

  input.addEventListener('input', apply);
  input.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') { input.value = ''; apply(); }
  });
  apply();
})();
</script>
<script>
(function () {
  var dialog = document.getElementById('video-dialog');
  var iframe = document.getElementById('video-iframe');
  var fallback = document.getElementById('video-fallback');
  var close = document.getElementById('video-close');
  if (!dialog || !iframe || !close) return;
  close.addEventListener('click', function () { dialog.close(); });
  fallback.addEventListener('click', function () { dialog.close(); });
  dialog.addEventListener('close', function () { iframe.src = 'about:blank'; });
  dialog.addEventListener('click', function (e) { if (e.target === dialog) dialog.close(); });
  document.addEventListener('click', function (e) {
    var trigger = e.target.closest ? e.target.closest('[data-video-id]') : null;
    if (!trigger) return;
    var id = trigger.getAttribute('data-video-id');
    if (!id) return;
    e.preventDefault();
    if (typeof dialog.showModal !== 'function') {
      window.open(trigger.href, '_blank', 'noopener');
      return;
    }
    if (!dialog.open) dialog.showModal();
    iframe.src = 'https://www.youtube.com/embed/' + encodeURIComponent(id) + '?rel=0&autoplay=1';
    fallback.href = trigger.getAttribute('href') || ('https://youtu.be/' + id);
    dialog.setAttribute('aria-label', trigger.getAttribute('aria-label') || 'Pemain video');
  });
})();
</script>
</body>
</html>
"""


def ensure_pool():
    """Dipastikan feed pool segar (<20 menit); jalankan scraper bila perlu."""
    try:
        data = read_json(POOL, {})
    except Exception:
        data = {}
    items = data.get("items") if isinstance(data, dict) else None
    ts = float(data.get("ts") or 0) if isinstance(data, dict) else 0
    ledger_ts = 0
    for path in (BOT, DISCOVERY):
        try:
            ledger_ts = max(ledger_ts, os.path.getmtime(path))
        except OSError:
            pass
    if items and time.time() - ts < POOL_REFRESH and ledger_ts <= ts:
        return data, True
    try:
        r = subprocess.run(
            [sys.executable, os.path.join(BASE, "bin", "lazada_feed_pool.py")],
            capture_output=True, text=True, timeout=180,
        )
    except Exception as e:
        print(f"pool refresh error: {e}", file=sys.stderr)
        return data, bool(items)
    if r.returncode == 0:
        data = read_json(POOL, {})
        if data.get("items"):
            return data, True
    print("pool refresh gagal; pakai cache", file=sys.stderr)
    return data, bool(items)


def load_catalog():
    d = read_json(CATALOG, {})
    if not isinstance(d, dict):
        d = {}
    d.setdefault("selected", [])
    d.setdefault("removed", [])
    d.setdefault("seen", [])
    d.setdefault("initialized", False)
    return d


def save_catalog(d):
    write_json(CATALOG, d)


def build_pool(ledger, pool_items, yt_map):
    """Produk ledger yang punya data feed, stok >0, dan foto."""
    out = {}
    for pid, b in ledger.items():
        f = pool_items.get(pid)
        if not isinstance(f, dict):
            continue
        if f.get("outOfStock"):
            continue
        try:
            stock = int(f.get("stock") or 0)
        except Exception:
            stock = 0
        if stock <= 0:
            continue
        if not (f.get("pictures") or []):
            continue
        name = str(b.get("nama") or f.get("productName") or "")
        if NON_PRODUCT_NAME.search(name):
            continue
        out[pid] = {"b": b, "f": f, "video": yt_map.get(pid, "")}
    return out


def pool_stock(pool, pid):
    try:
        return int(pool[pid]["f"].get("stock") or 0)
    except Exception:
        return 0


def item_score(pid, pool):
    it = pool[pid]
    try:
        sales = int(it["f"].get("sales7d") or 0)
    except Exception:
        sales = 0
    try:
        comm = int(it["b"].get("komisi") or 0)
    except Exception:
        comm = 0
    return sales * 100 + comm + (5000 if it["video"] else 0)


def pid_name(pid, pool):
    it = pool.get(pid)
    if not it:
        return pid
    return str(it["b"].get("nama") or it["f"].get("productName") or pid)


def new_meta(pid, kind, now, cooldown_days):
    return {"pid": pid, "added": now, "kind": kind,
            "cool_until": now + cooldown_days * 86400,
            "out_since": 0, "out_hits": 0, "in_hits": 0}


def is_video(pid, pool):
    return bool(pool[pid]["video"])


def pick_evict(sel, pool, now, exclude=None):
    cands = [pid for pid in sel if pid in pool and pid != exclude]
    if not cands:
        return None
    # produk dengan video kita dilindungi selama ada non-video yang bisa dipilih
    non_video = [pid for pid in cands if not is_video(pid, pool)]
    base = non_video or cands
    eligible = [pid for pid in base if float(sel[pid].get("cool_until") or 0) <= now]
    use = eligible or base
    return min(use, key=lambda p: (item_score(p, pool), float(sel[p].get("added") or 0)))


def pick_replacement(pool, sel, rem, now):
    cands = [pid for pid in pool if pid not in sel and pid not in rem]
    if not cands:
        return None
    return max(cands, key=lambda p: item_score(p, pool))


def dir_size(path, skip_git=False):
    total = 0
    for root, dirs, files in os.walk(path):
        if skip_git:
            dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def stock_zero_pids(pool_items):
    """PID yang stoknya 0 / outOfStock, untuk dipakai reconcile."""
    out = set()
    for pid, f in pool_items.items():
        if not isinstance(f, dict):
            continue
        if f.get("outOfStock"):
            out.add(pid)
            continue
        try:
            stock = int(f.get("stock") or 0)
        except Exception:
            stock = 0
        if stock <= 0:
            out.add(pid)
    return out


def packaging_pids(pool_items):
    """PID bernama material kemasan/packing (lakban, bubble wrap, dll)."""
    out = set()
    for pid, f in pool_items.items():
        if not isinstance(f, dict):
            continue
        name = str(f.get("productName") or f.get("name") or f.get("nama") or "")
        if NON_PRODUCT_NAME.search(name):
            out.add(pid)
    return out


def trim_github_limit(sel, evicted, pool, now, changes):
    """Rotasi saat site/repo mendekati 99% dari 1 GB."""
    site = dir_size(MINI_DIR, skip_git=True)
    repo = dir_size(MINI_DIR)
    threshold = int(GITHUB_LIMIT_BYTES * GITHUB_TRIM_RATIO)
    warn = os.path.join(BASE, "state", "minishop_github_repo_warn")
    if site < threshold and repo < threshold:
        if os.path.exists(warn):
            try:
                os.remove(warn)
            except OSError:
                pass
        return
    if site >= threshold:
        # gambar masih ada sampai halaman baru ditulis; cleanup setelah build
        # memang membuang asset yang tidak dipakai.
        avg = site / max(1, len(sel))
        need = int((site - threshold) / avg) + 1
        need = min(need, max(0, len(sel) - 1))
        for _ in range(need):
            pid = evict_one(sel, evicted, pool, now, reason="github")
            if not pid:
                break
            changes.append(
                f"rotasi GitHub (site {site/1048576:.0f}MB): "
                f"{pid_name(pid, pool)} keluar"
            )
        return
    # repo besar karena histori git; site masih sehat.
    # Jangan rotasi terus: histori git tidak turun dari menghapus katalog.
    if not os.path.exists(warn):
        with open(warn, "w", encoding="utf-8") as f:
            f.write(str(repo))
        changes.append(
            f"PERINGATAN GitHub repo {repo/1048576:.0f}MB (histori git); "
            f"site sehat — perlu history rewrite, bukan rotasi katalog"
        )
    return


def evict_one(sel, evicted, pool, now, exclude=None, reason="rotated"):
    pid = pick_evict(sel, pool, now, exclude=exclude)
    if not pid:
        return None
    sel.pop(pid)
    evicted[pid] = {"pid": pid, "at": now, "reason": reason}
    return pid


def reconcile(pool, cat, now, zero_pids=None, packaging_pids=None):
    """Sesuaikan katalog 24: baru, habis, restock, rotasi. Return (sel, rem, seen, changes)."""
    zero = set(zero_pids or [])
    packaging = set(packaging_pids or [])
    sel = {e["pid"]: e for e in cat.get("selected", [])
           if isinstance(e, dict) and e.get("pid")}
    rem = {e["pid"]: e for e in cat.get("removed", [])
           if isinstance(e, dict) and e.get("pid")}
    evicted = {e["pid"]: e for e in cat.get("evicted", [])
               if isinstance(e, dict) and e.get("pid")}
    seen = set(cat.get("seen", []))
    changes = []

    if not cat.get("initialized") or not seen:
        # migrasi/pertama: pilih 24 teratas, tandai seluruh pool sebagai dikenal
        for pid in pool:
            seen.add(pid)
        videos = [p for p in pool if is_video(p, pool)]
        others = [p for p in pool if not is_video(p, pool)]
        ranked = (sorted(videos, key=lambda p: (-item_score(p, pool), p))
                  + sorted(others, key=lambda p: (-item_score(p, pool), p)))
        for pid in ranked[:MAIN_SIZE]:
            sel[pid] = new_meta(pid, "existing", now, 0)
        cat["selected"] = [sel[p] for p in sel]
        cat["removed"] = [rem[p] for p in rem]
        cat["evicted"] = []
        cat["seen"] = sorted(seen)
        cat["initialized"] = True
        save_catalog(cat)
        return sel, rem, seen, ["inisialisasi katalog"]

    # stok habis (termasuk yang ada di zero_pids) — rotasi cepat
    for pid in list(sel):
        if pid in zero and pid not in packaging:
            sel.pop(pid)
            rm = dict(rem.get(pid) or {"pid": pid, "out_since": now, "out_hits": 0, "in_hits": 0})
            rm.update({"pid": pid, "out_since": now, "out_hits": rm.get("out_hits", 0) + 1,
                       "in_hits": 0, "reason": "stock"})
            rem[pid] = rm
            changes.append(f"{pid_name(pid, pool)} habis stok")
            repl = pick_replacement(pool, sel, rem, now)
            if repl:
                sel[repl] = new_meta(repl, "replacement", now, 2)
                seen.add(repl)
                changes.append(f"ganti -> {pid_name(repl, pool)}")

    # produk di katalog tapi hilang dari feed / bukan produk lagi
    for pid in list(sel):
        if pid not in pool:
            sel.pop(pid)
            rm = dict(rem.get(pid) or {"pid": pid, "out_since": now, "out_hits": 0, "in_hits": 0})
            is_pack = pid in packaging
            rm.update({"pid": pid, "out_since": now, "out_hits": rm.get("out_hits", 0) + 1,
                       "in_hits": 0, "reason": "non-product" if is_pack else "no-pool"})
            rem[pid] = rm
            changes.append(f"{pid_name(pid, pool)} non-product" if is_pack
                           else f"{pid_name(pid, pool)} hilang dari feed")
            repl = pick_replacement(pool, sel, rem, now)
            if repl:
                sel[repl] = new_meta(repl, "replacement", now, 2)
                seen.add(repl)
                changes.append(f"ganti -> {pid_name(repl, pool)}")

    # restock: butuh 2 build masuk & minimal 1 jam sejak habis
    for pid in list(rem):
        rm = rem[pid]
        if pid in pool and pool_stock(pool, pid) > 0:
            rm["in_hits"] = rm.get("in_hits", 0) + 1
            if rm["in_hits"] >= 2 and now - float(rm.get("out_since") or 0) >= 3600:
                evict = evict_one(sel, evicted, pool, now, exclude={pid}, reason="restock")
                if evict:
                    changes.append(f"keluarkan {pid_name(evict, pool)} dari utama")
                sel[pid] = new_meta(pid, "restored", now, 7)
                rem.pop(pid, None)
                changes.append(f"restor {pid_name(pid, pool)}")
        else:
            rm["in_hits"] = 0

    # produk baru langsung ke utama (rotasi bila penuh)
    for pid in [p for p in pool if p not in seen]:
        if len(sel) < MAIN_SIZE:
            sel[pid] = new_meta(pid, "new", now, 7)
        else:
            evict = evict_one(sel, evicted, pool, now, exclude={pid}, reason="new")
            if evict:
                changes.append(f"geser {pid_name(evict, pool)} ke semua")
            sel[pid] = new_meta(pid, "new", now, 7)
        seen.add(pid)
        changes.append(f"baru {pid_name(pid, pool)}")

    # isi utama sampai penuh dengan produk yang sudah dikenal (semua di satu halaman)
    if len(sel) < MAIN_SIZE:
        for pid in sorted(pool, key=lambda p: (-item_score(p, pool), p)):
            if pid in sel or pid in rem:
                continue
            sel[pid] = new_meta(pid, "fill", now, 0)
            changes.append(f"tambahkan {pid_name(pid, pool)} ke utama")

    # produk yang sudah keluar 7 hari bisa masuk lagi (rotasi)
    for pid in list(evicted):
        e = evicted[pid]
        if pid in rem or pid not in pool or pool_stock(pool, pid) <= 0:
            continue
        if now - float(e.get("at") or 0) < 7 * 86400:
            continue
        victim = evict_one(sel, evicted, pool, now, exclude={pid}, reason="return")
        if victim:
            sel[pid] = new_meta(pid, "returned", now, 0)
            evicted.pop(pid, None)
            changes.append(f"keluar lagi dari utama: {pid_name(pid, pool)}")

    while len(sel) > MAIN_SIZE:
        evict = evict_one(sel, evicted, pool, now, reason="trim")
        if not evict:
            break
        changes.append(f"geser {pid_name(evict, pool)} ke semua")

    trim_github_limit(sel, evicted, pool, now, changes)

    cat["selected"] = [sel[p] for p in sel]
    cat["removed"] = [rem[p] for p in rem]
    cat["evicted"] = [evicted[p] for p in evicted]
    cat["seen"] = sorted(seen)
    cat["initialized"] = True
    save_catalog(cat)
    return sel, rem, seen, changes


def cat_name(cid):
    try:
        cid = str(int(cid))
    except Exception:
        cid = str(cid or "")
    return CAT_MAP.get(cid, "Lainnya")


def cat_slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    return s or "lainnya"


def cat_group_from_name(name):
    """Kategori dari nama produk; dipakai kalau categoryL1 kosong/salah.
    Urutan penting: wangi/cosmetik dulu, lalu bayi, fesyen, dapur/elektronik, pangan.
    """
    t = " " + str(name).lower() + " "

    def has(*terms):
        return any(x in t for x in terms)

    if has("skincare", "makeup", "lipstik", "lipstick", "foundation", "tinted",
           "concealer", "eyeliner", "mascara", "tint", "parfum", "fragrance", "cologne",
           "perfume", "sunscreen", "whitening", "moisturizer", "serum", "facial", "wajah",
           "kulit", "kecantikan", "shampoo", "hair oil", "haircare",
           "eyebrow", "brow", "alisan", "pensil alis"):
        return "Kecantikan & Perawatan"
    if has("bayi", "baby", "formula", "mpasi", "popok", "asip", "susuk anak",
           "ibu menyusui", "coloring book", "poster anak", "poster belajar",
           "poster edukasi", "poster angka", "poster huruf", "squishy"):
        return "Bayi, Mainan & Buku"
    if has("pakaian", "baju", "dress", "celana", "sepatu", "sandal", "tas",
           "ransel", "jaket", "kemeja", "aksesoris", "jam tangan", "perhiasan",
           "belt", "ikat pinggang", "kebaya", "batik", "sneakers"):
        return "Fashion & Aksesoris"
    if has("rumah", "dapur", "kulkas", "blender", "rice cooker", "panci", "wajan",
           "sendok", "garpu", "tudung saji", "talenan", "mangkok", "piring",
           "gelas", "wadah", "furniture", "lampu", "elektronik", " hp", "phone",
           "laptop", "earbud", "charger", "gadget", "kipas", "semprot", "selang",
           "sprayer"):
        return "Rumah, Dapur & Elektronik"
    if has("suplemen", "vitamin", "madu", "herbal", "teh", "kopi", "susu",
           "makanan", "snack", "beras", "tepung", "bumbu", "masakan", "minuman",
           "kesehatan", "ayam", "ikan", "telur", "selai", "roti", "kue", "cookie",
           "cokelat", "saus", "sambal", "kecap", "instan", "soto", "gula", "garam",
           "margarin", "mentega", "keju", "yogurt", "milk", "minyak", "air mineral",
           "buah", "bawang", "bakso", "aci", "mie", "sea salt", "kacang", "pang pang",
           "dimsum", "nugget", "cuka", "alpukat", "jengkol", "creamer", "matcha",
           "chatramue", "cabe", "jelly", "pilus", "kencur", "chili", "sosis",
           "butter", "coklat", "biskuit"):
        return "Kesehatan & Makanan"
    if has("mainan", "toy", "buku", "alat tulis", "stationery", "pensil"):
        return "Bayi, Mainan & Buku"
    if has("motor", "mobil", "yamaha", "honda", "otomotif", "anjing", "kucing",
           "pet", "hewan", "lem korea", "lem power"):
        return "Lainnya"
    return None


def norm_item(pid, pool, added=0):
    it = pool[pid]
    b, f = it["b"], it["f"]
    try:
        harga = int(float(f.get("discountPrice") or b.get("harga") or 0))
    except Exception:
        harga = int(b.get("harga") or 0)
    links = b.get("links") or {}
    if not isinstance(links, dict):
        links = {}
    try:
        stock = int(f.get("stock") or b.get("stock") or 0)
    except Exception:
        stock = 0
    try:
        sold = int(f.get("sales7d") or f.get("sold") or b.get("sold") or 0)
    except Exception:
        sold = 0
    try:
        added = float(added or 0)
    except Exception:
        added = 0
    nama = str(f.get("productName") or b.get("nama") or f"Produk {pid}")
    cid = CAT_PID_OVERRIDES.get(pid) or f.get("categoryL1")
    group = cat_group_from_name(nama) or cat_name(cid)
    return {
        "pid": pid,
        "nama": nama,
        "link": str(b.get("link") or "#"),
        "links": links,
        "harga": harga,
        "harga_asli": b.get("harga_asli"),
        "video": it["video"],
        "stock": stock,
        "sold": sold,
        "kategori": group,
        "tambah": added,
    }


def cat_groups(pids, pool, added_map):
    groups = {}
    for pid in pids:
        b = norm_item(pid, pool, added_map.get(pid, 0))
        groups.setdefault(b["kategori"], []).append(pid)
    for name in groups:
        groups[name].sort(
            key=lambda p: (-norm_item(p, pool, added_map.get(p, 0))["tambah"],
                           -norm_item(p, pool, added_map.get(p, 0))["sold"], p)
        )
    return groups


def quality_report(active, pool, added_map):
    """Ringkasan kualitas katalog; ditulis ke state/minishop_quality.json."""
    groups = cat_groups(active, pool, added_map)
    counts = {name: len(groups.get(name, [])) for name in CAT_ORDER if groups.get(name)}
    for name in sorted(groups):
        if name not in counts:
            counts[name] = len(groups[name])

    total = len(active)
    lain = len(groups.get("Lainnya", []))
    pct = round(lain / total * 100, 1) if total else 0.0
    thin = [{"kategori": k, "produk": v} for k, v in counts.items() if 0 < v < 10]

    links, names = {}, {}
    dup_links, dup_names, missing = [], [], []
    for pid in active:
        it = norm_item(pid, pool, added_map.get(pid, 0))
        link = str(it.get("link") or "")
        key = link if link and link != "#" else ""
        if key:
            if key in links:
                dup_links.append({"dua": [links[key], pid]})
            else:
                links[key] = pid
        nm = " ".join(str(it.get("nama", "")).lower().split())
        if nm:
            if nm in names:
                dup_names.append({"dua": [names[nm], pid]})
            else:
                names[nm] = pid
        if not existing_asset(f"prod-{pid}"):
            urls = feed_picture_urls(pid, pool)
            if not any(u.startswith(("http://", "https://")) for u in urls):
                missing.append(pid)

    warnings = []
    if pct > 5:
        warnings.append(f"Lainnya {pct}% > 5%")
    if thin:
        warnings.append(f"{len(thin)} kategori <10 produk")
    if dup_links:
        warnings.append(f"{len(dup_links)} link duplikat")
    if dup_names:
        warnings.append(f"{len(dup_names)} nama duplikat")
    if missing:
        warnings.append(f"{len(missing)} gambar hilang")

    report = {
        "ts": time.time(),
        "total": total,
        "categories": counts,
        "lainnya": lain,
        "lainnya_pct": pct,
        "thin": thin,
        "duplicate_links": dup_links[:50],
        "duplicate_names": dup_names[:50],
        "missing_images": missing[:100],
        "warnings": warnings,
    }
    write_json(STATE_QUALITY, report)
    print(f"quality: total {total}, Lainnya {lain} ({pct}%), "
          f"<10 {len(thin)}, duplikat link {len(dup_links)}, "
          f"nama {len(dup_names)}, gambar hilang {len(missing)}")
    return report


def catnav_html(groups, extra=None, show_unggulan=True, curated_last=False):
    curated = [("unggulan", "Unggulan")] if show_unggulan else []
    for anchor, label in (extra or []):
        curated.append((anchor, label))
    cats = []
    for name in CAT_ORDER:
        if name in groups:
            cats.append((cat_slug(name), name))
    for name in sorted(groups):
        if name not in CAT_ORDER:
            cats.append((cat_slug(name), name))
    items = []
    ordered = cats + curated if curated_last else curated + cats
    for anchor, label in ordered:
        items.append(f'<a href="#{anchor}">{html.escape(label)}</a>')
    return '  <nav class="catnav" aria-label="Kategori">' + "".join(items) + '</nav>\n'





def cat_section_html(name, pids, pool, added_map, eager=False):
    cards = []
    for i, pid in enumerate(pids):
        it = pool[pid]
        img = product_photo(pid, it["b"].get("file_id"), bot_token(), it["video"],
                            pool_items=pool)
        video_url = f"https://youtu.be/{it['video']}" if it["video"] else ""
        cards.append(card_html(norm_item(pid, pool, added_map.get(pid, 0)),
                               it["video"], img, video_url, eager=(eager and i < 4)))
    return (
        f'  <section class="cat" id="{html.escape(cat_slug(name), quote=True)}" '
        f'data-cat="{html.escape(name, quote=True)}">\n'
        f'    <div class="cat-head"><h2>{html.escape(name)}</h2>'
        f'<span class="cat-count">{len(pids)} produk</span></div>\n'
        '    <div class="grid">\n' + "\n".join(cards) + '\n    </div>\n'
        '  </section>'
    )


def platform_links(b):
    raw = b.get("links") or {}
    if not isinstance(raw, dict):
        raw = {}
    if not raw and b.get("link"):
        raw = {"lazada": b.get("link")}
    out = []
    for key, label in (
        ("shopee", "Lihat di Shopee"),
        ("lazada", "Lihat di Lazada"),
        ("tiktok", "Lihat di TikTok"),
        ("tokopedia", "Lihat di Tokopedia"),
    ):
        url = raw.get(key)
        if url:
            out.append((label, str(url)))
    return out


def buttons_html(b, base_class="btn", extra=""):
    links = platform_links(b)
    if not links:
        return '      <span class="btn muted">Tanpa link afiliasi</span>'
    rows = []
    for label, url in links:
        cls = f"{base_class}{' ' + extra if extra else ''}"
        rows.append(
            f'        <a class="{cls}" href="{html.escape(url, quote=True)}" '
            f'target="_blank" rel="noopener">{html.escape(label)}</a>'
        )
    return "\n".join(rows)


def ensure_images(pool, token):
    for pid in pool:
        product_photo(pid, pool[pid]["b"].get("file_id"), token, pool[pid]["video"],
                      pool_items=pool)


def main():
    uploads = read_jsonl(YT)
    yt_map = {}
    for u in uploads:
        pid = str(u.get("pid"))
        vid = video_id_of(u)
        if pid and vid:
            yt_map[pid] = vid
    ledger = {}
    sumber_map = {}
    for path, label in ((BOT, "Lazada"), (DISCOVERY, "Lazada"), (EXTRA, "Lazada")):
        # AccessTrade = sumber link saja, bukan produk (produk dari Lazada)
        for r in read_jsonl(path):
            pid = str(r.get("pid") or "")
            if pid and pid not in ledger:
                if r.get("link"):
                    links0 = r.get("links") if isinstance(r.get("links"), dict) else {}
                    if not links0.get("lazada"):
                        links0["lazada"] = r["link"]
                        r["links"] = links0
                ledger[pid] = r
                sumber_map[pid] = label

    # Hanya produk Lazada: buang listing AccessTrade/Shopee yang mungkin
    # terbawa ledger (first-wins) supaya tidak ikut di-upload ke minishop.
    def _is_lazada(r):
        return "lazada" in str(r.get("link") or "").lower()

    _before = len(ledger)
    ledger = {p: r for p, r in ledger.items() if _is_lazada(r)}
    print(f"minishop: ledger non-Lazada dibuang {_before - len(ledger)} -> {len(ledger)}")

    pool, _ok = ensure_pool()
    items = pool.get("items") if isinstance(pool, dict) else None
    if not items:
        print("minishop: pool kosong; build dibatalkan")
        return
    age = time.time() - float(pool.get("ts") or 0)
    if age > POOL_MAX_AGE:
        print(f"minishop: feed pool umur {age/3600:.1f}j; rotasi/swap dibatalkan")
        maybe_notify_stale(age/3600)
        return

    pool_items = {str(k): v for k, v in items.items() if isinstance(v, dict)}
    zero_pids = stock_zero_pids(pool_items)
    packaging = packaging_pids(pool_items)
    pool = build_pool(ledger, pool_items, yt_map)
    # Hanya produk yang sudah punya video YouTube
    _pool_all = len(pool)
    pool = {p: it for p, it in pool.items() if it.get("video")}
    print(f"minishop: tanpa video dibuang {_pool_all - len(pool)} -> {len(pool)}")
    if not pool:
        print("minishop: tidak ada produk valid di pool; build dibatalkan")
        return

    cat = load_catalog()
    # Katalog hanya produk Lazada (langsung padankan dengan ledger hasil filter).
    _keep = {str(p) for p in ledger}
    _sel_before = len(cat.get("selected") or [])
    cat["selected"] = [x for x in (cat.get("selected") or [])
                       if str(x.get("pid") or "") in _keep]
    print(f"minishop: catalog non-Lazada dibuang {_sel_before - len(cat['selected'])} -> {len(cat['selected'])}")
    _video_pids = {str(p) for p in pool}
    _cat_video_before = len(cat["selected"])
    cat["selected"] = [x for x in cat["selected"]
                       if str(x.get("pid") or "") in _video_pids]
    print(f"minishop: catalog tanpa video dibuang {_cat_video_before - len(cat['selected'])} -> {len(cat['selected'])}")
    sel, _rem, _seen, changes = reconcile(
        pool, cat, time.time(), zero_pids=zero_pids, packaging_pids=packaging
    )
    active = [p for p in sel if p not in EXCLUDE_PIDS]
    added_map = {str(x.get("pid")): float(x.get("added") or 0)
                 for x in (cat.get("selected") or []) if x.get("pid")}
    token = bot_token()
    ensure_images({p: pool[p] for p in sel}, token)
    quality_report(active, pool, added_map)

    def item(pid):
        return norm_item(pid, pool, added_map.get(pid, 0))

    def photo(pid):
        it = pool[pid]
        return product_photo(pid, it["b"].get("file_id"), token, it["video"],
                             pool_items=pool)

    def video_url(pid):
        it = pool[pid]
        return f"https://youtu.be/{it['video']}" if it["video"] else ""

    # hero: terlaris; kalau semua penjualan 0, yang terbaru
    ranked = sorted(active,
                    key=lambda p: (-item(p)["sold"], -item(p)["tambah"], p))
    hero_pid = ranked[0] if ranked else None
    hero = None
    if hero_pid:
        hero = hero_html(item(hero_pid), pool[hero_pid]["video"], photo(hero_pid),
                         video_url(hero_pid))
    if hero is None:
        hero = ('  <section class="hero"><div class="hero-body">'
                '<p class="kicker">Belum ada</p>'
                '<h2>Produk akan muncul di sini</h2>'
                '<p class="price">Tunggu produk masuk ke katalog.</p>'
                '</div></section>')

    # kategori dulu: semua produk dikelompokkan per kategori, urut terbaru
    all_groups = cat_groups(active, pool, added_map)
    parts = [PAGE_HEAD, catnav_html(all_groups, None, False)]
    for name in CAT_ORDER + [n for n in sorted(all_groups) if n not in CAT_ORDER]:
        if name in all_groups:
            parts.append(cat_section_html(name, all_groups[name], pool, added_map))

    

    parts.append(f'  <p class="all-link"><a href="semua.html">Lihat semua produk ({len(active)}) →</a></p>')
    parts.append(FOOTER)
    _info = (f"<!-- build-info ts={int(time.time())} ledger={len(ledger)} "
                 f"catalog={len(cat['selected'])} active={len(active)} "
                 f"video={len(pool)} -->")
    main_doc = _info + "".join(parts)

    # "semua": satu halaman, semua produk dikelompokkan per kategori, terbaru dulu
    all_parts = [PAGE_HEAD,
                 '  <p class="back"><a href="index.html">← Beranda</a></p>',
                 f'  <p class="section-label">Semua produk ({len(active)})</p>',
                 catnav_html(all_groups, None, False)]
    for name in CAT_ORDER + [n for n in sorted(all_groups) if n not in CAT_ORDER]:
        if name in all_groups:
            all_parts.append(cat_section_html(name, all_groups[name], pool, added_map))
    all_parts.append(FOOTER)
    all_doc = "".join(all_parts)

    # halaman lama diverts ke halaman utama agar tautan lama tidak mati
    redirect = ('<!doctype html><html lang="id"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<meta http-equiv="refresh" content="0; url=semua.html">'
                '<title>Mengarahkan...</title></head><body>'
                '<p>Mengalihkan ke <a href="semua.html">semua produk</a>...</p>'
                '<script>location.replace("semua.html");</script>'
                '</body></html>')

    # tulis halaman (atomik per file)
    for fname, doc in [("index.html", main_doc), ("semua.html", all_doc),
                       ("semua-2.html", redirect)]:
        tmp = str(MINI_DIR / fname) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(doc)
        os.replace(tmp, str(MINI_DIR / fname))

    # bersihkan asset yang tidak dipakai halaman aktif
    used = set()
    for _d in [main_doc, all_doc, redirect]:
        used.update(re.findall(r'assets/[^"?#]+', _d))
    for p in ASSETS.glob("*"):
        if not p.is_file() or p.name.endswith(".tmp"):
            continue
        if "assets/" + p.name not in used:
            try:
                p.unlink()
            except OSError:
                pass

    if changes:
        site = dir_size(MINI_DIR, skip_git=True)
        repo = dir_size(MINI_DIR)
        size_txt = f"site {site/1048576:.0f}MB repo {repo/1048576:.0f}MB"
        lines = [f"Minishop: {len(active)} utama / {len(active)} semua {size_txt} — perubahan {len(changes)}"]
        for c in changes[:12]:
            lines.append(f"- {sumber_berita(c, pool, sumber_map)}")
        if len(changes) > 12:
            lines.append(f"- ... dan {len(changes) - 12} lagi")
        msg = chr(10).join(lines)
        print(msg)
        notify(msg)
    else:
        site = dir_size(MINI_DIR, skip_git=True)
        repo = dir_size(MINI_DIR)
        print(f"minishop: {len(active)} utama / {len(active)} semua "
              f"site {site/1048576:.0f}MB repo {repo/1048576:.0f}MB -> index.html, semua.html")


if __name__ == "__main__":
    main()
