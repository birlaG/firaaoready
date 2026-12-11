"""v2 API: wallet, customer CRM, campaigns, insights, boosts, perks, services, bookings, feedback, blueprints."""
from datetime import date, timedelta
import json
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from . import blueprints, engage, services
from .models import (AuditLog, Booking, Boost, Business, CoinAccount, CoinProgram, CoinRedemption, CoinReward,
                     CoinTransaction, CustomerProfile, Feedback, OfferInterest, PurchaseEntry, Reward, RewardGrant,
                     RewardRedemptionRequest, ScratchCampaign, ScratchTicket, Service, ShopOffer,
                     ShopOfferItem, ShopOfferMedia, SocialFollowClaim, can_manage)
from .notify import announce_shop_customers, push
from .serializers import (BoostSerializer, BookingSerializer, FeedbackSerializer, ServiceSerializer,
                          ShopOfferSerializer)


# --------------------------------------------------------------------------- helpers
def _owner_biz(request, code):
    return get_object_or_404(Business, shop_code=code, owner=request.user)


def _mgr_biz(request, code):
    biz = get_object_or_404(Business, shop_code=code)
    if not can_manage(request.user, biz):
        raise PermissionDenied()
    return biz


def _customer(request):
    if request.user.role != "customer":
        raise PermissionDenied("Customer account required.")
    return request.user


def _managers(biz):
    return [biz.owner] + [s.user for s in biz.staff.select_related("user")]


def _dec(v, field="value"):
    try:
        d = Decimal(str(v))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError(f"Enter a valid {field}.")
    if not d.is_finite() or d < 0 or d > Decimal("99999999.99"):
        raise ValidationError(f"Enter a valid {field}.")
    return d.quantize(Decimal("0.01"))


def _offer_end_date(raw):
    """Optional last day of an offer (YYYY-MM-DD, today or later)."""
    if raw in (None, ""):
        return None
    try:
        d = date.fromisoformat(str(raw)[:10])
    except ValueError:
        raise ValidationError("Enter the end date as YYYY-MM-DD.")
    if d < timezone.localdate():
        raise ValidationError("The end date cannot be in the past.")
    return d


def _offer_item_image(image):
    if not image:
        return
    if image.size > 5 * 1024 * 1024:
        raise ValidationError("Product images must be 5 MB or smaller.")
    if image.content_type not in ("image/jpeg", "image/png", "image/webp"):
        raise ValidationError("Upload a JPEG, PNG or WebP product image.")


def _offer_item_video(video):
    if not video:
        return
    if video.size > 25 * 1024 * 1024:
        raise ValidationError("Product videos must be 25 MB or smaller.")
    if video.content_type not in ("video/mp4", "video/webm", "video/quicktime"):
        raise ValidationError("Upload an MP4, WebM or MOV product video.")


# --------------------------------------------------------------------------- session
@api_view(["POST"])
def logout(request):
    Token.objects.filter(user=request.user).delete()  # also signs out other devices
    return Response(status=204)


# --------------------------------------------------------------------------- customer
@api_view(["GET"])
def wallet(request):
    return Response(engage.wallet(_customer(request)))


@api_view(["GET"])
def customer_shop(request, code):
    """One call for the customer's view of one shop (after joining)."""
    user = _customer(request)
    p = get_object_or_404(CustomerProfile, user=user, business__shop_code=code)
    biz = p.business
    st = engage.shop_state(p)
    entries = p.entries.select_related("task").order_by("-created_at", "-id")
    if p.history_hidden_before:
        entries = entries.filter(created_at__gte=p.history_hidden_before)
    recent_bookings = Booking.objects.filter(profile=p).select_related(
        "service", "profile__user", "profile__business").order_by("-starts_at")[:10]
    code_ = engage.ensure_ref_code(p)
    now = timezone.now()
    counted = PurchaseEntry.objects.filter(profile=p).exclude(status="rejected")
    last = counted.order_by("-created_at").first()
    wait = max(0, int(biz.cooldown_minutes * 60 - (now - last.created_at).total_seconds())) if last else 0
    used_today = counted.filter(created_at__date=timezone.localdate()).count()
    st.update({
        "cooldown_seconds": wait, "daily_cap": biz.daily_cap, "entries_left_today": max(0, biz.daily_cap - used_today),
        "pending_count": p.entries.filter(status="pending").count(),
        "approval_mode": biz.approval_mode, "joined_at": p.joined_at,
    })
    st.update({
        "shop": biz.name, "shop_code": biz.shop_code, "live": biz.is_live, "consent": p.marketing_consent,
        "status": p.status, "bookings_enabled": biz.bookings_enabled,
        "offer_interest_item_ids": list(p.offer_interests.filter(
            status__in=("new", "contacted")
        ).order_by("-created_at").values_list("item_id", flat=True)[:100]),
        "entries": [{"id": e.id, "task_title": e.task.title if e.task_id else "Coin purchase",
                     "task_type": e.task.type if e.task_id else "coin_only", "value": str(e.value),
                     "credited": str(e.credited_value if e.credited_value is not None else e.value),
                     "multiplier": e.multiplier, "status": e.status, "created_at": e.created_at,
                     "rated": hasattr(e, "feedback"),
                     "bill_url": f"/api/entries/{e.pk}/bill/" if e.bill_photo else ""}
                    for e in entries[:15]],
        "bookings": BookingSerializer(recent_bookings, many=True).data,
        "referral_code": code_, "referral_url": f"{settings.BASE_URL}/b/{biz.shop_code}/?ref={code_}",
        "referral_reward": next((r.title for r in biz.perk_rewards.filter(trigger="referral")[:1]), ""),
        "friends_referred": p.referred.count(),
    })
    account = CoinAccount.objects.filter(profile=p).first()
    coin_config = getattr(biz, "coin_program", None)
    coins_enabled = bool(coin_config and coin_config.enabled)
    balance = account.balance if account else 0
    coin_rewards = [{"id": r.id, "title": r.title, "description": r.description, "cost": r.cost}
                    for r in biz.coin_rewards.filter(active=True)] if coins_enabled else []
    next_reward = next((r for r in coin_rewards if r["cost"] > balance), None)
    history = list(account.transactions.select_related("redemption__reward")[:25]) if account else []
    st["coins"] = {
        "enabled": coins_enabled,
        "balance": balance,
        "rewards": coin_rewards,
        "next_reward": ({**next_reward, "needed": next_reward["cost"] - balance,
                         "pct": int(100 * balance / next_reward["cost"])} if next_reward else None),
        "rules": ({"spend_per_coin": coin_config.spend_per_coin, "visit_coins": coin_config.visit_coins,
                   "welcome_bonus": coin_config.welcome_bonus, "referrer_bonus": coin_config.referrer_bonus,
                   "friend_bonus": coin_config.friend_bonus, "daily_cap": coin_config.daily_cap}
                  if coins_enabled else None),
        "lifetime": (account.transactions.filter(delta__gt=0).exclude(kind="refund")
                     .aggregate(n=Sum("delta"))["n"] or 0) if account else 0,
        "history": [{"id": t.id, "delta": t.delta, "kind": t.kind, "reason": t.reason,
                     "title": t.redemption.reward.title if t.redemption_id else "",
                     "at": t.created_at} for t in history],
        "pending_purchases": [{
            "id": e.id, "amount": str(e.value), "created_at": e.created_at,
        } for e in p.entries.filter(task__isnull=True, status="pending").order_by("-created_at")[:3]
            ] if coins_enabled else [],
        "redemptions": [{
            "id": r.id, "title": r.reward.title, "coins": r.coins_cost, "status": r.status,
            "code": f"CR-{r.id:05d}", "requested_at": r.requested_at,
        } for r in p.coin_redemptions.select_related("reward").order_by("-requested_at")[:10]],
    }
    friends = list(p.referred.select_related("user").order_by("-joined_at")[:30])
    bought = set(AuditLog.objects.filter(
        business=biz, action="perk_referral", ref__in=[str(f.id) for f in friends]).values_list("ref", flat=True))
    st["referral"] = {
        "code": code_, "url": st["referral_url"], "reward": st["referral_reward"],
        "joined": p.referred.count(),
        "purchased": AuditLog.objects.filter(business=biz, action="perk_referral",
                                             ref__in=[str(x) for x in p.referred.values_list("id", flat=True)]).count(),
        "coins_earned": (account.transactions.filter(kind="bonus", reason="referrer").aggregate(n=Sum("delta"))["n"] or 0) if account else 0,
        "referrer_bonus": coin_config.referrer_bonus if coins_enabled else 0,
        "friend_bonus": coin_config.friend_bonus if coins_enabled else 0,
        "friends": [{"name": (f.user.first_name or "Friend").split(" ")[0], "status": "purchased" if str(f.id) in bought else "joined",
                     "joined_at": f.joined_at} for f in friends],
        "invited_by": ((p.referred_by.user.first_name or "a friend").split(" ")[0] if p.referred_by_id else ""),
        "invited_pending": bool(p.referred_by_id and not AuditLog.objects.filter(
            business=biz, action="perk_referral", ref=str(p.id)).exists()),
    }
    st["scratch_tickets"] = [{
        "id": ticket.id, "revealed": bool(ticket.revealed_at), "is_winner": ticket.is_winner if ticket.revealed_at else None,
        "prize_title": ticket.prize_title if ticket.revealed_at and ticket.is_winner else "",
        "reward_code": ticket.reward_grant.code if ticket.reward_grant_id else "",
        "issued_at": ticket.issued_at,
    } for ticket in p.scratch_tickets.filter(valid=True).select_related("reward_grant").order_by("-issued_at")[:20]]
    social_reward = biz.perk_rewards.filter(trigger="social").first()
    follow_claim = SocialFollowClaim.objects.filter(profile=p).select_related("reward_grant__reward").first()
    st["social_follow_reward"] = _perk(social_reward) if social_reward else None
    st["social_follow_claim"] = ({
        "status": follow_claim.status,
        "requested_at": follow_claim.requested_at,
        "reward_title": (follow_claim.reward_grant.reward.title if follow_claim.reward_grant_id
                         else social_reward.title if social_reward else ""),
    } if follow_claim else None)
    return Response(st)


