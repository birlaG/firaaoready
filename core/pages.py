import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

import segno

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from .models import AppAppearance, Business, DonationLinkSettings, Vendor

WEB = Path(__file__).parent / "web"
SIZES = {"a6": ("105mm 148mm", 1), "a5": ("148mm 210mm", 1), "a4": ("210mm 297mm", 1),
         "tent": ("210mm 297mm", 2)}  # tent: A4 folded in half, top panel upside-down
CATEGORY_THEMES = {
    "cafe": {"label": "Cafe & coffee", "hindi": "कैफ़े और कॉफ़ी", "accent": "#8a4b2a", "soft": "#f8eee5"},
    "restaurant": {"label": "Restaurant & dining", "hindi": "रेस्तराँ", "accent": "#c24132", "soft": "#fff0eb"},
    "grocery": {"label": "Grocery & convenience", "hindi": "किराना और सुविधा स्टोर", "accent": "#39804b", "soft": "#edf7e9"},
    "retail": {"label": "Fashion & retail", "hindi": "फ़ैशन और रिटेल", "accent": "#7546a8", "soft": "#f3edfb"},
    "salon": {"label": "Salon & wellness", "hindi": "सैलून और वेलनेस", "accent": "#bd4f78", "soft": "#fcecf2"},
    "fitness": {"label": "Fitness & studios", "hindi": "फ़िटनेस और स्टूडियो", "accent": "#176a91", "soft": "#e9f4f9"},
    "services": {"label": "Repair, clinic & services", "hindi": "रिपेयर, क्लिनिक और सेवाएँ", "accent": "#3d5a80", "soft": "#e9eff6"},
    "agri_inputs": {"label": "Seeds, fertilizer & pesticides", "hindi": "बीज, उर्वरक और कीटनाशक", "accent": "#487a38", "soft": "#edf5e9"},
    "medical_store": {"label": "Medical store & pharmacy", "hindi": "मेडिकल स्टोर और फ़ार्मेसी", "accent": "#16817b", "soft": "#e8f6f3"},
    "books_stationery": {"label": "Books & stationery", "hindi": "किताबें और स्टेशनरी", "accent": "#4166a1", "soft": "#ebf0fa"},
    "electronics": {"label": "Electronics & appliances", "hindi": "इलेक्ट्रॉनिक्स और उपकरण", "accent": "#50617a", "soft": "#edf1f5"},
    "hardware": {"label": "Hardware & building supplies", "hindi": "हार्डवेयर और निर्माण सामग्री", "accent": "#9a6332", "soft": "#f8f0e7"},
    "automotive": {"label": "Automotive & spare parts", "hindi": "ऑटोमोबाइल और स्पेयर पार्ट्स", "accent": "#b34c37", "soft": "#faeee9"},
    "pet_supplies": {"label": "Pet supplies", "hindi": "पालतू जानवरों की सामग्री", "accent": "#8a5c9e", "soft": "#f5eef8"},
    "bakery_sweets": {"label": "Bakery & sweets", "hindi": "बेकरी और मिठाइयाँ", "accent": "#a75d37", "soft": "#faf0e8"},
    "other": {"label": "Shop & rewards", "hindi": "दुकान और इनाम", "accent": "#5e35b1", "soft": "#f0eafa"},
}


OFFLET_BRAND = "#5e35b1"
DESIGN_BRANDING = {
    "minimal": {"brand": OFFLET_BRAND, "background": "#f7f6f9", "icon_start": "#7a4bd1",
                "icon_end": "#3f2380", "icon_accent": "#ffb020"},
    "aurora": {"brand": "#6654d9", "background": "#f4f2fb", "icon_start": "#a7a0ff",
               "icon_end": "#423391", "icon_accent": "#72cbb6"},
    "brutal": {"brand": "#b33a20", "background": "#fff9e8", "icon_start": "#ff5c35",
               "icon_end": "#8d2d19", "icon_accent": "#ffd642"},
    "midnight": {"brand": "#ad9bff", "background": "#11101b", "icon_start": "#6b56c5",
                 "icon_end": "#1c1a2a", "icon_accent": "#f3c86b"},
    "organic": {"brand": "#47785b", "background": "#f5f7ef", "icon_start": "#79a985",
                "icon_end": "#345a43", "icon_accent": "#d8a84e"},
}
ASSET_VERSION = "2.6.82"  # bump on every frontend release: busts the service-worker + browser cache for /static/app/*
SEO_TITLE = "OFFLet | Digital Loyalty Rewards for Local Shops"
SEO_DESCRIPTION = ("OFFLet helps local shops bring customers back with digital loyalty cards, QR-code rewards, "
                  "bookings and offers. Start a free trial with no app to install.")
