import hashlib
import hmac
import math
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import strip_tags
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.status import HTTP_201_CREATED, HTTP_409_CONFLICT
from rest_framework.throttling import UserRateThrottle

from . import counter, engage
from .models import (Business, ChaiBlock, ChaiFriend, ChaiInviteSettings, ChaiMatch, ChaiMessage,
                     ChaiReport, ChaiRequest, ChaiRequestInvite, ShopChaiSettings, CoinAccount, CoinTransaction,
                     CustomerProfile, OtpCode, PurchaseEntry, StaffMember, User, can_manage)
from .notify import notify, push

QUICK_MESSAGES = ("On my way", "Reached", "Running 5 min late")
AVATARS = ("☕", "🍵", "🌿", "✨", "🎧", "📚")


class ChaiThrottle(UserRateThrottle):
    scope = "chai"


def _enabled(user):
    if not settings.CHAI_INVITE_ENABLED:
        raise NotFound("Chai Invite is not available.")
    if user.role != "customer":
        raise PermissionDenied("Customer account required.")
    if user.chai_suspended:
        raise PermissionDenied("Chai Invite access is suspended. Contact support for a review.")


def _config():
    return ChaiInviteSettings.objects.get_or_create(pk=1)[0]


def _chai_profile(user, shop):
    profile, _ = CustomerProfile.objects.get_or_create(user=user, business=shop)
    if profile.hidden_from_customer:
        profile.hidden_from_customer = False
        profile.save(update_fields=["hidden_from_customer"])
    return profile


def _hold_chai_coins(requester, shop, amount):
    if amount <= 0:
        return
    profile = _chai_profile(requester, shop)
    account, _ = CoinAccount.objects.get_or_create(profile=profile)
    account = CoinAccount.objects.select_for_update().get(pk=account.pk)
    if account.balance < amount:
        raise ValidationError("You need {n} coins to create this Chai Invite. Your current balance is {b}.".format(n=amount, b=account.balance))
    account.balance -= amount
    account.save(update_fields=["balance", "updated_at"])
    CoinTransaction.objects.create(account=account, delta=-amount, kind="redemption", reason="chai_invite")


def _refund_chai_coins(chai_request):
    if chai_request.coins_refunded or not chai_request.coins_held or chai_request.coin_cost <= 0:
        return False
    chai_request = ChaiRequest.objects.select_for_update().get(pk=chai_request.pk)
    if chai_request.coins_refunded:
        return False
    profile = _chai_profile(chai_request.requester, chai_request.shop)
    account, _ = CoinAccount.objects.get_or_create(profile=profile)
    account = CoinAccount.objects.select_for_update().get(pk=account.pk)
    account.balance += chai_request.coin_cost
    account.save(update_fields=["balance", "updated_at"])
    CoinTransaction.objects.create(account=account, delta=chai_request.coin_cost, kind="refund", reason="chai_invite")
    chai_request.coins_refunded = True
    chai_request.save(update_fields=["coins_refunded"])
    push(chai_request.requester, f"{chai_request.coin_cost} coins were refunded after your Chai Invite was cancelled or not accepted.", link="/app/#/chai")
    return True


def _notify_shop(shop, text):
    recipients = [shop.owner]
    recipients.extend(User.objects.filter(staff_of__business=shop))
    for recipient in {user.pk: user for user in recipients}.values():
        push(recipient, text, link="/app/#/chai")


def _adult(user):
    if not user.dob:
        return False
    today = timezone.localdate()
    age = today.year - user.dob.year - ((today.month, today.day) < (user.dob.month, user.dob.day))
    return age >= 18


def _ready_user(user):
    return (user.is_active and user.role == "customer" and user.phone_verified and _adult(user)
            and not user.chai_suspended)


def _member(user, shop):
    return CustomerProfile.objects.filter(user=user, business=shop, status="active").first()


def _blocked(first, second):
    return ChaiBlock.objects.filter(
        Q(blocker=first, blocked_user=second) | Q(blocker=second, blocked_user=first)
    ).exists()


def _shop_distance_km(first_shop, second_shop):
    if None in (first_shop.lat, first_shop.lng, second_shop.lat, second_shop.lng):
        return None
    lat1, lat2 = math.radians(first_shop.lat), math.radians(second_shop.lat)
    dlat = lat2 - lat1
    dlng = math.radians(second_shop.lng - first_shop.lng)
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 6371 * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0, 1 - a)))


def _preference_allows(user, other, widened=False):
    preference = "anyone" if widened else user.match_pref
    if preference == "anyone":
        return True
    if preference == "women_only":
        return other.gender == "female"
    if user.gender == "unspecified" or other.gender == "unspecified":
        return False
    if preference == "same":
        return user.gender == other.gender
    return user.gender != other.gender