@api_view(["POST", "DELETE"])
@transaction.atomic
def reward_redemption_request(request, grant_id):
    user = _customer(request)
    grant = get_object_or_404(
        RewardGrant.objects.select_for_update().select_related("profile__business", "reward"),
        pk=grant_id, profile__user=user,
    )
    if request.method == "DELETE":
        redemption = get_object_or_404(
            RewardRedemptionRequest.objects.select_for_update(),
            grant=grant, status="pending",
        )
        redemption.status = "cancelled"
        redemption.reviewed_at = timezone.now()
        redemption.save(update_fields=["status", "reviewed_at"])
        return Response({"status": redemption.status})

    biz = grant.profile.business
    now = timezone.now()
    if grant.profile.status != "active" or not biz.is_live:
        raise ValidationError("This shop is not accepting reward requests right now.")
    if grant.status != "active" or grant.expires_at <= now:
        raise ValidationError("This reward is no longer available.")
    redemption, created = RewardRedemptionRequest.objects.get_or_create(grant=grant, status="pending")
    if created:
        name = user.first_name or "A customer"
        for manager in _managers(biz):
            push(manager, f"{name} requested {grant.reward.title} at {biz.name}.", link="/app/")
    return Response({"id": redemption.pk, "status": redemption.status}, status=201 if created else 200)


@api_view(["GET"])
def reward_redemption_requests(request, code):
    biz = _mgr_biz(request, code)
    pending = RewardRedemptionRequest.objects.filter(
        grant__profile__business=biz, status="pending", grant__status="active",
        grant__expires_at__gt=timezone.now(),
    ).select_related("grant__profile__user", "grant__reward").order_by("requested_at", "id")
    return Response([{
        "id": item.pk, "customer": item.grant.profile.user.first_name or "Customer",
        "mobile_last4": item.grant.profile.user.username[-4:], "reward": item.grant.reward.title,
        "item_name": item.grant.reward.item_name, "terms": item.grant.reward.terms,
        "expires_at": item.grant.expires_at, "requested_at": item.requested_at,
    } for item in pending])


@api_view(["POST"])
@transaction.atomic
def reward_redemption_review(request, code, pk):
    biz = _mgr_biz(request, code)
    action = request.data.get("action")
    if action not in ("approve", "decline"):
        raise ValidationError("Choose approve or decline.")
    existing = get_object_or_404(
        RewardRedemptionRequest.objects.select_related("grant"),
        pk=pk, grant__profile__business=biz,
    )
    grant = get_object_or_404(
        RewardGrant.objects.select_for_update().select_related("profile__user", "profile__business", "reward"),
        pk=existing.grant_id, profile__business=biz,
    )
    redemption = get_object_or_404(
        RewardRedemptionRequest.objects.select_for_update(),
        pk=pk, grant=grant,
    )
    if redemption.status != "pending":
        raise ValidationError("This redemption request has already been reviewed.")
    now = timezone.now()
    if action == "approve":
        if grant.status != "active" or grant.expires_at <= now:
            raise ValidationError("This reward is no longer available.")
        grant.status, grant.redeemed_at = "used", now
        grant.save(update_fields=["status", "redeemed_at"])
        redemption.status = "approved"
        message = f"{biz.name} approved your redemption of {grant.reward.title}."
    else:
        redemption.status = "declined"
        message = f"{biz.name} declined your redemption request for {grant.reward.title}. The reward is still available."
    redemption.reviewed_at, redemption.reviewed_by = now, request.user
    redemption.save(update_fields=["status", "reviewed_at", "reviewed_by"])
    push(grant.profile.user, message, link=f"/b/{biz.shop_code}/?tab=rewards")
    return Response({"status": redemption.status})


@api_view(["POST"])
def feedback_submit(request):
    user = _customer(request)
    d = request.data
    try:
        rating = int(d.get("rating"))
    except (TypeError, ValueError):
        raise ValidationError("Choose a rating from 1 to 5.")
    if not 1 <= rating <= 5:
        raise ValidationError("Choose a rating from 1 to 5.")
    comment = str(d.get("comment", "")).strip()[:300]
    if d.get("entry"):
        target = get_object_or_404(PurchaseEntry, pk=d["entry"], profile__user=user, status="approved")
        profile, kw = target.profile, {"entry": target}
    elif d.get("booking"):
        target = get_object_or_404(Booking, pk=d["booking"], profile__user=user, status="completed")
        profile, kw = target.profile, {"booking": target}
    else:
        raise ValidationError("Nothing to rate.")
    if hasattr(target, "feedback"):
        raise ValidationError("You already rated this visit.")
    fb = Feedback.objects.create(profile=profile, rating=rating, comment=comment, **kw)
    if rating <= 2:  # a private heads-up lets the owner fix it before it becomes a lost customer
        who = user.first_name or "A customer"
        for m in _managers(profile.business):
            push(m, f"Low rating ({rating}★) from {who}: {comment or 'no comment'}", link="/app/#/insights")
    return Response(FeedbackSerializer(fb).data, status=201)


