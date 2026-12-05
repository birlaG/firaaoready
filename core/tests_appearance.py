from rest_framework.test import APITestCase
from django.test import override_settings

from .models import AppAppearance, DonationLinkSettings, User
from .pages import ASSET_VERSION


class AppAppearanceTests(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user("9200000001", password="secret1", role="owner")
        self.superuser = User.objects.create_superuser("9200000002", password="secret1", role="owner")

    def test_design_is_public_and_shell_uses_the_global_value(self):
        response = self.client.get("/api/app/appearance/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["design"], "minimal")
        self.assertEqual(set(response.data["designs"]), {"minimal", "aurora", "brutal", "midnight", "organic"})

        AppAppearance.objects.create(pk=1, design="aurora")
        shell = self.client.get("/app/")
        self.assertContains(shell, '<html lang="en" data-design="aurora">', html=False)

    def test_donation_link_is_hidden_until_configured_and_opens_in_a_new_tab(self):
        shell = self.client.get("/app/")
        self.assertContains(shell, 'window.OFFLET_DONATION_URL="";', html=False)

        DonationLinkSettings.objects.create(donation_url="https://donate.example.org/?ref=app&source=header")
        shell = self.client.get("/app/")
        self.assertContains(
            shell,
            'window.OFFLET_DONATION_URL="https://donate.example.org/?ref=app\\u0026source=header";',
            html=False,
        )
        classic = self.client.get("/app/classic/")
        self.assertContains(classic, 'href="https://donate.example.org/?ref=app&amp;source=header"')
        self.assertContains(classic, 'target="_blank" rel="noopener noreferrer"')
        self.assertContains(classic, f'src="/static/app/donate-icon.png?v={ASSET_VERSION}"')
        self.assertContains(
            shell,
            f'window.OFFLET_DONATION_ICON="/static/app/donate-icon.png?v={ASSET_VERSION}";',
            html=False,
        )

    def test_invalid_donation_link_scheme_is_not_published(self):
        DonationLinkSettings.objects.create(donation_url="javascript:alert(1)")
        shell = self.client.get("/app/")
        self.assertContains(shell, 'window.OFFLET_DONATION_URL="";', html=False)

    def test_branding_palette_follows_each_global_design(self):
        palettes = {
            "minimal": ("#5e35b1", "#7a4bd1"),
            "aurora": ("#6654d9", "#a7a0ff"),
            "brutal": ("#b33a20", "#ff5c35"),
            "midnight": ("#ad9bff", "#6b56c5"),
            "organic": ("#47785b", "#79a985"),
        }
        for design, (brand, icon_start) in palettes.items():
            with self.subTest(design=design):
                AppAppearance.objects.update_or_create(pk=1, defaults={"design": design})
                shell = self.client.get("/app/")
                self.assertContains(shell, f'<meta name="theme-color" content="{brand}">')
                self.assertContains(shell, f'/icon.svg?design={design}')
                self.assertContains(shell, "<title>OFFLet | Digital Loyalty Rewards for Local Shops</title>")
                manifest = self.client.get("/manifest.json").json()
                self.assertEqual(manifest["theme_color"], brand)
                self.assertEqual(manifest["background_color"], "#ffffff")
                self.assertIn({"src": "/static/app/offlet-icon-192.png", "sizes": "192x192",
                               "type": "image/png", "purpose": "any"}, manifest["icons"])
                self.assertIn({"src": "/static/app/offlet-icon-maskable-512.png", "sizes": "512x512",
                               "type": "image/png", "purpose": "maskable"}, manifest["icons"])
                self.assertContains(shell, f'<div class="startup-splash" style="--splash-brand:{brand}"')
                self.assertContains(self.client.get(f"/icon.svg?design={design}"), f'stop-color="{icon_start}"')

    def test_startup_splash_shows_brand_name_and_rewards_icon(self):
        shell = self.client.get("/app/")

        self.assertContains(shell, '<strong class="startup-title" aria-label="OFFLet">')
        self.assertContains(shell, '<span class="startup-off" aria-hidden="true">OFF</span>')
        self.assertContains(shell, '<span class="startup-let" aria-hidden="true">Let</span>')
        self.assertContains(shell, f'src="/static/app/offlet-gift-box.svg?v={ASSET_VERSION}"')
        self.assertEqual(shell.content.decode().count('class="startup-splash"'), 1)
        self.assertContains(shell, 'class="startup-badge startup-badge--coin"')
        self.assertContains(shell, 'class="startup-badge startup-badge--offer"')
        self.assertContains(shell, 'class="startup-tagline">Rewards, coins &amp; offers')
        self.assertContains(shell, '<div id="root"></div>')
        self.assertContains(shell, "Promise.all([splashMinimum,appReady])")
        self.assertContains(shell, "OFFLet could not load")
        self.assertContains(shell, "location.reload()")
        for element in ("startup-mark", "startup-feature", "startup-loader"):
            self.assertNotContains(shell, element)

    def test_only_superusers_can_publish_a_global_design(self):
        self.client.force_authenticate(self.owner)
        denied = self.client.patch("/api/app/appearance/", {"design": "midnight"}, format="json")
        self.assertEqual(denied.status_code, 403)
        self.assertFalse(AppAppearance.objects.filter(pk=1).exists())

        self.client.force_authenticate(self.superuser)
        updated = self.client.patch("/api/app/appearance/", {"design": "midnight"}, format="json")
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.data["design"], "midnight")
        self.assertTrue(self.client.get("/api/me/profile/").data["is_superuser"])

    def test_invalid_global_design_is_rejected(self):
        self.client.force_authenticate(self.superuser)
        response = self.client.patch("/api/app/appearance/", {"design": "unknown"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(AppAppearance.objects.filter(pk=1).exists())

    def test_android_assetlinks_requires_and_returns_signing_fingerprint(self):
        response = self.client.get("/.well-known/assetlinks.json")
        self.assertEqual(response.status_code, 404)

        fingerprint = "AA:" * 31 + "AA"
        with override_settings(ANDROID_TWA_PACKAGE_ID="in.offlet.app",
                               ANDROID_TWA_SHA256_CERT_FINGERPRINTS=(fingerprint,)):
            response = self.client.get("/.well-known/assetlinks.json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [{
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": "in.offlet.app",
                "sha256_cert_fingerprints": [fingerprint],
            },
        }])