def _mutual_preferences(requester, invitee, widened=False):
    return (_preference_allows(requester, invitee, widened)
            and _preference_allows(invitee, requester))


def _has_active_match(user):
    return ChaiMatch.objects.filter(status="active").filter(
        Q(request__requester=user) | Q(accepter=user)
    ).exists()


def _accepted_today(user):
    return ChaiMatch.objects.filter(accepter=user, created_at__date=timezone.localdate()).count()


def _can_start(user):
    if not _ready_user(user):
        raise PermissionDenied("Verify your phone and add your date of birth (18+) in Account to use Chai Invite.")


def _clean(value, limit):
    value = strip_tags(str(value or ""))
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)
    value = value.strip()
    if len(value) > limit:
        raise ValidationError(f"Text must be {limit} characters or fewer.")
    return value


def _parse_slot(value, label):
    parsed = parse_datetime(str(value or ""))
    if parsed is None:
        raise ValidationError({label: "Enter a valid date and time."})
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _has_daily_request(user, config):
    return ChaiRequest.objects.filter(requester=user, created_at__date=timezone.localdate()).count() >= config.daily_request_limit


def _invite_candidates(chai_request, limit):
    config = _config()
    today = timezone.localdate()
    recent_after = timezone.now() - timedelta(days=config.active_days)
    already_invited = set(chai_request.invites.values_list("invited_user_id", flat=True))
    shop = chai_request.shop
    shop_settings = getattr(shop, "chai_settings", None)
    radius = max(1, shop_settings.radius_km if shop_settings and shop_settings.enabled else config.invite_radius_km)
    if shop.lat is not None and shop.lng is not None:
        lat_delta = radius / 111
        lng_delta = radius / (111 * max(0.1, math.cos(math.radians(shop.lat))))
        near_shop = Q(business=shop) | Q(
            business__lat__gte=shop.lat - lat_delta,
            business__lat__lte=shop.lat + lat_delta,
            business__lng__gte=shop.lng - lng_delta,
            business__lng__lte=shop.lng + lng_delta,
        )
    else:
        near_shop = Q(business__status="active", business__is_demo=False)
    profiles = CustomerProfile.objects.filter(
        near_shop,
        business__status="active",
        business__is_demo=False,
        status="active",
        hidden_from_customer=False,
        user__is_active=True,
        user__role="customer",
        user__phone_verified=True,
        user__dob__isnull=False,
        user__dob__lte=today.replace(year=today.year - 18),
        user__last_login__gte=recent_after,
    ).exclude(user=chai_request.requester).select_related("user", "business").order_by("?").iterator(chunk_size=200)
    eligible = []
    seen_users = set()

    def consider(user):
        if user.id in seen_users:
            return
        target_profile = CustomerProfile.objects.filter(user=user, business=shop).first()
        if target_profile and target_profile.status != "active":
            return
        if (user.id in already_invited or not _adult(user) or user.chai_suspended
                or not _mutual_preferences(chai_request.requester, user, chai_request.match_anyone)
                or _blocked(chai_request.requester, user) or _has_active_match(user)
                or _accepted_today(user) >= config.daily_accept_limit):
            return
        seen_users.add(user.id)
        eligible.append(user)

    for profile in profiles:
        if shop.lat is not None and shop.lng is not None and profile.business_id != shop.id:
            distance = _shop_distance_km(shop, profile.business)
            if distance is None or distance > radius or not profile.business.is_live:
                continue
        elif profile.business_id != shop.id and not profile.business.is_live:
            continue
        consider(profile.user)
        if len(eligible) >= limit:
            break
    if len(eligible) < limit:
        unlinked_users = User.objects.filter(
            is_active=True,
            role="customer",
            phone_verified=True,
            dob__isnull=False,
            dob__lte=today.replace(year=today.year - 18),
            last_login__gte=recent_after,
            profiles__isnull=True,
        ).exclude(pk=chai_request.requester_id).order_by("?")[:max(limit * 20, 100)]
        for user in unlinked_users:
            consider(user)
            if len(eligible) >= limit:
                break
    secrets.SystemRandom().shuffle(eligible)
    selected = eligible[:limit]
    for user in selected:
        invite = ChaiRequestInvite.objects.create(request=chai_request, invited_user=user)
        push(user, f"A Chai Invite is waiting at {chai_request.shop.name}.", link="/app/#/chai")
    return len(selected)