# --------------------------------------------------------------------------- owner: CRM, campaigns, insights
@api_view(["GET"])
def customers(request, code):
    biz = _owner_biz(request, code)
    rows, counts = engage.customer_rows(biz, request.GET.get("segment"), request.GET.get("q", "").strip(),
                                        request.GET.get("sort", "recent"))
    try:
        limit = max(1, min(int(request.GET.get("limit", 50)), 200))
        offset = max(0, int(request.GET.get("offset", 0)))
    except ValueError:
        limit, offset = 50, 0
    return Response({"count": len(rows), "segments": counts, "results": rows[offset:offset + limit]})


@api_view(["GET", "PATCH"])
def customer_detail(request, code, pid):
    biz = _owner_biz(request, code)
    p = get_object_or_404(CustomerProfile.objects.select_related("user"), pk=pid, business=biz)
    if request.method == "PATCH":
        if "note" in request.data:
            p.note = str(request.data["note"]).strip()[:300]
            p.save(update_fields=["note"])
    st = engage.shop_state(p)
    return Response({
        "id": p.id, "name": p.user.first_name or "…" + p.user.username[-4:], "mobile": p.user.username,
        "status": p.status, "note": p.note, "joined_at": p.joined_at, "marketing_consent": p.marketing_consent,
        "visits": st["visits"], "last_visit": st["last_visit"], "tier": st["tier"], "streak": st["streak"],
        "rewards": st["rewards"][:10], "tasks": st["tasks"],
        "entries": [{"id": e.id, "task_title": e.task.title if e.task_id else "Coin purchase",
                     "value": str(e.value), "status": e.status,
                     "created_at": e.created_at, "multiplier": e.multiplier,
                     "bill_url": f"/api/entries/{e.pk}/bill/" if e.bill_photo else ""}
                    for e in p.entries.select_related("task").order_by("-created_at")[:15]],
        "ratings": FeedbackSerializer(p.feedback.order_by("-created_at")[:5], many=True).data,
        "referred": p.referred.count(),
    })


@api_view(["GET", "POST"])
def campaign(request, code):
    """Segment-targeted offer to customers who opted in. GET previews the audience size."""
    biz = _owner_biz(request, code)
    seg = (request.data.get("segment") if request.method == "POST" else request.GET.get("segment")) or "all"
    if seg != "all" and seg not in engage.SEGMENTS:
        raise ValidationError("Unknown audience.")
    rows, _ = engage.customer_rows(biz, None if seg == "all" else seg)
    ids = [r["id"] for r in rows if r["marketing_consent"] and r["status"] == "active"]
    if request.method == "GET":
        return Response({"audience": len(ids), "segment": seg})
    text = str(request.data.get("text", "")).strip()[:200]
    if not text:
        raise ValidationError("Write the offer text.")
    since = timezone.now() - timedelta(hours=24)
    sent_today = AuditLog.objects.filter(business=biz, action__startswith="campaign:", at__gte=since)
    if sent_today.filter(action=f"campaign:{seg}").exists():
        raise ValidationError("You already sent an offer to this audience today.")
    if sent_today.count() >= 3:
        raise ValidationError("Daily campaign limit reached (3). Customers should not be spammed.")
    for p in CustomerProfile.objects.filter(pk__in=ids).select_related("user"):
        push(p.user, f"{biz.name}: {text}", link=f"/b/{biz.shop_code}/?tab=earn")
    AuditLog.objects.create(business=biz, actor=request.user, action=f"campaign:{seg}", ref=str(len(ids)))
    return Response({"sent": len(ids)})


@api_view(["POST"])
def nudge_customer(request, code, pid):
    """One friendly reminder to one customer who agreed to offers. Max one per customer per 3 days, 20 a day per shop."""
    biz = _owner_biz(request, code)
    p = get_object_or_404(CustomerProfile.objects.select_related("user"), pk=pid, business=biz)
    if p.status != "active" or not p.marketing_consent:
        raise ValidationError("This customer has not agreed to receive offers.")
    now = timezone.now()
    if AuditLog.objects.filter(business=biz, action=f"nudge:{p.pk}", at__gte=now - timedelta(days=3)).exists():
        raise ValidationError("You already sent this customer a reminder in the last 3 days.")
    if AuditLog.objects.filter(business=biz, action__startswith="nudge:", at__gte=now - timedelta(hours=24)).count() >= 20:
        raise ValidationError("Daily reminder limit reached (20).")
    text = str(request.data.get("text", "")).strip()[:160] or "We miss you! Your next reward is waiting."
    push(p.user, f"{biz.name}: {text}", link=f"/b/{biz.shop_code}/?tab=earn")
    AuditLog.objects.create(business=biz, actor=request.user, action=f"nudge:{p.pk}", ref=str(p.pk))
    return Response({"sent": 1})


