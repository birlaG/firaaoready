from rest_framework.test import APITestCase

from .models import AppAppearance, User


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