def _request_data(chai_request, include_match=False):
    status = chai_request.status
    if status in ("open", "matched") and chai_request.expires_at <= timezone.now():
        status = "expired"
    data = {
        "id": chai_request.id,
        "shop": chai_request.shop.name,
        "shop_code": chai_request.shop.shop_code,
        "time_slot_start": chai_request.time_slot_start,
        "time_slot_end": chai_request.time_slot_end,
        "item": chai_request.item,
        "pay_type": chai_request.pay_type,
        "topic": chai_request.topic,
        "note": chai_request.note,
        "status": status,
        "bonus_coins": (chai_request.shop.chai_settings.bonus_coins
                         if hasattr(chai_request.shop, "chai_settings") else _config().bonus_coins),
        "match_anyone": chai_request.match_anyone,
        "coin_cost": chai_request.coin_cost,
        "coins_held": chai_request.coins_held,
        "coins_refunded": chai_request.coins_refunded,
        "coin_cost": chai_request.coin_cost,
        "coins_held": chai_request.coins_held,
        "coins_refunded": chai_request.coins_refunded,
        "invites_sent": chai_request.invites.count(),
        "created_at": chai_request.created_at,
        "expires_at": chai_request.expires_at,
    }
    if include_match:
        match = getattr(chai_request, "match", None)
        if match:
            data["match"] = _match_data(match, chai_request.requester_id)
    return data


def _match_data(match, viewer_id):
    other = match.accepter if viewer_id == match.request.requester_id else match.request.requester
    friendship = _friendship(match.request.requester_id, match.accepter_id)
    user_a, user_b = sorted((match.request.requester_id, match.accepter_id))
    peer_accepted = bool(friendship and (friendship.accepted_b if viewer_id == user_a else friendship.accepted_a))
    successful_meetups = ChaiMatch.objects.filter(status="completed").filter(
        Q(request__requester=other) | Q(accepter=other)
    ).count()
    return {
        "id": match.id,
        "status": match.status,
        "other_user": {"name": other.first_name.split()[0] if other.first_name.strip() else "Chai friend",
                   "avatar": AVATARS[other.id % len(AVATARS)], "trusted": successful_meetups >= 3},
        "requester_scanned": match.requester_scanned_at is not None,
        "accepter_scanned": match.accepter_scanned_at is not None,
        "completed_at": match.completed_at,
        "chat_open": _chat_open(match),
        "friend_requested": peer_accepted,
        "friends": bool(friendship and friendship.accepted_a and friendship.accepted_b),
    }


def _friendship(first_id, second_id):
    user_a, user_b = sorted((first_id, second_id))
    return ChaiFriend.objects.filter(user_a_id=user_a, user_b_id=user_b).first()


def _chat_open(match):
    if _blocked(match.request.requester, match.accepter):
        return False
    if match.status == "active":
        return match.request.status == "matched" and match.request.expires_at > timezone.now()
    friendship = _friendship(match.request.requester_id, match.accepter_id)
    return match.status == "completed" and bool(friendship and friendship.accepted_a and friendship.accepted_b)


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def phone_otp(request):
    _enabled(request.user)
    if not settings.NOTIFY_WEBHOOK_URL and not settings.DEBUG:
        raise ValidationError("Phone verification is temporarily unavailable. Please contact support.")
    code = f"{secrets.randbelow(1000000):06d}"
    OtpCode.objects.filter(user=request.user, purpose="phone_verify").delete()
    OtpCode.objects.create(user=request.user, purpose="phone_verify",
                           code_hash=hashlib.sha256(code.encode()).hexdigest(),
                           expires=timezone.now() + timedelta(minutes=10))
    notify(request.user, f"OFFLet phone verification code: {code}. Valid for 10 minutes. Do not share it.", sensitive=True)
    response = {"detail": "Verification code sent."}
    if settings.DEBUG and not settings.NOTIFY_WEBHOOK_URL:
        response["dev_otp"] = code
    return Response(response)


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def phone_verify(request):
    _enabled(request.user)
    code = _clean(request.data.get("otp"), 6)
    with transaction.atomic():
        otp = OtpCode.objects.select_for_update().filter(
            user=request.user, purpose="phone_verify", expires__gt=timezone.now()
        ).order_by("-created_at").first()
        if not otp or otp.attempts >= 5:
            raise ValidationError("Code expired. Request a new verification code.")
        if not hmac.compare_digest(otp.code_hash, hashlib.sha256(code.encode()).hexdigest()):
            otp.attempts += 1
            otp.save(update_fields=["attempts"])
            raise ValidationError("That verification code is not correct.")
        request.user.phone_verified = True
        request.user.save(update_fields=["phone_verified"])
        otp.delete()
    return Response({"phone_verified": True})