@api_view(["GET", "POST"])
@transaction.atomic
def winback(request, code):
    """Win-back gift: gives every consenting customer in a segment a real reward code (valid for a short time) and tells them.
    Shares the daily campaign limits so customers are never spammed."""
    from .models import RewardGrant
    biz = _owner_biz(request, code)
    seg = (request.data.get("segment") if request.method == "POST" else request.GET.get("segment")) or "lapsed"
    if seg not in engage.SEGMENTS or seg == "never":
        raise ValidationError("Choose who should get the gift.")
    rows, _ = engage.customer_rows(biz, seg)
    ids = [r["id"] for r in rows if r["marketing_consent"] and r["status"] == "active"]
    if request.method == "GET":
        return Response({"audience": len(ids), "segment": seg})
    title = str(request.data.get("title", "")).strip()[:120]
    if not title:
        raise ValidationError("Name the gift, for example: Free cookie.")
    offer_type = str(request.data.get("offer_type", "gift")).strip()
    type_map = {
        "percent_off": "percent_off",
        "flat_off": "flat_off",
        "free_item": "free_item",
        "fixed_price": "special_offer",
        "gift": "gift",
    }
    reward_type = type_map.get(offer_type)
    if not reward_type:
        raise ValidationError("Choose a valid offer type.")
    try:
        value = Decimal(str(request.data.get("value", 0) or 0))
        original_price = Decimal(str(request.data.get("original_price", 0) or 0))
        offer_price = Decimal(str(request.data.get("offer_price", 0) or 0))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("Offer prices and values must be numbers.")
    if reward_type == "percent_off" and not 1 <= value <= 100:
        raise ValidationError("Percentage discount must be from 1 to 100.")
    if reward_type == "flat_off" and value <= 0:
        raise ValidationError("Fixed discount must be greater than zero.")
    if reward_type == "special_offer" and offer_price <= 0:
        raise ValidationError("Set a fixed offer price.")
    item_name = str(request.data.get("item_name", "")).strip()[:120]
    if offer_type in ("free_item", "fixed_price") and not item_name:
        raise ValidationError("Add an item name.")
    offer_image = request.FILES.get("image")
    if offer_image:
        if offer_image.size > 5 * 1024 * 1024:
            raise ValidationError("The product image must be 5 MB or smaller.")
        if offer_image.content_type not in ("image/jpeg", "image/png", "image/webp"):
            raise ValidationError("Upload a JPEG, PNG or WebP product image.")
    try:
        days = int(request.data.get("expiry_days", 7))
    except (TypeError, ValueError):
        raise ValidationError("Valid days must be a number.")
    if not 1 <= days <= 60:
        raise ValidationError("The gift can be valid for 1 to 60 days.")
    if not ids:
        raise ValidationError("Nobody in this group has agreed to receive offers yet.")
    since = timezone.now() - timedelta(hours=24)
    sent_today = AuditLog.objects.filter(business=biz, action__startswith="campaign:", at__gte=since)
    if sent_today.filter(action=f"campaign:winback:{seg}").exists():
        raise ValidationError("You already sent a gift to this group today.")
    if sent_today.count() >= 3:
        raise ValidationError("Daily campaign limit reached (3). Customers should not be spammed.")
    text = str(request.data.get("text", "")).strip()[:100] or "We miss you! A gift is waiting for you."
    reward = Reward.objects.create(
        business=biz, trigger="winback", type=reward_type, title=title, value=value,
        expiry_days=days, terms=str(request.data.get("terms", "")).strip()[:300],
        item_name=item_name, original_price=original_price, offer_price=offer_price,
        image=offer_image,
    )
    for p in CustomerProfile.objects.filter(pk__in=ids).select_related("user"):
        g = RewardGrant.objects.create(profile=p, reward=reward, expires_at=timezone.now() + timedelta(days=days))
        push(p.user, f"{biz.name}: {text} {title}, code {g.code}.", link=f"/b/{biz.shop_code}/?tab=rewards")
    AuditLog.objects.create(business=biz, actor=request.user, action=f"campaign:winback:{seg}", ref=str(len(ids)))
    return Response({"sent": len(ids), "reward_id": reward.pk})


@api_view(["GET"])
def insights(request, code):
    try:
        days = int(request.GET.get("days", 30))
    except ValueError:
        days = 30
    return Response(engage.insights(_owner_biz(request, code), days))


@api_view(["GET"])
def feedback_list(request, code):
    biz = _owner_biz(request, code)
    qs = Feedback.objects.filter(profile__business=biz).select_related("profile__user").order_by("-created_at")
    return Response(FeedbackSerializer(qs[:30], many=True).data)


@api_view(["GET", "POST", "DELETE"])
@transaction.atomic
def shop_offers(request, code):
    biz = _owner_biz(request, code)
    if request.method == "GET":
        offers = biz.offers.prefetch_related("items")
        return Response(ShopOfferSerializer(offers, many=True).data)
    if request.method == "DELETE":
        biz.offers.filter(active=True).update(active=False)
        return Response({"removed": True})

    offer_type = str(request.data.get("offer_type", "")).strip()
    if offer_type not in dict(ShopOffer.TYPES):
        raise ValidationError("Choose percentage off, fixed price, or buy one get one.")
    value = _dec(request.data.get("value", 0) or 0, "discount")
    if offer_type == "percent_off" and not 1 <= value <= 100:
        raise ValidationError("Percentage off must be from 1 to 100.")
    if offer_type != "percent_off":
        value = Decimal("0")
    try:
        items = json.loads(request.data.get("items", "[]"))
    except (TypeError, ValueError):
        raise ValidationError("Add valid offer items.")
    if not isinstance(items, list) or not 1 <= len(items) <= 20:
        raise ValidationError("Add between 1 and 20 items.")

    title = str(request.data.get("title", "")).strip()[:80]
    ends_on = _offer_end_date(request.data.get("ends_on"))
    cleaned = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValidationError("Each item needs a name and price.")
        name = str(item.get("name", "")).strip()[:120]
        if not name:
            raise ValidationError("Add a name for every item.")
        price = _dec(item.get("price", 0), "item price")
        if price <= 0:
            raise ValidationError("Item price must be greater than zero.")
        offer_price = _dec(item.get("offer_price", 0) or 0, "offer price")
        if offer_type == "fixed_price" and (offer_price <= 0 or offer_price > price):
            raise ValidationError("Set a fixed offer price no higher than the item price.")
        if offer_type != "fixed_price":
            offer_price = Decimal("0")
        description = str(item.get("description", "")).strip()[:1000]
        image = request.FILES.get(f"image_{index}")
        video = request.FILES.get(f"video_{index}")
        _offer_item_image(image)
        _offer_item_video(video)
        gallery = []
        for media_index in range(4):
            gallery_image = request.FILES.get(f"media_image_{index}_{media_index}")
            _offer_item_image(gallery_image)
            if gallery_image:
                gallery.append(("image", gallery_image))
        cleaned.append((name, description, price, offer_price, image, video, gallery))

    with transaction.atomic():
        offer = ShopOffer.objects.create(business=biz, offer_type=offer_type, value=value, title=title, ends_on=ends_on)
        for name, description, price, offer_price, image, video, gallery in cleaned:
            item = ShopOfferItem.objects.create(
                offer=offer, name=name, description=description, price=price,
                offer_price=offer_price, image=image, video=video,
            )
            for position, (kind, media_file) in enumerate(gallery):
                ShopOfferMedia.objects.create(item=item, kind=kind, file=media_file, position=position)
    item_names = ", ".join(item[0] for item in cleaned[:3]) + (" and more" if len(cleaned) > 3 else "")
    offer_label = f"{value}% off" if offer_type == "percent_off" else (
        "fixed-price" if offer_type == "fixed_price" else "buy-one-get-one"
    )
    announce_shop_customers(
        biz, f"New {offer_label} offer at {biz.name}: {title or item_names}." + (f" Valid till {ends_on:%d %b}." if ends_on else ""),
        link=f"/b/{biz.shop_code}/",
    )
    offer = ShopOffer.objects.prefetch_related("items").get(pk=offer.pk)
    return Response(ShopOfferSerializer(offer).data, status=201)


@api_view(["PATCH", "DELETE"])
def shop_offer_detail(request, code, pk):
    biz = _owner_biz(request, code)
    offer = get_object_or_404(ShopOffer, pk=pk, business=biz)
    if request.method == "DELETE":
        images = list(offer.items.exclude(image="").values_list("image", flat=True))
        videos = list(offer.items.exclude(video="").values_list("video", flat=True))
        media_files = list(offer.items.values_list("media__file", flat=True).exclude(media__file=""))
        offer.delete()
        for file_name in images + videos + media_files:
            if file_name:
                default_storage.delete(file_name)
        return Response(status=204)
    changed = []
    if "active" in request.data:
        if not isinstance(request.data["active"], bool):
            raise ValidationError({"active": "Choose whether this offer is active."})
        offer.active = request.data["active"]
        changed.append("active")
    if "ends_on" in request.data:
        offer.ends_on = _offer_end_date(request.data["ends_on"])
        changed.append("ends_on")
    if "title" in request.data:
        offer.title = str(request.data["title"]).strip()[:80]
        changed.append("title")
    if not changed:
        raise ValidationError({"active": "Choose whether this offer is active."})
    offer.save(update_fields=changed)
    return Response(ShopOfferSerializer(offer).data)


