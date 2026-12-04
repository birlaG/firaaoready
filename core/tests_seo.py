import json
import re
from xml.etree import ElementTree

from django.conf import settings
from django.test import TestCase


class SeoTests(TestCase):
    def test_homepage_has_canonical_social_metadata_and_structured_data(self):
        response = self.client.get("/")
        html = response.content.decode()
        canonical = settings.BASE_URL.rstrip("/") + "/"

        self.assertContains(response, "<title>OFFLet | Digital Loyalty Rewards for Local Shops</title>")
        self.assertContains(response, '<main class="seo-fallback" id="seo-fallback">')
        self.assertContains(response, "<h1>Digital loyalty rewards for local shops</h1>")
        self.assertContains(response, '<a href="/pricing/">See plans and pricing</a>')
        self.assertContains(response, f'<link rel="canonical" href="{canonical}">')
        self.assertContains(response, '<meta name="robots" content="index,follow">')
        self.assertEqual(response["X-Robots-Tag"], "index, follow")
        self.assertContains(response, '<meta property="og:type" content="website">')
        self.assertContains(response, '<meta name="twitter:card" content="summary">')
        match = re.search(r'<script type="application/ld\+json">(.*?)</script>', html)
        self.assertIsNotNone(match)
        schema = json.loads(match.group(1))
        self.assertEqual({item["@type"] for item in schema["@graph"]},
                         {"Organization", "WebSite", "SoftwareApplication"})

    def test_app_shell_is_not_indexed_and_points_to_homepage(self):
        response = self.client.get("/app/")

        self.assertContains(response, '<meta name="robots" content="noindex,follow">')
        self.assertContains(response, f'<link rel="canonical" href="{settings.BASE_URL.rstrip("/")}/">')
        self.assertNotContains(response, 'id="seo-fallback"')

    def test_shop_shell_does_not_render_homepage_fallback(self):
        response = self.client.get("/b/unknown/")

        self.assertNotContains(response, 'id="seo-fallback"')

    def test_public_pages_have_metadata_and_sitemap_lists_only_public_pages(self):
        page = self.client.get("/pricing/")
        self.assertContains(page, '<meta name="description" content="Compare OFFLet plans for local shops.')
        self.assertContains(page, f'<link rel="canonical" href="{settings.BASE_URL.rstrip("/")}/pricing/">')

        robots = self.client.get("/robots.txt")
        self.assertEqual(robots.status_code, 200)
        self.assertIn(f"Sitemap: {settings.BASE_URL.rstrip('/')}/sitemap.xml", robots.content.decode())

        sitemap = self.client.get("/sitemap.xml")
        xml = sitemap.content.decode()
        self.assertEqual(sitemap.status_code, 200)
        namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        locations = [node.text for node in ElementTree.fromstring(xml).findall("s:url/s:loc", namespace)]
        self.assertIn(f"{settings.BASE_URL.rstrip('/')}/", locations)
        self.assertIn(f"{settings.BASE_URL.rstrip('/')}/pricing/", locations)
        self.assertNotIn("/app/", xml)
        self.assertNotIn("/admin/", xml)

    def test_classic_app_route_is_excluded_from_indexing(self):
        response = self.client.get("/app/classic/")

        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