@transaction.atomic
def _create_request(user, data):
    user = User.objects.select_for_update().get(pk=user.pk)
    _enabled(user)
    _can_start(user)
    shop = get_object_or_404(Business, shop_code=_clean(data.get("shop_code"), 12), status="active")
    if shop.is_demo or not shop.is_live:
        raise PermissionDenied("Choose an active partner shop for your meet-up.")
    shop_chai = ShopChaiSettings.objects.filter(shop=shop).first()
    if shop_chai and (not shop_chai.enabled or not shop_chai.accepting_requests):
        raise ValidationError("This shop is not accepting Chai Invites right now.")
    profile, _ = CustomerProfile.objects.get_or_create(user=user, business=shop)
    if profile.status != "active":
        raise PermissionDenied("This shop has paused your customer account.")
    if profile.hidden_from_customer:
        profile.hidden_from_customer = False
        profile.save(update_fields=["hidden_from_customer"])
    config = _config()
    if _has_daily_request(user, config):
        raise ValidationError("You have reached today's Chai Invite request limit.")
    if _has_active_match(user):
        raise ValidationError("Finish or expire your current Chai Invite first.")
    start = _parse_slot(data.get("time_slot_start"), "time_slot_start")
    end = _parse_slot(data.get("time_slot_end"), "time_slot_end")
    now = timezone.now()
    if start < now or end <= start or end > now + timedelta(hours=24):
        raise ValidationError("Choose a future time slot that ends within 24 hours.")
    if shop_chai and shop_chai.meeting_start and shop_chai.meeting_end:
        local_start = timezone.localtime(start).time()
        local_end = timezone.localtime(end).time()
        if local_start < shop_chai.meeting_start or local_end > shop_chai.meeting_end:
            raise ValidationError("Choose a time within the shop's Chai meeting hours.")
    item = _clean(data.get("item"), 10).lower()
    pay_type = _clean(data.get("pay_type"), 20).lower()
    pay_type = "treat" if pay_type in ("treat", "i will treat") else pay_type
    if item not in dict(ChaiRequest.ITEMS) or pay_type not in dict(ChaiRequest.PAY_TYPES):
        raise ValidationError("Choose a valid item and pay type.")
    topic = _clean(data.get("topic"), 40)
    if not topic:
        raise ValidationError({"topic": "Choose a topic."})
    shop_chai = ShopChaiSettings.objects.filter(shop=shop).first()
    owner_approved = not shop_chai or shop_chai.approval_mode != "owner"
    invite_cost = shop_chai.invite_cost_coins if shop_chai else 10
    _hold_chai_coins(user, shop, invite_cost)
    chai_request = ChaiRequest.objects.create(
        requester=user,
        shop=shop,
        time_slot_start=start,
        time_slot_end=end,
        expires_at=end,
        item=item,
        pay_type=pay_type,
        topic=topic,
        note=_clean(data.get("note"), 100),
        owner_approved=owner_approved,
        coin_cost=invite_cost,
        coins_held=invite_cost > 0,
    )
    if owner_approved:
        _invite_candidates(chai_request, min(10, max(5, config.invite_pool_size)))
    requester_name = user.first_name.split()[0] if user.first_name.strip() else "A customer"
    _notify_shop(
        shop,
        f"Chai Invite request from {requester_name}: {item}, {topic}, {pay_type}, "
        f"{timezone.localtime(start):%d %b %I:%M %p}. Both customers can earn "
        f"{shop_chai.bonus_coins if shop_chai else config.bonus_coins} coins after scanning.",
    )
    return chai_request


@api_view(["GET", "POST"])
@throttle_classes([ChaiThrottle])
def requests(request):
    _enabled(request.user)
    if request.method == "POST":
        chai_request = _create_request(request.user, request.data)
        return Response(_request_data(chai_request, include_match=True), status=HTTP_201_CREATED)
    rows = ChaiRequest.objects.filter(requester=request.user).select_related("shop").prefetch_related("match")[:50]
    return Response([_request_data(row, include_match=True) for row in rows])