SEO_IMAGE_PATH = "/static/app/offlet-icon-512.png"


def _site_url(path="/"):
    base = settings.BASE_URL.rstrip("/") or "https://offlet.in"
    return f"{base}{path if path.startswith('/') else '/' + path}"


def _seo_markup(title, description, canonical, robots="index,follow", structured_data=None):
    image = _site_url(SEO_IMAGE_PATH)
    tags = (
        f'<meta name="description" content="{escape(description)}">'
        f'<meta name="robots" content="{escape(robots)}">'
        f'<link rel="canonical" href="{escape(canonical)}">'
        f'<meta property="og:type" content="website">'
        f'<meta property="og:site_name" content="OFFLet">'
        f'<meta property="og:title" content="{escape(title)}">'
        f'<meta property="og:description" content="{escape(description)}">'
        f'<meta property="og:url" content="{escape(canonical)}">'
        f'<meta property="og:image" content="{escape(image)}">'
        f'<meta property="og:image:width" content="512">'
        f'<meta property="og:image:height" content="512">'
        f'<meta property="og:image:alt" content="OFFLet digital loyalty rewards">'
        f'<meta property="og:locale" content="en_IN">'
        f'<meta name="twitter:card" content="summary">'
        f'<meta name="twitter:title" content="{escape(title)}">'
        f'<meta name="twitter:description" content="{escape(description)}">'
        f'<meta name="twitter:image" content="{escape(image)}">'
    )
    if structured_data:
        payload = json.dumps(structured_data, ensure_ascii=False)
        for character, replacement in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"),
                                      ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
            payload = payload.replace(character, replacement)
        tags += f'<script type="application/ld+json">{payload}</script>'
    return tags


def _active_design():
    design = AppAppearance.objects.filter(pk=1).values_list("design", flat=True).first()
    return design if design in DESIGN_BRANDING else "minimal"


def _donation_url():
    url = DonationLinkSettings.objects.filter(pk=1).values_list("donation_url", flat=True).first() or ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    return url if parsed.scheme in ("http", "https") and parsed.netloc else ""


def shell(request, code=None):
    """Render the app shell with indexable homepage metadata and noindex shop/app routes."""
    design = _active_design()
    palette = DESIGN_BRANDING[design]
    html = (WEB / "app.html").read_text(encoding="utf-8").replace("{{V}}", ASSET_VERSION)
    html = html.replace("{{BRAND}}", palette["brand"])
    html = html.replace("{{DESIGN}}", escape(design))
    donation_url = _donation_url()
    donation_json = json.dumps(donation_url).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    donation_json = donation_json.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    html = html.replace("{{DONATION_URL}}", donation_json)
    seo_fallback = (WEB / "seo-landing.html").read_text(encoding="utf-8") if request.path == "/" and not code else ""
    html = html.replace("<!--SEO_FALLBACK-->", seo_fallback)
    title, description = SEO_TITLE, SEO_DESCRIPTION
    canonical = _site_url("/")
    robots = "index,follow"
    structured_data = None
    if code:
        b = Business.objects.filter(shop_code=code).first()
        if b and b.is_live:
            title = f"{b.name} | OFFLet rewards"
            description = b.tagline or f"Earn rewards every time you visit {b.name}. Join in 10 seconds."
            canonical = _site_url(request.path)
            robots = "noindex,follow"
        else:
            canonical = _site_url(request.path)
            robots = "noindex,nofollow"
    elif request.path != "/":
        canonical = _site_url("/" if request.path == "/app/" else request.path)
        robots = "noindex,follow"
    else:
        org_id = canonical + "#organization"
        structured_data = {
            "@context": "https://schema.org",
            "@graph": [
                {"@type": "Organization", "@id": org_id, "name": "OFFLet", "url": canonical,
                 "logo": {"@type": "ImageObject", "url": _site_url(SEO_IMAGE_PATH)}},
                {"@type": "WebSite", "@id": canonical + "#website", "name": "OFFLet", "url": canonical,
                 "inLanguage": "en-IN", "publisher": {"@id": org_id}},
                {"@type": "SoftwareApplication", "name": "OFFLet", "url": canonical,
                 "applicationCategory": "BusinessApplication", "operatingSystem": "Web browser",
                 "description": SEO_DESCRIPTION, "publisher": {"@id": org_id}},
            ],
        }
    meta = _seo_markup(title, description, canonical, robots, structured_data)
    html = html.replace("<!--SEO_TITLE-->", escape(title)).replace("<!--SEO-->", meta)
    response = HttpResponse(html, content_type="text/html")
    response["X-Robots-Tag"] = robots.replace(",", ", ")
    return response


