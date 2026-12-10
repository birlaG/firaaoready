from datetime import timedelta

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from . import counter
from .chai import _mutual_preferences
from .models import (Business, ChaiInviteSettings, ChaiMatch, ChaiRequest, ChaiRequestInvite,
                     ChaiReport, CoinAccount, CoinTransaction, CustomerProfile, Notification, PurchaseEntry,
                     Subscription, User)


@override_settings(CHAI_INVITE_ENABLED=True)
class ChaiInviteTests(APITestCase):
    def setUp(self):
        now = timezone.now()
        self.owner = User.objects.create_user(username="9100000001", password="password1", role="owner")
        Subscription.objects.create(owner=self.owner, trial_ends=now + timedelta(days=10))
        self.shop = Business.objects.create(owner=self.owner, name="Corner Chai", shop_code="chai01")
        self.config = ChaiInviteSettings.objects.create(pk=1, bonus_coins=25)

    def make_customer(self, mobile, *, gender="unspecified", match_pref="anyone", name="Customer", join_shop=True):
        user = User.objects.create_user(
            username=mobile,
            password="password1",
            first_name=name,
            role="customer",
            phone_verified=True,
            dob=timezone.localdate().replace(year=timezone.localdate().year - 25),
            gender=gender,
            match_pref=match_pref,
            last_login=timezone.now(),
        )
        profile = CustomerProfile.objects.create(user=user, business=self.shop) if join_shop else None
        return user, profile

    def request_data(self, shop_code=None):
        now = timezone.now()
        return {
            "shop_code": shop_code or self.shop.shop_code,
            "time_slot_start": (now + timedelta(minutes=5)).isoformat(),
            "time_slot_end": (now + timedelta(minutes=25)).isoformat(),
            "item": "tea",
            "pay_type": "split",
            "topic": "cricket",
            "note": "A short hello",
        }

    def create_request(self, user):
        self.client.force_authenticate(user)
        response = self.client.post("/api/chai/requests/", self.request_data(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return ChaiRequest.objects.get(pk=response.data["id"])

    def test_only_mutually_compatible_users_are_invited(self):
        requester, _ = self.make_customer("9100000010", gender="male", match_pref="opposite")
        eligible, _ = self.make_customer("9100000011", gender="female")
        incompatible, _ = self.make_customer("9100000012", gender="male")
        chai_request = self.create_request(requester)
        invited = set(chai_request.invites.values_list("invited_user_id", flat=True))
        self.assertIn(eligible.id, invited)
        self.assertNotIn(incompatible.id, invited)
        self.assertTrue(_mutual_preferences(requester, eligible))

    def test_profile_created_request_joins_shop_notifies_shop_and_reports_reward(self):
        requester, _ = self.make_customer("9100000015", join_shop=False)
        self.make_customer("9100000016")
        self.client.force_authenticate(requester)
        response = self.client.post("/api/chai/requests/", self.request_data(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(CustomerProfile.objects.filter(user=requester, business=self.shop, status="active").exists())
        self.assertEqual(response.data["bonus_coins"], 25)
        self.assertEqual(response.data["invites_sent"], 1)
        self.assertTrue(Notification.objects.filter(user=self.owner, text__contains="Chai Invite request from Customer").exists())
        self.assertTrue(Notification.objects.filter(user=self.owner, text__contains="Chai Invite request from Customer",
                                                    link="/app/#/chai").exists())

    def test_shop_inbox_lists_its_requests_and_rejects_other_shops(self):
        requester, _ = self.make_customer("9100000027")
        chai_request = self.create_request(requester)

        self.client.force_authenticate(self.owner)
        response = self.client.get(f"/api/b/{self.shop.shop_code}/chai/requests/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["id"], chai_request.id)
        self.assertEqual(response.data[0]["customer"], "Customer")
        self.assertEqual(response.data[0]["invites_sent"], 0)

        other_owner = User.objects.create_user(username="9100000028", password="password1", role="owner")
        other_shop = Business.objects.create(owner=other_owner, name="Other shop", shop_code="other1")
        forbidden = self.client.get(f"/api/b/{other_shop.shop_code}/chai/requests/")
        self.assertEqual(forbidden.status_code, 403)

    def test_nearby_partner_shop_customer_is_invited_and_joins_only_after_accepting(self):
        self.shop.lat, self.shop.lng = 23.2000, 77.4000
        self.shop.save(update_fields=["lat", "lng"])
        nearby_shop = Business.objects.create(
            owner=self.owner, name="Nearby Store", shop_code="near01", lat=23.2150, lng=77.4100
        )
        distant_shop = Business.objects.create(
            owner=self.owner, name="Distant Store", shop_code="far001", lat=23.3000, lng=77.5000
        )
        requester, _ = self.make_customer("9100000017")
        nearby, _ = self.make_customer("9100000018", join_shop=False)
        distant, _ = self.make_customer("9100000019", join_shop=False)
        CustomerProfile.objects.create(user=nearby, business=nearby_shop)
        CustomerProfile.objects.create(user=distant, business=distant_shop)
        chai_request = self.create_request(requester)

        invitees = set(chai_request.invites.values_list("invited_user_id", flat=True))
        self.assertIn(nearby.id, invitees)
        self.assertNotIn(distant.id, invitees)
        self.assertFalse(CustomerProfile.objects.filter(user=nearby, business=self.shop).exists())

        self.client.force_authenticate(nearby)
        response = self.client.post(f"/api/chai/requests/{chai_request.id}/accept/", {}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(CustomerProfile.objects.filter(user=nearby, business=self.shop, status="active").exists())

    def test_customer_without_any_shop_profile_can_accept(self):
        requester, _ = self.make_customer("9100000025")
        unlinked, _ = self.make_customer("9100000026", join_shop=False)
        chai_request = self.create_request(requester)
        self.assertIn(unlinked.id, chai_request.invites.values_list("invited_user_id", flat=True))

        self.client.force_authenticate(unlinked)
        response = self.client.post(f"/api/chai/requests/{chai_request.id}/accept/", {}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(CustomerProfile.objects.filter(user=unlinked, business=self.shop, status="active").exists())

    def test_shop_discovery_includes_reward_for_central_request_form(self):
        response = self.client.get("/api/shops/discover/")
        self.assertEqual(response.status_code, 200)
        shop = next(row for row in response.data["shops"] if row["shop_code"] == self.shop.shop_code)
        self.assertTrue(shop["chai_enabled"])
        self.assertEqual(shop["chai_bonus_coins"], 25)

    def test_widening_overrides_requester_but_not_invitee_preference(self):
        requester, _ = self.make_customer("9100000020", gender="female", match_pref="women_only")
        same_gender_required, _ = self.make_customer("9100000021", gender="male", match_pref="same")
        anyone, _ = self.make_customer("9100000022", gender="male")
        self.assertFalse(_mutual_preferences(requester, same_gender_required, widened=True))
        self.assertTrue(_mutual_preferences(requester, anyone, widened=True))

    def test_only_one_invited_user_can_accept(self):
        requester, _ = self.make_customer("9100000030")
        first, _ = self.make_customer("9100000031")
        second, _ = self.make_customer("9100000032")
        chai_request = self.create_request(requester)
        self.assertEqual(chai_request.invites.count(), 2)

        self.client.force_authenticate(first)
        winner = self.client.post(f"/api/chai/requests/{chai_request.id}/accept/", {}, format="json")
        self.assertEqual(winner.status_code, 201, winner.data)

        self.client.force_authenticate(second)
        late = self.client.post(f"/api/chai/requests/{chai_request.id}/accept/", {}, format="json")
        self.assertEqual(late.status_code, 409)
        self.assertEqual(ChaiMatch.objects.filter(request=chai_request).count(), 1)

    def test_daily_request_and_accept_limits(self):
        self.config.daily_request_limit = 1
        self.config.daily_accept_limit = 1
        self.config.save()
        requester, _ = self.make_customer("9100000040")
        accepter, _ = self.make_customer("9100000041")
        other_requester, _ = self.make_customer("9100000042")
        first_request = self.create_request(requester)
        self.client.force_authenticate(requester)
        capped = self.client.post("/api/chai/requests/", self.request_data(), format="json")
        self.assertEqual(capped.status_code, 400)

        other_request = self.create_request(other_requester)
        self.client.force_authenticate(accepter)
        accepted = self.client.post(f"/api/chai/requests/{first_request.id}/accept/", {}, format="json")
        self.assertEqual(accepted.status_code, 201, accepted.data)
        capped_accept = self.client.post(f"/api/chai/requests/{other_request.id}/accept/", {}, format="json")
        self.assertEqual(capped_accept.status_code, 400)

    def test_both_shop_scans_credit_ledger_and_record_visits(self):
        requester, requester_profile = self.make_customer("9100000050")
        accepter, accepter_profile = self.make_customer("9100000051")
        now = timezone.now()
        chai_request = ChaiRequest.objects.create(
            requester=requester,
            shop=self.shop,
            time_slot_start=now - timedelta(minutes=1),
            time_slot_end=now + timedelta(minutes=20),
            expires_at=now + timedelta(minutes=20),
            item="tea",
            pay_type="split",
            topic="study",
            status="matched",
        )
        match = ChaiMatch.objects.create(request=chai_request, accepter=accepter)
        code = counter.current(self.shop)[0]

        self.client.force_authenticate(requester)
        first = self.client.post(f"/api/chai/matches/{match.id}/scan/", {"counter_code": code}, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data["status"], "active")

        self.client.force_authenticate(accepter)
        second = self.client.post(f"/api/chai/matches/{match.id}/scan/", {"counter_code": code}, format="json")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["status"], "completed")
        self.assertEqual(CoinAccount.objects.get(profile=requester_profile).balance, 25)
        self.assertEqual(CoinAccount.objects.get(profile=accepter_profile).balance, 25)
        self.assertEqual(CoinTransaction.objects.filter(reason="chai", delta=25).count(), 2)
        self.assertEqual(PurchaseEntry.objects.filter(profile__in=(requester_profile, accepter_profile), status="approved").count(), 2)

    def test_chat_is_private_and_limits_message_length(self):
        requester, _ = self.make_customer("9100000060")
        accepter, _ = self.make_customer("9100000061")
        outsider, _ = self.make_customer("9100000062")
        chai_request = ChaiRequest.objects.create(
            requester=requester,
            shop=self.shop,
            time_slot_start=timezone.now(),
            time_slot_end=timezone.now() + timedelta(minutes=20),
            expires_at=timezone.now() + timedelta(minutes=20),
            item="coffee",
            pay_type="treat",
            topic="music",
            status="matched",
        )
        match = ChaiMatch.objects.create(request=chai_request, accepter=accepter)
        self.client.force_authenticate(outsider)
        hidden = self.client.get(f"/api/chai/matches/{match.id}/messages/")
        self.assertEqual(hidden.status_code, 404)

        self.client.force_authenticate(requester)
        too_long = self.client.post(f"/api/chai/matches/{match.id}/messages/", {"body": "x" * 201}, format="json")
        self.assertEqual(too_long.status_code, 400)
        safe = self.client.post(f"/api/chai/matches/{match.id}/messages/", {"body": "<b>On my way</b>"}, format="json")
        self.assertEqual(safe.status_code, 201)
        self.assertEqual(safe.data["body"], "On my way")

    def test_three_reports_suspend_access(self):
        reported, _ = self.make_customer("9100000070")
        for number in range(3):
            reporter, _ = self.make_customer(f"910000007{number + 1}")
            now = timezone.now()
            chai_request = ChaiRequest.objects.create(
                requester=reporter,
                shop=self.shop,
                time_slot_start=now,
                time_slot_end=now + timedelta(minutes=20),
                expires_at=now + timedelta(minutes=20),
                item="tea",
                pay_type="split",
                topic="cricket",
                status="matched",
            )
            match = ChaiMatch.objects.create(request=chai_request, accepter=reported)
            self.client.force_authenticate(reporter)
            response = self.client.post(f"/api/chai/matches/{match.id}/report/", {"reason": "Inappropriate behavior"}, format="json")
            self.assertEqual(response.status_code, 201)
        reported.refresh_from_db()
        self.assertTrue(reported.chai_suspended)
        self.assertEqual(ChaiReport.objects.filter(reported_user=reported).count(), 3)

    def test_admin_stats_page_renders(self):
        admin = User.objects.create_superuser(username="9100000080", password="password1")
        self.client.force_authenticate(user=None)
        self.client.force_login(admin)
        response = self.client.get("/admin/core/chaiinvitesettings/stats/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Chai Invite stats")

    @override_settings(DEBUG=True, NOTIFY_WEBHOOK_URL="")
    def test_phone_verification_returns_local_code_and_verifies(self):
        user, _ = self.make_customer("9100000090")
        user.phone_verified = False
        user.save(update_fields=["phone_verified"])
        self.client.force_authenticate(user)
        sent = self.client.post("/api/chai/phone/otp/", {}, format="json")
        self.assertEqual(sent.status_code, 200, sent.data)
        self.assertRegex(sent.data["dev_otp"], r"^\d{6}$")
        verified = self.client.post("/api/chai/phone/verify/", {"otp": sent.data["dev_otp"]}, format="json")
        self.assertEqual(verified.status_code, 200, verified.data)
        user.refresh_from_db()
        self.assertTrue(user.phone_verified)