@api_view(["DELETE"])
def shop_offer_item_detail(request, code, pk):
    biz = _owner_biz(request, code)
    item = get_object_or_404(
        ShopOfferItem.objects.select_related("offer"),
        pk=pk, offer__business=biz,
    )
    offer = item.offer
    image = item.image.name if item.image else ""
    video = item.video.name if item.video else ""
    media_files = [media.file.name for media in item.media.all() if media.file]
    item.delete()
    if not offer.items.exists():
        offer.delete()
    for file_name in ([image] if image else []) + ([video] if video else []) + media_files:
        if file_name:
            default_storage.delete(file_name)
    return Response(status=204)


def _offer_interest_data(interest):
    user = interest.profile.user
    item = interest.item
    return {
        "id": interest.id,
        "status": interest.status,
        "customer": user.get_full_name().strip() or user.username,
        "mobile": user.username,
        "item_id": item.id,
        "item": item.name,
        "offer": item.offer.title or item.offer.get_offer_type_display(),
        "message": interest.message,
        "created_at": interest.created_at,
    }


@api_view(["GET", "POST"])
def offer_interests(request, code):
    if request.method == "GET":
        biz = _owner_biz(request, code)
        interests = OfferInterest.objects.filter(
            item__offer__business=biz
        ).select_related("profile__user", "item__offer")[:50]
        return Response([_offer_interest_data(interest) for interest in interests])

    user = _customer(request)
    biz = get_object_or_404(Business, shop_code=code)
    if not biz.is_live:
        raise ValidationError("This shop is not accepting offer requests right now.")
    profile = get_object_or_404(CustomerProfile, user=user, business=biz, status="active")
    item_id = request.data.get("item_id")
    if not isinstance(item_id, int) or isinstance(item_id, bool):
        raise ValidationError({"item_id": "Choose a valid offer item."})
    item = get_object_or_404(
        ShopOfferItem.objects.select_related("offer", "offer__business"),
        pk=item_id, offer__business=biz, offer__active=True,
    )
    if item.offer.ends_on and item.offer.ends_on < timezone.localdate():
        raise ValidationError("This offer has ended.")
    message = request.data.get("message", "")
    if not isinstance(message, str):
        raise ValidationError({"message": "Enter a valid message."})
    message = message.strip()
    if len(message) > 240:
        raise ValidationError({"message": "Keep your message to 240 characters or fewer."})

    existing = OfferInterest.objects.filter(
        profile=profile, item=item, status__in=("new", "contacted")
    ).select_related("profile__user", "item__offer").first()
    if existing:
        return Response({"id": existing.id, "status": existing.status, "already_requested": True})

    interest, created = OfferInterest.objects.get_or_create(
        profile=profile, item=item, status="new", defaults={"message": message},
    )
    if created:
        customer = user.get_full_name().strip() or user.username
        push(
            biz.owner,
            f"Offer request: {customer[:50]} ({user.username[:24]}) wants {item.name}.",
            link="/app/#/campaigns",
        )
    return Response(
        {"id": interest.id, "status": interest.status, "already_requested": not created},
        status=201 if created else 200,
    )


@api_view(["PATCH"])
def offer_interest_detail(request, code, pk):
    biz = _owner_biz(request, code)
    interest = get_object_or_404(
        OfferInterest.objects.select_related("profile__user", "item__offer"),
        pk=pk, item__offer__business=biz,
    )
    status = request.data.get("status")
    if status not in ("contacted", "closed"):
        raise ValidationError({"status": "Choose contacted or closed."})
    interest.status = status
    interest.save(update_fields=("status", "updated_at"))
    return Response(_offer_interest_data(interest))


# --------------------------------------------------------------------------- owner: boosts, perks, blueprints
@api_view(["GET", "POST"])
def boosts(request, code):
    biz = _owner_biz(request, code)
    if request.method == "POST":
        s = BoostSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        s.save(business=biz)
        return Response(s.data, status=201)
    return Response(BoostSerializer(biz.boosts.order_by("-id"), many=True).data)


@api_view(["PATCH", "DELETE"])
def boost_detail(request, pk):
    b = get_object_or_404(Boost, pk=pk, business__owner=request.user)
    if request.method == "DELETE":
        b.delete()
        return Response(status=204)
    s = BoostSerializer(b, data=request.data, partial=True)
    s.is_valid(raise_exception=True)
    s.save()
    return Response(s.data)


def _perk(r):
    return {"title": r.title, "type": r.type, "value": str(r.value), "expiry_days": r.expiry_days, "terms": r.terms}


@api_view(["GET", "PUT"])
def perks(request, code):
    """Configure welcome, referral, and social-follow rewards for a shop."""
    biz = _owner_biz(request, code)
    if request.method == "PUT":
        new_perks = []
        with transaction.atomic():
            for trig in ("welcome", "referral", "social"):
                if trig not in request.data:
                    continue
                d = request.data[trig]
                cur = biz.perk_rewards.filter(trigger=trig).first()
                if not d:  # switch off but keep the row so rewards already in customers' wallets stay valid
                    if cur:
                        cur.trigger = "retired"
                        cur.save(update_fields=["trigger"])
                    continue
                title = str(d.get("title", "")).strip()[:120]
                rtype = d.get("type", "custom")
                if not title or rtype not in dict(Reward.TYPES):
                    raise ValidationError("Give the reward a title and a valid type.")
                try:
                    days = int(d.get("expiry_days", 30))
                except (TypeError, ValueError):
                    days = 30
                fields = {"title": title, "type": rtype, "value": _dec(d.get("value", 0)),
                          "expiry_days": max(1, min(days, 365)), "terms": str(d.get("terms", ""))[:300]}
                if cur:
                    for k, v in fields.items():
                        setattr(cur, k, v)
                    cur.save()
                else:
                    Reward.objects.create(business=biz, trigger=trig, **fields)
                    new_perks.append(title)
        if new_perks:
            names = ", ".join(new_perks)
            announce_shop_customers(
                biz, f"New reward at {biz.name}: {names}.",
                link=f"/b/{biz.shop_code}/?tab=earn",
            )
    out = {}
    for trig in ("welcome", "referral", "social"):
        r = biz.perk_rewards.filter(trigger=trig).first()
        out[trig] = _perk(r) if r else None
    return Response(out)


def _coin_int(data, key, current, lo, hi, label):
    try:
        v = int(data.get(key, current))
    except (TypeError, ValueError):
        raise ValidationError(f"{label} must be a whole number.")
    if not lo <= v <= hi:
        raise ValidationError(f"{label} must be between {lo} and {hi}.")
    return v


