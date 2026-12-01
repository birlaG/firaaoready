from django.conf import settings
from django.shortcuts import render

PAGES = {"about", "privacy", "terms", "refund", "pricing", "contact", "shipping-delivery"}
SEO = {
    "about": ("About", "Learn how OFFLet helps local shops run digital loyalty rewards, QR stamp cards and customer reward programmes."),
    "privacy": ("Privacy Policy", "Read how OFFLet collects, uses and protects information for local shops and their customers."),
    "terms": ("Terms of Service", "Review the terms for using OFFLet's digital loyalty and rewards platform for local businesses."),
    "refund": ("Refund & Cancellation Policy", "Understand subscription cancellations and refund terms for OFFLet shop plans."),
    "pricing": ("Pricing", "Compare OFFLet plans for local shops. Start a free trial with digital loyalty rewards, QR cards and customer tools."),
    "contact": ("Contact us", "Contact OFFLet for account, subscription and customer support, or report a shop concern."),
    "shipping-delivery": ("Shipping & Delivery Policy", "Learn about digital service activation and delivery for OFFLet subscriptions."),
}


def page(request, page):
    P = settings.PLANS
    ctx = {"c": settings.COMPANY, "trial": settings.TRIAL_DAYS, "grace": settings.GRACE_DAYS,
           "retention": settings.RETENTION_MONTHS, "gst": settings.GST_RATE,
           "monthly": P["monthly"]["amount"] // 100, "yearly": P["yearly"]["amount"] // 100,
           "seo_title": SEO[page][0], "seo_description": SEO[page][1],
           "seo_canonical": settings.BASE_URL.rstrip("/") + f"/{page}/",
           "seo_image": settings.BASE_URL.rstrip("/") + "/static/app/offlet-icon-512.png"}
    return render(request, f"legal/{page}.html", ctx)