@api_view(["GET", "PATCH"])
@throttle_classes([ChaiThrottle])
def shop_settings(request, code):
    if request.user.role not in ("owner", "staff"):
        raise PermissionDenied("Shop account required.")
    shop = get_object_or_404(Business, shop_code=code)
    if not can_manage(request.user, shop):
        raise PermissionDenied("You cannot manage this shop.")
    settings_row, _ = ShopChaiSettings.objects.get_or_create(shop=shop)
    if request.method == "GET":
        return Response({
            "enabled": settings_row.enabled,
            "accepting_requests": settings_row.accepting_requests,
            "radius_km": settings_row.radius_km,
            "meeting_start": settings_row.meeting_start.isoformat(timespec="minutes") if settings_row.meeting_start else None,
            "meeting_end": settings_row.meeting_end.isoformat(timespec="minutes") if settings_row.meeting_end else None,
            "welcome_message": settings_row.welcome_message,
            "bonus_coins": settings_row.bonus_coins,
            "invite_cost_coins": settings_row.invite_cost_coins,
            "approval_mode": settings_row.approval_mode,
        })
    fields = ("enabled", "accepting_requests", "radius_km", "meeting_start", "meeting_end", "welcome_message", "bonus_coins", "invite_cost_coins", "approval_mode")
    for field in fields:
        if field not in request.data:
            continue
        value = request.data[field]
        if field in ("enabled", "accepting_requests"):
            if not isinstance(value, bool):
                raise ValidationError({field: "Choose true or false."})
            setattr(settings_row, field, value)
        elif field == "radius_km":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ValidationError({field: "Enter a whole number."})
            if not 1 <= value <= 100:
                raise ValidationError({field: "Radius must be between 1 and 100 km."})
            settings_row.radius_km = value
        elif field in ("meeting_start", "meeting_end"):
            raw = str(value).strip()[:5]
            if not raw:
                setattr(settings_row, field, None)
            else:
                try:
                    from datetime import time
                    hour, minute = (int(part) for part in raw.split(':'))
                    setattr(settings_row, field, time(hour=hour, minute=minute))
                except (TypeError, ValueError):
                    raise ValidationError({field: "Use HH:MM time format."})
        elif field == "welcome_message":
            settings_row.welcome_message = str(value).strip()[:180]
        elif field == "bonus_coins":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ValidationError({field: "Enter a whole number."})
            if not 0 <= value <= 500:
                raise ValidationError({field: "Bonus coins must be between 0 and 500."})
            settings_row.bonus_coins = value
        elif field == "invite_cost_coins":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ValidationError({field: "Enter a whole number."})
            if not 0 <= value <= 500:
                raise ValidationError({field: "Invite cost must be between 0 and 500 coins."})
            settings_row.invite_cost_coins = value
        elif field == "approval_mode":
            if value not in ("owner", "auto"):
                raise ValidationError({field: "Choose owner or automatic approval."})
            settings_row.approval_mode = value
    if settings_row.meeting_start and settings_row.meeting_end and settings_row.meeting_start >= settings_row.meeting_end:
        raise ValidationError("Meeting end time must be after the start time.")
    settings_row.save()
    return Response({
        "enabled": settings_row.enabled,
        "accepting_requests": settings_row.accepting_requests,
        "radius_km": settings_row.radius_km,
        "meeting_start": settings_row.meeting_start.isoformat(timespec="minutes") if settings_row.meeting_start else None,
        "meeting_end": settings_row.meeting_end.isoformat(timespec="minutes") if settings_row.meeting_end else None,
        "welcome_message": settings_row.welcome_message,
        "bonus_coins": settings_row.bonus_coins,
        "invite_cost_coins": settings_row.invite_cost_coins,
        "approval_mode": settings_row.approval_mode,
    })


@api_view(["GET"])
@throttle_classes([ChaiThrottle])
def shop_requests(request, code):
    if not settings.CHAI_INVITE_ENABLED:
        raise NotFound("Chai Invite is not available.")
    if request.user.role not in ("owner", "staff"):
        raise PermissionDenied("Shop account required.")
    shop = get_object_or_404(Business, shop_code=code)
    if not can_manage(request.user, shop):
        raise PermissionDenied("You cannot manage this shop.")
    rows = ChaiRequest.objects.filter(shop=shop).select_related("requester", "match").order_by("-created_at")[:50]
    result = []
    for row in rows:
        data = _request_data(row)
        data["customer"] = row.requester.first_name.split()[0] if row.requester.first_name.strip() else "Customer"
        match = getattr(row, "match", None)
        data["match_status"] = match.status if match else None
        data["owner_approved"] = row.owner_approved
        data["shop_welcome_message"] = getattr(getattr(row.shop, "chai_settings", None), "welcome_message", "")
        result.append(data)
    return Response(result)


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def approve_shop_request(request, code, pk):
    if request.user.role not in ("owner", "staff"):
        raise PermissionDenied("Shop account required.")
    shop = get_object_or_404(Business, shop_code=code)
    if not can_manage(request.user, shop):
        raise PermissionDenied("You cannot manage this shop.")
    chai_request = get_object_or_404(ChaiRequest, pk=pk, shop=shop, status="open")
    if chai_request.owner_approved:
        return Response({"approved": True, "invites_sent": chai_request.invites.count()})
    chai_request.owner_approved = True
    chai_request.save(update_fields=("owner_approved",))
    config = _config()
    sent = _invite_candidates(chai_request, min(10, max(5, config.invite_pool_size)))
    push(chai_request.requester, f"The shop approved your Chai Invite and {sent} customers were invited.", link="/app/#/chai")
    return Response({"approved": True, "invites_sent": sent})