@api_view(["GET", "PUT"])
def coin_program(request, code):
    biz = _owner_biz(request, code)
    config, _ = CoinProgram.objects.get_or_create(business=biz)
    if request.method == "PUT":
        enabled = request.data.get("enabled", config.enabled)
        if not isinstance(enabled, bool):
            raise ValidationError("Choose whether Coin Rewards is enabled.")
        d = request.data
        config.enabled = enabled
        config.spend_per_coin = _coin_int(d, "spend_per_coin", config.spend_per_coin, 1, 100000, "Spend rate")
        config.daily_cap = _coin_int(d, "daily_cap", config.daily_cap, 1, 1000000, "Daily cap")
        config.welcome_bonus = _coin_int(d, "welcome_bonus", config.welcome_bonus, 0, 100000, "Welcome bonus")
        config.visit_coins = _coin_int(d, "visit_coins", config.visit_coins, 0, 100000, "Coins per visit")
        config.referrer_bonus = _coin_int(d, "referrer_bonus", config.referrer_bonus, 0, 100000, "Referrer bonus")
        config.friend_bonus = _coin_int(d, "friend_bonus", config.friend_bonus, 0, 100000, "Friend bonus")
        config.save()
    rewards = biz.coin_rewards.annotate(redemptions_count=Count("redemptions"))
    since = timezone.now() - timedelta(days=30)
    tx = CoinTransaction.objects.filter(account__profile__business=biz)
    stats = {
        "holders": CoinAccount.objects.filter(profile__business=biz, balance__gt=0).count(),
        "outstanding": CoinAccount.objects.filter(profile__business=biz).aggregate(n=Sum("balance"))["n"] or 0,
        "issued_30d": tx.filter(delta__gt=0, created_at__gte=since).exclude(kind="refund").aggregate(n=Sum("delta"))["n"] or 0,
        "redeemed_30d": CoinRedemption.objects.filter(profile__business=biz, status="approved", reviewed_at__gte=since).count(),
        "pending": CoinRedemption.objects.filter(profile__business=biz, status="pending").count(),
    }
    return Response({
        "enabled": config.enabled, "spend_per_coin": config.spend_per_coin, "daily_cap": config.daily_cap,
        "welcome_bonus": config.welcome_bonus, "visit_coins": config.visit_coins,
        "referrer_bonus": config.referrer_bonus, "friend_bonus": config.friend_bonus, "stats": stats,
        "rewards": [{"id": r.id, "title": r.title, "description": r.description, "cost": r.cost,
                     "active": r.active, "redemptions_count": r.redemptions_count} for r in rewards],
    })


@api_view(["POST"])
def coin_reward_create(request, code):
    biz = _owner_biz(request, code)
    title = str(request.data.get("title", "")).strip()[:120]
    description = str(request.data.get("description", "")).strip()[:240]
    try:
        cost = int(request.data.get("cost"))
    except (TypeError, ValueError):
        raise ValidationError("Enter a whole-number coin cost.")
    if not title or not 1 <= cost <= 10000000:
        raise ValidationError("Give the reward a title and a cost between 1 and 10000000 coins.")
    reward = CoinReward.objects.create(business=biz, title=title, description=description, cost=cost)
    return Response({"id": reward.id, "title": reward.title, "description": reward.description, "cost": reward.cost,
                     "active": reward.active}, status=201)


@api_view(["PATCH", "DELETE"])
@transaction.atomic
def coin_reward_detail(request, code, pk):
    biz = _owner_biz(request, code)
    reward = get_object_or_404(CoinReward.objects.select_for_update(), business=biz, pk=pk)
    if request.method == "DELETE":
        if reward.redemptions.exists():
            raise ValidationError("This coin reward has redemption history and cannot be deleted. Hide it instead.")
        reward.delete()
        return Response(status=204)
    if "title" in request.data:
        reward.title = str(request.data["title"]).strip()[:120]
        if not reward.title:
            raise ValidationError("Enter a reward title.")
    if "description" in request.data:
        reward.description = str(request.data["description"]).strip()[:240]
    if "cost" in request.data:
        try:
            reward.cost = int(request.data["cost"])
        except (TypeError, ValueError):
            raise ValidationError("Enter a whole-number coin cost.")
        if not 1 <= reward.cost <= 10000000:
            raise ValidationError("Coin cost must be between 1 and 10000000.")
    if "active" in request.data:
        if not isinstance(request.data["active"], bool):
            raise ValidationError("Choose whether this reward is active.")
        reward.active = request.data["active"]
    reward.save()
    return Response({"id": reward.id, "title": reward.title, "description": reward.description,
                     "cost": reward.cost, "active": reward.active})


@api_view(["GET"])
def coin_redemptions(request, code):
    biz = _mgr_biz(request, code)
    return Response([{
        "id": r.id, "code": f"CR-{r.id:05d}", "customer": r.profile.user.first_name or "Customer",
        "mobile_last4": r.profile.user.username[-4:], "reward": r.reward.title,
        "coins": r.coins_cost, "requested_at": r.requested_at,
    } for r in CoinRedemption.objects.filter(profile__business=biz, status="pending")
        .select_related("profile__user", "reward").order_by("requested_at", "id")])


@api_view(["POST"])
@transaction.atomic
def coin_redemption_review(request, code, pk):
    biz = _mgr_biz(request, code)
    redemption = get_object_or_404(
        CoinRedemption.objects.select_for_update().select_related("profile__user", "reward"),
        pk=pk, profile__business=biz,
    )
    action = request.data.get("action")
    if action not in ("approve", "decline"):
        raise ValidationError("Choose approve or decline.")
    if redemption.status != "pending":
        raise ValidationError("This coin redemption has already been reviewed.")
    redemption.status = "approved" if action == "approve" else "declined"
    redemption.reviewed_at, redemption.reviewed_by = timezone.now(), request.user
    redemption.save(update_fields=["status", "reviewed_at", "reviewed_by"])
    if action == "decline":
        account = CoinAccount.objects.select_for_update().get(profile=redemption.profile)
        account.balance += redemption.coins_cost
        account.save(update_fields=["balance", "updated_at"])
        CoinTransaction.objects.create(account=account, delta=redemption.coins_cost, kind="refund",
                                       redemption=redemption)
        message = f"{biz.name} declined your coin redemption. {redemption.coins_cost} coins were returned."
    else:
        message = f"{biz.name} approved your coin redemption for {redemption.reward.title}."
    push(redemption.profile.user, message, link=f"/b/{biz.shop_code}/?tab=rewards")
    return Response({"status": redemption.status})


@api_view(["POST"])
@transaction.atomic
def coin_redemption_request(request, reward_id):
    user = _customer(request)
    reward = get_object_or_404(
        CoinReward.objects.select_for_update(), pk=reward_id, active=True, business__coin_program__enabled=True,
    )
    profile = get_object_or_404(
        CustomerProfile.objects.select_for_update(), user=user, business=reward.business, status="active",
    )
    if not reward.business.is_live:
        raise ValidationError("This shop is not accepting rewards right now.")
    account = CoinAccount.objects.select_for_update().filter(profile=profile).first()
    if not account or account.balance < reward.cost:
        raise ValidationError("You do not have enough coins for this reward.")
    account.balance -= reward.cost
    account.save(update_fields=["balance", "updated_at"])
    redemption = CoinRedemption.objects.create(profile=profile, reward=reward, coins_cost=reward.cost)
    CoinTransaction.objects.create(account=account, delta=-reward.cost, kind="redemption", redemption=redemption)
    for manager in _managers(reward.business):
        push(manager, f"{user.first_name or 'A customer'} requested {reward.title} with coins.",
             link="/app/#/rewards/coins")
    return Response({"id": redemption.id, "status": redemption.status, "balance": account.balance}, status=201)