def robots_txt(request):
    content = (f"User-agent: *\nAllow: /\nDisallow: /admin/\nDisallow: /api/\n"
               f"Disallow: /healthz\nSitemap: {_site_url('/sitemap.xml')}\n")
    response = HttpResponse(content, content_type="text/plain; charset=utf-8")
    response["Cache-Control"] = "public, max-age=3600"
    return response


def sitemap_xml(request):
    paths = ("/", "/about/", "/pricing/", "/contact/", "/privacy/", "/terms/",
             "/refund/", "/shipping-delivery/")
    urls = "".join(f"<url><loc>{xml_escape(_site_url(path))}</loc></url>" for path in paths)
    content = ('<?xml version="1.0" encoding="UTF-8"?>'
               '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               f"{urls}</urlset>")
    response = HttpResponse(content, content_type="application/xml; charset=utf-8")
    response["Cache-Control"] = "public, max-age=3600"
    return response


def _domain_qr_svg():
    svg = segno.make("https://offlet.in/", error="h").svg_inline(
        scale=10, border=4, dark="#000", light="#fff")
    svg = svg.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" role="img" '
                      'aria-labelledby="qr-title" ', 1)
    root_end = svg.index(">") + 1
    title = '<title id="qr-title">QR code for https://offlet.in/</title>'
    return svg[:root_end] + title + svg[root_end:]


def domain_qr_page(request):
    return render(request, "domain_qr.html", {"qr_svg": mark_safe(_domain_qr_svg())})


def domain_qr_download(request):
    response = HttpResponse(_domain_qr_svg(), content_type="image/svg+xml")
    response["Content-Disposition"] = 'attachment; filename="offlet-qr.svg"'
    response["Cache-Control"] = "public, max-age=86400"
    return response


def classic(request):
    """The previous single-file UI, kept one release as a fallback (/app/classic/)."""
    html = (WEB / "app_classic.html").read_text(encoding="utf-8")
    donation_url = _donation_url()
    donation_button = format_html(
        '<a class="donation-link" href="{}" target="_blank" rel="noopener noreferrer" '
        'aria-label="Donate" title="Donate"><img class="donation-icon" src="/static/app/donate-icon.png?v={}" alt=""></a>',
        donation_url, ASSET_VERSION
    ) if donation_url else ""
    html = html.replace("{{DONATION_BUTTON}}", str(donation_button))
    html = html.replace("</head>", '<style>.brand-mark{background:url("/icon.svg") center/cover no-repeat}.brand-mark svg{display:none}</style></head>', 1)
    html = html.replace("</body>", f'<script src="/static/app/install.js?v={ASSET_VERSION}"></script></body>')
    response = HttpResponse(html, content_type="text/html")
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def print_card(request, code):
    """Counter / reception-desk card: shop profile + QR only (no bills)."""
    b = get_object_or_404(Business, shop_code=code)
    if b.sub_state == "expired":
        response = HttpResponse("Subscription expired. Renew to download the print kit.", status=402)
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response
    size = request.GET.get("size", "a6")
    page, reps = SIZES.get(size, SIZES["a6"])
    bw = request.GET.get("bw") == "1"
    lang_hi = b.language == "hi" or request.GET.get("lang") == "hi"
    theme = CATEGORY_THEMES.get(b.category, CATEGORY_THEMES["other"])
    qr = segno.make(f"{settings.BASE_URL}/b/{b.shop_code}", error="m").svg_inline(
        scale=6, border=2, dark="#000", light="#fff")
    response = render(request, "print.html", {"b": b, "qr": mark_safe(qr), "page": page, "size": size,
                      "panels": range(reps), "bw": bw, "tent": size == "tent",
                      "lang_hi": lang_hi, "theme": theme,
                      "category_label": theme["hindi"] if lang_hi else theme["label"]})
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def healthz(request):
    from django.db import connection
    connection.cursor().execute("SELECT 1")
    return HttpResponse("ok")