@api_view(["GET"])
@throttle_classes([ChaiThrottle])
def invites(request):
    _enabled(request.user)
    now = timezone.now()
    rows = list(ChaiRequestInvite.objects.filter(
        invited_user=request.user, status__in=("sent", "seen"), request__status="open",
        request__expires_at__gt=now,
    ).select_related("request__shop").order_by("request__time_slot_start")[:100])
    ChaiRequestInvite.objects.filter(pk__in=[row.pk for row in rows], status="sent").update(
        status="seen", seen_at=now
    )
    return Response([{"invite_id": row.id, "request": _request_data(row.request)} for row in rows])


@api_view(["GET"])
@throttle_classes([ChaiThrottle])
def matches(request):
    _enabled(request.user)
    rows = ChaiMatch.objects.filter(
        Q(request__requester=request.user) | Q(accepter=request.user)
    ).select_related("request__shop", "request__requester", "accepter").order_by("-created_at")[:50]
    return Response([{"match": _match_data(row, request.user.id),
                      "request": _request_data(row.request)} for row in rows])


@api_view(["GET"])
@throttle_classes([ChaiThrottle])
def request_detail(request, pk):
    _enabled(request.user)
    chai_request = get_object_or_404(ChaiRequest.objects.select_related("shop", "requester"), pk=pk)
    if chai_request.requester_id == request.user.id:
        return Response(_request_data(chai_request, include_match=True))
    invite = ChaiRequestInvite.objects.filter(request=chai_request, invited_user=request.user).first()
    if not invite:
        raise NotFound()
    if chai_request.status != "open" or chai_request.expires_at <= timezone.now():
        return Response({"status": "already_taken"}, status=HTTP_409_CONFLICT)
    return Response({"invite_id": invite.id, "request": _request_data(chai_request)})


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def accept(request, pk):
    _enabled(request.user)
    now = timezone.now()
    with transaction.atomic():
        invite = get_object_or_404(
            ChaiRequestInvite.objects.select_for_update().select_related("request__requester", "request__shop"),
            request_id=pk, invited_user=request.user,
        )
        chai_request = invite.request
        if invite.status not in ("sent", "seen"):
            return Response({"status": "already_taken"}, status=HTTP_409_CONFLICT)
        request.user = User.objects.select_for_update().get(pk=request.user.pk)
        target_profile = CustomerProfile.objects.filter(user=request.user, business=chai_request.shop).first()
        if (not _ready_user(request.user) or not chai_request.shop.is_live
            or (target_profile and target_profile.status != "active")):
            raise PermissionDenied("Your account no longer meets Chai Invite requirements.")
        if _blocked(chai_request.requester, request.user):
            raise PermissionDenied("This invite is no longer available.")
        if not _mutual_preferences(chai_request.requester, request.user, chai_request.match_anyone):
            raise PermissionDenied("This invite no longer matches both users' preferences.")
        config = _config()
        if _accepted_today(request.user) >= config.daily_accept_limit:
            raise ValidationError("You have reached today's Chai Invite accept limit.")
        if not _ready_user(chai_request.requester) or _has_active_match(request.user):
            raise ValidationError("This invite is no longer available.")
        changed = ChaiRequest.objects.filter(
            pk=pk, status="open", expires_at__gt=now
        ).update(status="matched")
        if not changed:
            return Response({"status": "already_taken"}, status=HTTP_409_CONFLICT)
        invite.status = "accepted"
        invite.save(update_fields=["status"])
        if not target_profile:
            CustomerProfile.objects.create(user=request.user, business=chai_request.shop)
        elif target_profile.hidden_from_customer:
            target_profile.hidden_from_customer = False
            target_profile.save(update_fields=["hidden_from_customer"])
        chai_request.invites.exclude(pk=invite.pk).filter(status__in=("sent", "seen")).update(status="expired")
        match = ChaiMatch.objects.create(request=chai_request, accepter=request.user)
        transaction.on_commit(lambda: push(
            chai_request.requester,
            f"Your Chai Invite at {chai_request.shop.name} was accepted.",
            link=f"/app/#/chai/{match.pk}",
        ))
        accepter_name = request.user.first_name.split()[0] if request.user.first_name.strip() else "A customer"
        transaction.on_commit(lambda: _notify_shop(
            chai_request.shop,
            f"Chai Invite matched at {chai_request.shop.name}: {accepter_name} accepted. "
            f"Please have the shop counter QR ready for {chai_request.item} at "
            f"{timezone.localtime(chai_request.time_slot_start):%d %b %I:%M %p}.",
        ))
    return Response(_match_data(match, request.user.id), status=HTTP_201_CREATED)


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def decline(request, pk):
    _enabled(request.user)
    invite = get_object_or_404(ChaiRequestInvite, request_id=pk, invited_user=request.user)
    if invite.status in ("sent", "seen"):
        invite.status = "declined"
        invite.save(update_fields=["status"])
    return Response({"status": invite.status})


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def cancel(request, pk):
    _enabled(request.user)
    with transaction.atomic():
        chai_request = get_object_or_404(ChaiRequest.objects.select_for_update(), pk=pk, requester=request.user)
        if chai_request.status != "open":
            raise ValidationError("Only an open request can be cancelled.")
        chai_request.status = "cancelled"
        chai_request.save(update_fields=["status"])
        chai_request.invites.filter(status__in=("sent", "seen")).update(status="expired")
        _refund_chai_coins(chai_request)
    return Response({"status": "cancelled"})


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def widen(request, pk):
    _enabled(request.user)
    with transaction.atomic():
        chai_request = get_object_or_404(ChaiRequest.objects.select_for_update(), pk=pk, requester=request.user)
        if chai_request.status != "open" or chai_request.expires_at <= timezone.now():
            raise ValidationError("This request is no longer open.")
        if timezone.now() < chai_request.created_at + timedelta(minutes=5):
            raise ValidationError("You can widen your match preferences after five minutes.")
        if chai_request.match_anyone:
            return Response({"status": "already_widened"})
        chai_request.match_anyone = True
        chai_request.save(update_fields=["match_anyone"])
        sent = _invite_candidates(chai_request, min(10, max(5, _config().invite_pool_size)))
    return Response({"status": "widened", "invites_sent": sent})