@api_view(["POST"])
@transaction.atomic
def coin_redemption_cancel(request, pk):
    """Customer changes their mind while the shop has not reviewed the request: coins go straight back."""
    user = _customer(request)
    redemption = get_object_or_404(CoinRedemption.objects.select_for_update().select_related("reward"),
                                   pk=pk, profile__user=user)
    if redemption.status != "pending":
        raise ValidationError("This request has already been reviewed.")
    redemption.status, redemption.reviewed_at = "declined", timezone.now()
    redemption.save(update_fields=["status", "reviewed_at"])
    account = CoinAccount.objects.select_for_update().get(profile=redemption.profile)
    account.balance += redemption.coins_cost
    account.save(update_fields=["balance", "updated_at"])
    CoinTransaction.objects.create(account=account, delta=redemption.coins_cost, kind="refund", redemption=redemption)
    return Response({"status": "cancelled", "balance": account.balance})


@api_view(["PUT"])
def scratch_campaign(request, code):
    biz = _owner_biz(request, code)
    campaign, _ = ScratchCampaign.objects.get_or_create(business=biz)
    active = request.data.get("active", campaign.active)
    if not isinstance(active, bool):
        raise ValidationError("Choose whether Scratch Cards is enabled.")
    title = str(request.data.get("prize_title", campaign.prize_title)).strip()[:120]
    prize_type = request.data.get("prize_type", campaign.prize_type)
    terms = str(request.data.get("prize_terms", campaign.prize_terms)).strip()[:500]
    value = _dec(request.data.get("prize_value", campaign.prize_value))
    try:
        expiry = int(request.data.get("expiry_days", campaign.expiry_days))
        deck = int(request.data.get("cards_per_deck", campaign.cards_per_deck))
        winners = int(request.data.get("winning_cards", campaign.winning_cards))
    except (TypeError, ValueError):
        raise ValidationError("Enter valid whole-number campaign settings.")
    if prize_type not in dict(Reward.TYPES) or (active and not title):
        raise ValidationError("Set a prize title and choose a valid reward type before activating the campaign.")
    if not 1 <= expiry <= 365 or not 2 <= deck <= 1000 or not 1 <= winners <= deck:
        raise ValidationError("Use 1–365 expiry days, 2–1000 cards, and at least one winner (no more than the deck size).")
    if prize_type == "percent_off" and value > 100:
        raise ValidationError("Percentage prizes cannot exceed 100%.")
    deck_changed = (deck, winners) != (campaign.cards_per_deck, campaign.winning_cards)
    prize_changed = (title, prize_type, value, terms, expiry) != (
        campaign.prize_title, campaign.prize_type, campaign.prize_value, campaign.prize_terms, campaign.expiry_days,
    )
    if deck_changed or prize_changed:
        campaign.deck_number += 1
        campaign.cards_issued = 0
        campaign.wins_issued = 0
    campaign.active, campaign.prize_title, campaign.prize_type = active, title, prize_type
    campaign.prize_value, campaign.prize_terms = value, terms
    campaign.expiry_days, campaign.cards_per_deck, campaign.winning_cards = expiry, deck, winners
    campaign.save()
    return Response({
        "active": campaign.active, "prize_title": campaign.prize_title, "prize_type": campaign.prize_type,
        "prize_value": str(campaign.prize_value), "prize_terms": campaign.prize_terms,
        "expiry_days": campaign.expiry_days, "cards_per_deck": campaign.cards_per_deck,
        "winning_cards": campaign.winning_cards, "cards_issued": campaign.cards_issued,
    })


@api_view(["GET"])
def scratch_campaign_get(request, code):
    biz = _owner_biz(request, code)
    campaign = ScratchCampaign.objects.filter(business=biz).first()
    if campaign is None:
        return Response({"active": False, "prize_title": "", "prize_type": "free_item", "prize_value": "0",
                         "prize_terms": "", "expiry_days": 30, "cards_per_deck": 10,
                         "winning_cards": 1, "cards_issued": 0})
    return Response({
        "active": campaign.active, "prize_title": campaign.prize_title, "prize_type": campaign.prize_type,
        "prize_value": str(campaign.prize_value), "prize_terms": campaign.prize_terms,
        "expiry_days": campaign.expiry_days, "cards_per_deck": campaign.cards_per_deck,
        "winning_cards": campaign.winning_cards, "cards_issued": campaign.cards_issued,
    })


@api_view(["POST"])
@transaction.atomic
def scratch_ticket_reveal(request, ticket_id):
    user = _customer(request)
    ticket, newly_revealed = services.reveal_scratch_ticket(ticket_id, user)
    if newly_revealed and ticket.is_winner:
        push(user, f"You won {ticket.prize_title} at {ticket.profile.business.name}!",
             link=f"/b/{ticket.profile.business.shop_code}/?tab=rewards")
    return Response({
        "id": ticket.id, "revealed": True, "is_winner": ticket.is_winner,
        "prize_title": ticket.prize_title if ticket.is_winner else "",
        "reward_code": ticket.reward_grant.code if ticket.reward_grant_id else "",
    })


@api_view(["POST"])
@transaction.atomic
def social_follow_claim(request, code):
    user = _customer(request)
    biz = get_object_or_404(Business, shop_code=code)
    if not biz.is_live:
        raise ValidationError("This shop is not taking rewards right now.")
    profile = get_object_or_404(
        CustomerProfile.objects.select_for_update(), user=user, business=biz, status="active",
    )
    if SocialFollowClaim.objects.filter(profile=profile, status="approved").exists():
        raise ValidationError("You have already received this shop's social follow reward.")
    if not any(getattr(biz, field) for field in (
        "instagram_url", "facebook_url", "youtube_url", "tiktok_url", "x_url",
    )):
        raise ValidationError("This shop has not added a social profile yet.")
    if not biz.perk_rewards.filter(trigger="social").exists():
        raise ValidationError("This shop has not set up a social follow reward.")
    claim, created = SocialFollowClaim.objects.select_for_update().get_or_create(profile=profile)
    if not created and claim.status in ("pending", "approved"):
        raise ValidationError("You already have a social follow reward request for this shop.")
    claim.status = "pending"
    claim.requested_at = timezone.now()
    claim.reviewed_at = None
    claim.reviewed_by = None
    claim.reward_grant = None
    claim.save(update_fields=["status", "requested_at", "reviewed_at", "reviewed_by", "reward_grant"])
    for manager in _managers(biz):
        push(manager, f"{user.first_name or 'A customer'} requested the social follow reward at {biz.name}.",
             link="/app/")
    return Response({"status": claim.status}, status=201)


@api_view(["GET"])
def social_follow_claims(request, code):
    biz = _mgr_biz(request, code)
    claims = list(SocialFollowClaim.objects.filter(
        profile__business=biz, status="pending"
    ).select_related("profile__user").order_by("requested_at"))
    reward = biz.perk_rewards.filter(trigger="social").first()
    return Response({
        "enabled": bool(claims),
        "reward_configured": bool(reward),
        "claims": [{
            "id": claim.pk,
            "name": claim.profile.user.first_name or "Customer",
            "mobile_last4": claim.profile.user.username[-4:],
            "requested_at": claim.requested_at,
        } for claim in claims],
    })