def manifest(request):
    requested_design = request.GET.get("design")
    design = requested_design if requested_design in DESIGN_BRANDING else _active_design()
    palette = DESIGN_BRANDING[design]
    response = JsonResponse({"name": "OFFLet", "short_name": "OFFLet", "start_url": "/app/", "scope": "/",
        "display": "standalone", "background_color": "#ffffff", "theme_color": palette["brand"],
        "description": "Rewards, bookings and repeat customers for local businesses.",
        "icons": [{"src": f"/icon.svg?design={design}", "sizes": "any", "type": "image/svg+xml",
                   "purpose": "any"},
                  {"src": "/static/app/offlet-icon-192.png", "sizes": "192x192", "type": "image/png",
                   "purpose": "any"},
                  {"src": "/static/app/offlet-icon-512.png", "sizes": "512x512", "type": "image/png",
                   "purpose": "any"},
                  {"src": "/static/app/offlet-icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
                   "purpose": "maskable"}],
        "shortcuts": [{"name": "My rewards", "url": "/app/"}]})
    response["Cache-Control"] = "no-cache"
    return response


def assetlinks(request):
    package_id = settings.ANDROID_TWA_PACKAGE_ID
    fingerprints = settings.ANDROID_TWA_SHA256_CERT_FINGERPRINTS
    if not fingerprints:
        raise Http404
    if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+", package_id)
            or any(not re.fullmatch(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}", value) for value in fingerprints)):
        raise ImproperlyConfigured("Invalid Android TWA package ID or SHA-256 certificate fingerprint.")
    response = JsonResponse([{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {
            "namespace": "android_app",
            "package_name": package_id,
            "sha256_cert_fingerprints": list(fingerprints),
        },
    }], safe=False)
    response["Cache-Control"] = "no-cache"
    return response


def sw(request):
    """Service worker: stale-while-revalidate for the versioned app assets only. HTML and /api/ always hit the
    network, so a stale screen or a cached private response can never be served."""
    js = ("const V='offlet-%s';"
          "self.addEventListener('install',()=>self.skipWaiting());"
          "self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(k=>Promise.all("
          "k.filter(x=>x!==V).map(x=>caches.delete(x)))).then(()=>self.clients.claim())));"
          "self.addEventListener('fetch',e=>{const r=e.request,u=new URL(r.url);"
          "if(r.method!=='GET'||u.origin!==location.origin||!u.pathname.startsWith('/static/app/'))return;"
          "e.respondWith(caches.open(V).then(c=>c.match(r).then(h=>{"
          "const f=fetch(r).then(x=>{if(x.ok)c.put(r,x.clone());return x}).catch(()=>h);return h||f})))});") % ASSET_VERSION
    resp = HttpResponse(js, content_type="application/javascript")
    resp["Cache-Control"] = "no-cache"
    return resp


def icon(request):
    requested_design = request.GET.get("design")
    design = requested_design if requested_design in DESIGN_BRANDING else _active_design()
    palette = DESIGN_BRANDING[design]
    svg = (Path(__file__).parent / "static" / "app" / "offlet-icon.svg").read_text(encoding="utf-8")
    svg = svg.replace("#7a4bd1", palette["icon_start"]).replace("#3f2380", palette["icon_end"])
    svg = svg.replace("#ffb020", palette["icon_accent"])
    response = HttpResponse(svg, content_type="image/svg+xml")
    response["Cache-Control"] = "no-cache"
    return response


_FLYER = {
    "en": {"h": "Make customers come back.", "sub": "Stamp cards, rewards and bookings for your shop. Customers scan a QR code. No app to install.",
           "b": ["Set up in one minute with a ready-made program for your business type", "Approve purchases from your phone, see who is slipping away, send win-back offers",
                 "Free {t}-day trial, then from \u20b9{m} a month (GST included)"], "scan": "Scan to start your free trial", "by": "Your OFFLet partner"},
    "hi": {"h": "ग्राहकों को वापस लाइए।", "sub": "आपकी दुकान के लिए स्टैम्प कार्ड, रिवॉर्ड और बुकिंग। ग्राहक QR कोड स्कैन करते हैं। कोई ऐप इंस्टॉल नहीं।",
           "b": ["अपने बिज़नेस के हिसाब से तैयार प्रोग्राम के साथ एक मिनट में सेटअप", "फ़ोन से खरीदारी अप्रूव करें, देखें कौन दूर हो रहा है, वापसी ऑफ़र भेजें",
                 "{t} दिन फ़्री ट्रायल, फिर \u20b9{m} महीने से (GST सहित)"], "scan": "फ़्री ट्रायल शुरू करने के लिए स्कैन करें", "by": "आपका OFFLet पार्टनर"},
}


def partner_flyer(request, code):
    """A4 flyer with the partner's own referral QR, for partners to print and hand out. Public by design (no PII)."""
    v = get_object_or_404(Vendor.objects.select_related("user"), code=code.upper(), status="approved")
    lang = "hi" if request.GET.get("lang") == "hi" else "en"
    t = _FLYER[lang]
    monthly = settings.PLANS.get("monthly", {}).get("amount", 0) // 100
    qr = segno.make(f"{settings.BASE_URL}/app/?ref={v.code}", error="m").svg_inline(scale=6, border=2, dark="#000", light="#fff")
    bullets = "".join(f"<li>{escape(x.format(t=settings.TRIAL_DAYS, m=monthly))}</li>" for x in t["b"])
    html = f"""<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><title>OFFLet</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=Noto+Sans+Devanagari:wght@400;600;700&display=swap"><style>
@page{{size:A4;margin:0}}body{{margin:0;font-family:Hind,"Noto Sans Devanagari",system-ui,sans-serif;color:#15192b}}
.p{{width:210mm;min-height:297mm;box-sizing:border-box;padding:18mm;background:#fff}}
.top{{background:linear-gradient(135deg,#7a4bd1,#3f2380);color:#fff;border-radius:8mm;padding:12mm}}h1{{font-size:40pt;margin:0 0 4mm;line-height:1.1}}
.top p{{font-size:15pt;margin:0;color:#e4d9f7}}ul{{font-size:15pt;line-height:1.5;padding-left:7mm;margin:10mm 0}}
.qr{{display:flex;gap:10mm;align-items:center;border:2px dashed #5e35b1;border-radius:8mm;padding:8mm}}.qr svg{{width:55mm;height:55mm}}
.qr b{{font-size:18pt;color:#3f2380}}.by{{margin-top:8mm;font-size:12pt;color:#555}}@media print{{.np{{display:none}}}}
</style></head><body><div class="p"><div class="top"><h1>{escape(t["h"])}</h1><p>{escape(t["sub"])}</p></div>
<ul>{bullets}</ul><div class="qr">{qr}<div><b>{escape(t["scan"])}</b><div style="font-size:13pt;margin-top:3mm">{escape(settings.BASE_URL)}/app/</div>
<div style="font-size:13pt">Code {escape(v.code)}</div></div></div>
<div class="by">{escape(t["by"])}: {escape(v.user.first_name)}</div>
<p class="np"><button onclick="print()">Print</button> <a href="?lang={'en' if lang == 'hi' else 'hi'}">{'English' if lang == 'hi' else 'हिन्दी'}</a></p></div></body></html>"""
    response = HttpResponse(html)
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