@api_view(["GET", "POST"])
@throttle_classes([ChaiThrottle])
def messages(request, pk):
    _enabled(request.user)
    match = get_object_or_404(ChaiMatch.objects.select_related("request__requester", "request__shop", "accepter"), pk=pk)
    if request.user.id not in (match.request.requester_id, match.accepter_id):
        raise NotFound()
    if not _chat_open(match):
        raise PermissionDenied("This Chai chat is closed.")
    if request.method == "GET":
        return Response({
            "match": _match_data(match, request.user.id),
            "request": _request_data(match.request),
            "messages": [{"id": row.id, "sender_id": row.sender_id, "body": row.body,
                          "created_at": row.created_at}
                         for row in match.messages.select_related("sender")[:200]],
            "quick_messages": QUICK_MESSAGES,
        })
    body = _clean(request.data.get("body"), 200)
    if not body:
        raise ValidationError({"body": "Enter a message up to 200 characters."})
    row = ChaiMessage.objects.create(match=match, sender=request.user, body=body)
    return Response({"id": row.id, "body": row.body, "created_at": row.created_at}, status=HTTP_201_CREATED)


def _penalize(user, shop, config):
    user = User.objects.select_for_update().get(pk=user.pk)
    user.chai_trust_score = max(0, user.chai_trust_score - config.trust_penalty)
    user.save(update_fields=["chai_trust_score"])
    profile = _member(user, shop)
    if not profile:
        return
    account, _ = CoinAccount.objects.get_or_create(profile=profile)
    account = CoinAccount.objects.select_for_update().get(pk=account.pk)
    penalty = min(account.balance, config.penalty_coins)
    if penalty:
        account.balance -= penalty
        account.save(update_fields=["balance", "updated_at"])
        CoinTransaction.objects.create(account=account, delta=-penalty, kind="bonus", reason="chai_penalty")


@transaction.atomic
def _expire_locked(chai_request, now):
    chai_request = ChaiRequest.objects.select_for_update().get(pk=chai_request.pk)
    if chai_request.status not in ("open", "matched") or chai_request.expires_at > now:
        return False
    config = _config()
    if chai_request.status == "open":
        chai_request.invites.filter(status__in=("sent", "seen")).update(status="expired")
    else:
        match = ChaiMatch.objects.select_for_update().filter(request=chai_request, status="active").first()
        if match:
            if not match.requester_scanned_at:
                _penalize(chai_request.requester, chai_request.shop, config)
            if not match.accepter_scanned_at:
                _penalize(match.accepter, chai_request.shop, config)
            match.status = "no_show"
            match.save(update_fields=["status"])
            _refund_chai_coins(chai_request)
    chai_request.status = "expired"
    chai_request.save(update_fields=["status"])
    if chai_request.status == "expired":
        _refund_chai_coins(chai_request)
    return True