@api_view(["POST"])
@transaction.atomic
def social_follow_claim_review(request, code, pk):
    biz = _mgr_biz(request, code)
    action = request.data.get("action")
    if action not in ("approve", "reject"):
        raise ValidationError("Choose approve or reject.")
    claim = get_object_or_404(
        SocialFollowClaim.objects.select_for_update().select_related("profile__user"),
        pk=pk, profile__business=biz,
    )
    if claim.status != "pending":
        raise ValidationError("This social follow request has already been reviewed.")
    now = timezone.now()
    title = ""
    if action == "approve":
        reward = biz.perk_rewards.filter(trigger="social").first()
        if not reward:
            raise ValidationError("Set up a social follow reward before approving this request.")
        grant = RewardGrant.objects.create(
            profile=claim.profile, reward=reward, expires_at=now + timedelta(days=reward.expiry_days),
        )
        claim.reward_grant = grant
        claim.status = "approved"
        title = reward.title
        push(claim.profile.user, f"{biz.name}: Your social follow reward is ready: {title}. Code {grant.code}.",
             link=f"/b/{biz.shop_code}/?tab=rewards")
    else:
        claim.status = "rejected"
        push(claim.profile.user, f"{biz.name} could not verify your follow. Follow a listed profile and request again.",
             link=f"/b/{biz.shop_code}/")
    claim.reviewed_by = request.user
    claim.reviewed_at = now
    claim.save(update_fields=["status", "reward_grant", "reviewed_by", "reviewed_at"])
    return Response({"status": claim.status, "reward_title": title})


@api_view(["GET"])
def blueprint_list(request):
    return Response(blueprints.catalog())


@api_view(["POST"])
@transaction.atomic
def blueprint_apply(request, code):
    biz = _owner_biz(request, code)
    key = request.data.get("key")
    if key not in blueprints.BLUEPRINTS:
        raise ValidationError("Unknown business type.")
    result = blueprints.apply(biz, key)
    announce_shop_customers(
        biz, f"New rewards are ready at {biz.name}. Visit the shop page to see them.",
        link=f"/b/{biz.shop_code}/?tab=earn",
    )
    return Response(result, status=201)


# --------------------------------------------------------------------------- services & bookings
@api_view(["GET", "POST"])
def services_(request, code):
    biz = _mgr_biz(request, code) if request.method == "GET" else _owner_biz(request, code)
    if request.method == "POST":
        s = ServiceSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        s.save(business=biz)
        return Response(s.data, status=201)
    return Response(ServiceSerializer(biz.services.order_by("id"), many=True).data)


@api_view(["PATCH", "DELETE"])
def service_detail(request, pk):
    sv = get_object_or_404(Service, pk=pk, business__owner=request.user)
    if request.method == "DELETE":
        if sv.bookings.exists():  # keep history: just hide it from the booking page
            sv.active = False
            sv.save(update_fields=["active"])
            return Response({"archived": True})
        sv.delete()
        return Response(status=204)
    s = ServiceSerializer(sv, data=request.data, partial=True)
    s.is_valid(raise_exception=True)
    s.save()
    return Response(s.data)


def _parse_when(raw):
    when = parse_datetime(str(raw or ""))
    if not when:
        raise ValidationError("Choose a date and time.")
    if timezone.is_naive(when):
        when = timezone.make_aware(when)
    now = timezone.now()
    if when < now + timedelta(minutes=15):
        raise ValidationError("Pick a time at least 15 minutes from now.")
    if when > now + timedelta(days=60):
        raise ValidationError("Bookings open up to 60 days ahead.")
    return when


@api_view(["GET", "POST"])
def bookings(request, code):
    if request.method == "GET":  # shop side: owner/staff queue
        biz = _mgr_biz(request, code)
        qs = Booking.objects.filter(profile__business=biz).select_related("service", "profile__user", "profile__business")
        st = request.GET.get("status")
        if st == "open":
            qs = qs.filter(status__in=("requested", "confirmed"), starts_at__gte=timezone.now() - timedelta(hours=6))
        elif st:
            qs = qs.filter(status=st)
        if request.GET.get("when") == "today":
            qs = qs.filter(starts_at__date=timezone.localdate())
        return Response(BookingSerializer(qs.order_by("starts_at")[:100], many=True).data)
    user = _customer(request)
    biz = get_object_or_404(Business, shop_code=code)
    if not biz.is_live or not biz.bookings_enabled:
        raise ValidationError("This shop is not taking bookings right now.")
    svc = get_object_or_404(Service, pk=request.data.get("service"), business=biz, active=True)
    when = _parse_when(request.data.get("starts_at"))
    p, _ = CustomerProfile.objects.get_or_create(user=user, business=biz)
    if p.status == "blocked":
        raise PermissionDenied("You cannot book at this shop.")
    mine = Booking.objects.filter(profile=p, status__in=("requested", "confirmed"), starts_at__gte=timezone.now())
    if mine.count() >= 3:
        raise ValidationError("You already have 3 upcoming bookings here.")
    if mine.filter(starts_at__lt=when + timedelta(minutes=svc.duration_min),
                   starts_at__gt=when - timedelta(minutes=svc.duration_min)).exists():
        raise ValidationError("You already have a booking around that time.")
    b = Booking.objects.create(profile=p, service=svc, starts_at=when, note=str(request.data.get("note", ""))[:200])
    local = timezone.localtime(when)
    for m in _managers(biz):
        push(m, f"New booking request: {user.first_name or user.username} - {svc.name}, {local:%d %b %I:%M %p}", link="/app/#/bookings")
    return Response(BookingSerializer(b).data, status=201)


@api_view(["GET"])
def my_bookings(request):
    user = _customer(request)
    qs = Booking.objects.filter(profile__user=user, profile__hidden_from_customer=False).select_related(
        "service", "profile__user", "profile__business").order_by("-starts_at")[:30]
    return Response(BookingSerializer(qs, many=True).data)


@api_view(["POST"])
def booking_action(request, pk):
    b = get_object_or_404(Booking.objects.select_related("profile__business", "profile__user", "service"), pk=pk)
    biz, action = b.profile.business, request.data.get("action")
    mine = b.profile.user_id == request.user.id
    if action == "cancel" and mine:
        pass
    elif not can_manage(request.user, biz):
        raise PermissionDenied()
    when = f"{timezone.localtime(b.starts_at):%d %b %I:%M %p}"
    if action == "complete":
        b = services.complete_booking(b, request.user)
        return Response(BookingSerializer(b).data)
    rules = {"confirm": ("requested", "confirmed"), "decline": ("requested", "declined"),
             "no_show": ("confirmed", "no_show"), "cancel": (("requested", "confirmed"), "cancelled")}
    if action not in rules:
        raise ValidationError("Unknown action.")
    allowed, new = rules[action]
    allowed = (allowed,) if isinstance(allowed, str) else allowed
    if b.status not in allowed:
        raise ValidationError(f"A {b.status} booking cannot be changed this way.")
    b.status = new
    b.save(update_fields=["status"])
    if mine:
        for m in _managers(biz):
            push(m, f"Booking cancelled by {request.user.first_name or request.user.username}: {b.service.name}, {when}", link="/app/#/bookings")
    else:
        msg = {"confirmed": "is confirmed", "declined": "could not be accepted", "cancelled": "was cancelled",
               "no_show": "was marked as missed"}[new]
        push(b.profile.user, f"{biz.name}: your {b.service.name} booking on {when} {msg}.", link=f"/b/{biz.shop_code}/?tab=book")
    return Response(BookingSerializer(b).data)