def expire_due_requests():
    now = timezone.now()
    ids = list(ChaiRequest.objects.filter(status__in=("open", "matched"), expires_at__lte=now)
               .values_list("id", flat=True))
    return sum(_expire_locked(ChaiRequest(id=pk), now) for pk in ids)


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def scan(request, pk):
    _enabled(request.user)
    code = _clean(request.data.get("counter_code"), 10)
    with transaction.atomic():
        match = get_object_or_404(
            ChaiMatch.objects.select_for_update().select_related("request__shop", "request__requester", "accepter"),
            pk=pk,
        )
        chai_request = match.request
        if request.user.id not in (chai_request.requester_id, match.accepter_id):
            raise NotFound()
        now = timezone.now()
        if match.status == "completed":
            return Response({"status": "completed", "coins_awarded": match.coins_awarded})
        if match.status != "active" or chai_request.status != "matched":
            raise ValidationError("This meet-up is no longer active.")
        if now < chai_request.time_slot_start or now > chai_request.time_slot_end:
            raise ValidationError("Scan during the agreed time slot at the shop.")
        if counter.match(chai_request.shop, code) is None:
            raise ValidationError("Counter QR code expired or is not for this shop.")
        field = "requester_scanned_at" if request.user.id == chai_request.requester_id else "accepter_scanned_at"
        if getattr(match, field) is None:
            setattr(match, field, now)
            match.save(update_fields=[field])
        if match.requester_scanned_at and match.accepter_scanned_at:
            config = _config()
            shop_settings = getattr(chai_request.shop, "chai_settings", None)
            bonus_coins = shop_settings.bonus_coins if shop_settings else config.bonus_coins
            for user in (chai_request.requester, match.accepter):
                profile = _member(user, chai_request.shop)
                if not profile:
                    raise PermissionDenied("Both customers must be active members of this shop.")
                PurchaseEntry.objects.create(profile=profile, value=1, status="approved")
                engage.award_coins(profile, bonus_coins, "chai")
                user.chai_trust_score = min(100, user.chai_trust_score + 2)
                user.save(update_fields=["chai_trust_score"])
            match.status = "completed"
            match.completed_at = now
            match.coins_awarded = bonus_coins
            match.save(update_fields=["status", "completed_at", "coins_awarded"])
            chai_request.status = "completed"
            chai_request.save(update_fields=["status"])
            push(chai_request.requester, f"Chai meet-up completed at {chai_request.shop.name}. You earned {bonus_coins} coins.",
                 link=f"/app/#/chai/{match.pk}")
            push(match.accepter, f"Chai meet-up completed at {chai_request.shop.name}. You earned {bonus_coins} coins.",
                 link=f"/app/#/chai/{match.pk}")
    return Response({"status": match.status, "requester_scanned": bool(match.requester_scanned_at),
                     "accepter_scanned": bool(match.accepter_scanned_at), "coins_awarded": match.coins_awarded})


def _other_user(match, user):
    if user.id == match.request.requester_id:
        return match.accepter
    if user.id == match.accepter_id:
        return match.request.requester
    raise NotFound()


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def block(request, pk):
    _enabled(request.user)
    match = get_object_or_404(ChaiMatch.objects.select_related("request"), pk=pk)
    other = _other_user(match, request.user)
    ChaiBlock.objects.get_or_create(blocker=request.user, blocked_user=other)
    with transaction.atomic():
        if match.request.status == "matched":
            match.request.status = "cancelled"
            match.request.save(update_fields=["status"])
            if match.status == "active":
                match.status = "cancelled"
                match.save(update_fields=["status"])
                _refund_chai_coins(match.request)
    return Response({"status": "blocked"})


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def report(request, pk):
    _enabled(request.user)
    match = get_object_or_404(ChaiMatch.objects.select_related("request"), pk=pk)
    other = _other_user(match, request.user)
    reason = _clean(request.data.get("reason"), 200)
    if not reason:
        raise ValidationError({"reason": "Choose a reason or add a short note."})
    _, created = ChaiReport.objects.get_or_create(
        match=match, reporter=request.user, defaults={"reported_user": other, "reason": reason}
    )
    if not created:
        raise ValidationError("You have already reported this match.")
    if ChaiReport.objects.filter(reported_user=other).count() >= 3:
        User.objects.filter(pk=other.pk).update(chai_suspended=True)
    return Response({"status": "reported"}, status=HTTP_201_CREATED)


@api_view(["POST"])
@throttle_classes([ChaiThrottle])
def friend(request, pk):
    _enabled(request.user)
    match = get_object_or_404(ChaiMatch.objects.select_related("request"), pk=pk, status="completed")
    other = _other_user(match, request.user)
    user_a, user_b = sorted((request.user.id, other.id))
    friendship, _ = ChaiFriend.objects.get_or_create(user_a_id=user_a, user_b_id=user_b)
    field = "accepted_a" if request.user.id == user_a else "accepted_b"
    setattr(friendship, field, True)
    friendship.save(update_fields=[field])
    friendship.refresh_from_db()
    return Response({"friends": friendship.accepted_a and friendship.accepted_b,
                     "chat_open": friendship.accepted_a and friendship.accepted_b})