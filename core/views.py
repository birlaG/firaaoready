import io
import math
import mimetypes
import segno
from urllib.parse import urlencode
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.db.models import Avg, Count, Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from .throttles import AuthThrottle
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from . import services
from . import blueprints
from .models import (Vendor, Business, ChaiInviteSettings, ChaiMatch, CustomerProfile, Feedback, Program, PurchaseEntry, Reward, Task, User,
                     ShopOffer, ShopOfferItem, ShopFollow, can_manage, new_shop_code)
from .notify import announce_shop_customers
from .serializers import (BusinessSerializer, CoinPurchaseSubmitSerializer, EntrySerializer, ProgramSerializer,
                          ShopOfferSerializer)


def _mgr_only(user):
    if user.role not in ("owner", "staff"):
        raise PermissionDenied("Owner or staff account required.")


def _owner_only(user):
    if user.role != "owner":
        raise PermissionDenied("Owner account required.")


def _customer_only(user):
    if user.role != "customer":
        raise PermissionDenied("Customer account required.")


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([AuthThrottle])
def register(request):
    d = request.data
    mobile, pw = str(d.get("mobile", "")).strip(), d.get("password", "")
    if not mobile.isdigit() or len(mobile) < 10 or len(pw) < 6:
        raise ValidationError("Valid mobile and 6+ char password required.")
    if User.objects.filter(username=mobile).exists():
        raise ValidationError("Mobile already registered.")
    role = d.get("role") if d.get("role") in ("owner", "vendor") else "customer"
    if str(d.get("accepted")).lower() not in ("true", "1", "on"):
        raise ValidationError("Please accept the Terms and Privacy Policy.")
    ref = Vendor.objects.filter(
        code=str(d.get("ref", "")).upper(),
        status="approved",
        user__is_active=True,
    ).first() if role == "owner" else None
    u = User.objects.create_user(username=mobile, password=pw, first_name=d.get("name", ""), role=role, referred_by=ref, consent_at=timezone.now())
    return Response({"token": Token.objects.create(user=u).key, "role": role}, status=201)


@api_view(["POST"])
@transaction.atomic
def create_business(request):
    _owner_only(request.user)
    upi = request.data.get("pay_upi_id")
    if upi and Business.objects.filter(pay_upi_id=upi).exists():
        raise ValidationError("This UPI ID is already registered.")
    s = BusinessSerializer(data=request.data)
    s.is_valid(raise_exception=True)
    biz = s.save(owner=request.user)
    if "setup" in request.data:
        key = biz.category if biz.category in blueprints.BLUEPRINTS else "other"
        blueprints.apply(biz, key, request.data["setup"])
    return Response(BusinessSerializer(biz).data, status=201)


@api_view(["POST"])
def regenerate_qr(request, code):
    biz = get_object_or_404(Business, shop_code=code, owner=request.user)
    biz.shop_code = new_shop_code()
    biz.save()
    return Response({"shop_code": biz.shop_code})


@api_view(["POST"])
@transaction.atomic
def create_program(request, code):
    """Body: {title, tasks:[{title,type,target,item_name,repeatable,max_per_customer,
    rewards:[{title,type,value,expiry_days,terms}]}]}"""
    biz = get_object_or_404(Business, shop_code=code, owner=request.user)
    d = request.data
    prog = Program.objects.create(business=biz, title=d.get("title", "Rewards"))
    reward_titles = []
    for t in d.get("tasks", []):
        rewards = t.pop("rewards", [])
        task = Task.objects.create(program=prog, **{k: t[k] for k in t if k in
            ("title", "type", "target", "item_name", "repeatable", "max_per_customer")})
        for r in rewards:
            reward = Reward.objects.create(task=task, **{k: r[k] for k in r if k in
                ("title", "type", "value", "expiry_days", "terms")})
            reward_titles.append(reward.title)
    if reward_titles:
        names = ", ".join(reward_titles[:3]) + (" and more" if len(reward_titles) > 3 else "")
        announce_shop_customers(
            biz, f"New rewards at {biz.name}: {names}.",
            link=f"/b/{biz.shop_code}/?tab=earn",
        )
    return Response(ProgramSerializer(prog).data, status=201)


@api_view(["GET"])
@permission_classes([AllowAny])
def discover_shops(request):
    """Search live shops and the shared demo catalogue by name, area, category, or offer item."""
    query = str(request.GET.get("q", "")).strip()[:120]
    category = str(request.GET.get("category", "")).strip()
    if category and category not in blueprints.BLUEPRINTS:
        raise ValidationError({"category": "Choose a valid shop category."})
    shops = Business.objects.filter(status="active")
    today = timezone.localdate()
    if query:
        offer_matches = ShopOffer.objects.filter(
            active=True
        ).filter(
            Q(ends_on__isnull=True) | Q(ends_on__gte=today)
        ).filter(
            Q(title__icontains=query) | Q(items__name__icontains=query)
        ).values("business_id")
        shops = shops.filter(
            Q(name__icontains=query)
            | Q(address__icontains=query)
            | Q(category__icontains=query)
            | Q(pk__in=offer_matches)
        ).distinct()
    if category:
        shops = shops.filter(category=category)
    try:
        lat = float(request.GET.get("lat")) if request.GET.get("lat") else None
        lng = float(request.GET.get("lng")) if request.GET.get("lng") else None
    except (TypeError, ValueError):
        lat = lng = None
    out = []
    joined_ids = set()
    followed_ids = set()
    if request.user.is_authenticated:
        joined_ids = set(request.user.profiles.filter(hidden_from_customer=False).values_list("business_id", flat=True))
        followed_ids = set(request.user.shop_follows.values_list("business_id", flat=True))
    businesses = (
        list(shops.filter(is_demo=False).select_related("owner").prefetch_related("offers__items__media", "chai_settings").order_by("name")[:200])
        + list(shops.filter(is_demo=True).select_related("owner").prefetch_related("offers__items__media", "chai_settings").order_by("category", "name")[:50])
    )
    chai_bonus = (ChaiInviteSettings.objects.filter(pk=1).values_list("bonus_coins", flat=True).first() or 20
                  if settings.CHAI_INVITE_ENABLED else 0)
    chai_radius = (ChaiInviteSettings.objects.filter(pk=1).values_list("invite_radius_km", flat=True).first() or 5
                   if settings.CHAI_INVITE_ENABLED else 0)
    rating_rows = Feedback.objects.filter(
        profile__business_id__in=[biz.id for biz in businesses]
    ).filter(
        Q(entry__status="approved") | Q(booking__status="completed")
    ).values("profile__business_id").annotate(
        average=Avg("rating"), count=Count("id")
    )
    ratings = {row["profile__business_id"]: row for row in rating_rows}
    for biz in businesses:
        if not biz.is_live:
            continue
        rating = ratings.get(biz.id)
        category = blueprints.BLUEPRINTS.get(biz.category, blueprints.BLUEPRINTS["other"])
        matched_items = []
        if query:
            for offer in biz.offers.all():
                if not offer.active or (offer.ends_on and offer.ends_on < today):
                    continue
                offer_title_match = query.lower() in (offer.title or "").lower()
                for item in offer.items.all():
                    if offer_title_match or query.lower() in item.name.lower():
                        matched_items.append({
                            "name": item.name,
                            "description": item.description,
                            "price": str(item.price),
                            "offer_price": str(item.offer_price),
                            "offer_type": offer.offer_type,
                            "title": offer.title,
                            "image_url": item.image.url if item.image else "",
                            "video_url": item.video.url if item.video else "",
                            "media": [{"kind": media.kind, "url": media.file.url, "position": media.position}
                                      for media in item.media.all()],
                        })
                        if len(matched_items) >= 3:
                            break
                if len(matched_items) >= 3:
                    break
        distance_km = None
        if lat is not None and lng is not None and biz.lat is not None and biz.lng is not None:
            rad = math.pi / 180
            dlat, dlng = (biz.lat - lat) * rad, (biz.lng - lng) * rad
            a = math.sin(dlat / 2) ** 2 + math.cos(lat * rad) * math.cos(biz.lat * rad) * math.sin(dlng / 2) ** 2
            distance_km = 6371 * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0, 1 - a)))
        active_offers = []
        for offer in biz.offers.all():
            if not offer.active or (offer.ends_on and offer.ends_on < today):
                continue
            items = [{
                "name": item.name,
                "description": item.description,
                "price": str(item.price),
                "offer_price": str(item.offer_price),
                "image_url": item.image.url if item.image else "",
                "video_url": item.video.url if item.video else "",
                "media": [{"kind": media.kind, "url": media.file.url, "position": media.position}
                          for media in item.media.all()],
            } for item in offer.items.all()[:4]]
            active_offers.append({
                "id": offer.id,
                "title": offer.title,
                "offer_type": offer.offer_type,
                "value": str(offer.value),
                "ends_on": offer.ends_on.isoformat() if offer.ends_on else None,
                "items": items,
            })
        shop_chai = getattr(biz, "chai_settings", None)
        shop_chai_enabled = bool(shop_chai and shop_chai.enabled and shop_chai.accepting_requests) if shop_chai else bool(settings.CHAI_INVITE_ENABLED)
        shop_chai_bonus = shop_chai.bonus_coins if shop_chai else chai_bonus
        shop_chai_radius = shop_chai.radius_km if shop_chai else chai_radius
        spin_available = biz.spin_wheels.filter(
            active=True,
        ).filter(Q(start_date__isnull=True) | Q(start_date__lte=today)).filter(
            Q(end_date__isnull=True) | Q(end_date__gte=today)
        ).exists()
        out.append({
            "name": biz.name, "category": biz.category, "tagline": biz.tagline,
            "category_label": category["label"], "category_label_hi": category["hi"],
            "category_emoji": category["emoji"], "is_demo": biz.is_demo,
            "address": biz.address, "shop_code": biz.shop_code, "brand_color": biz.brand_color,
            "logo_url": biz.logo.url if biz.logo else "", "lat": biz.lat, "lng": biz.lng,
            "distance_km": round(distance_km, 1) if distance_km is not None else None,
            "joined": biz.id in joined_ids,
            "followed": biz.id in followed_ids,
            "banner_image_url": biz.banner_image.url if biz.banner_image else "",
            "active_offers": active_offers,
            "spin_available": spin_available,
            "chai_enabled": shop_chai_enabled,
            "chai_bonus_coins": shop_chai_bonus,
            "chai_invite_cost_coins": shop_chai.invite_cost_coins if shop_chai else 10,
            "chai_invite_radius_km": shop_chai_radius,
            "rating_average": round(float(rating["average"]), 1) if rating else None,
            "rating_count": rating["count"] if rating else 0,
            "matched_items": matched_items,
        })
    followed_codes = {biz.shop_code for biz in businesses if biz.id in followed_ids}
    if followed_ids:
        out.sort(key=lambda x: (
            0 if x["shop_code"] in followed_codes else 1,
            x["distance_km"] is None,
            x["distance_km"] if x["distance_km"] is not None else 0,
            x["name"],
        ))
    elif lat is not None and lng is not None:
        out.sort(key=lambda x: (x["distance_km"] is None, x["distance_km"] if x["distance_km"] is not None else 0, x["name"]))
    categories = [{"key": key, "label": data["label"], "label_hi": data["hi"], "emoji": data["emoji"]}
                  for key, data in blueprints.BLUEPRINTS.items()]
    return Response({"shops": out, "categories": categories})


@api_view(["POST", "DELETE"])
def shop_follow(request, code):
    biz = get_object_or_404(Business, shop_code=code, status="active")
    if not biz.is_live:
        raise ValidationError("This shop is not taking customers right now.")
    if request.method == "DELETE":
        ShopFollow.objects.filter(user=request.user, business=biz).delete()
        return Response({"followed": False})
    follow, _ = ShopFollow.objects.get_or_create(user=request.user, business=biz)
    return Response({"followed": True, "followers": biz.followers.count()})


@api_view(["GET"])
@permission_classes([AllowAny])
def advertising_shops(request):
    """Return live, non-demo shops that have uploaded a customer-home banner."""
    raw_lat, raw_lng = request.GET.get("lat"), request.GET.get("lng")
    if (raw_lat is None) != (raw_lng is None):
        raise ValidationError("Provide both latitude and longitude.")
    try:
        lat = float(raw_lat) if raw_lat is not None else None
        lng = float(raw_lng) if raw_lng is not None else None
    except (TypeError, ValueError):
        raise ValidationError("Provide valid latitude and longitude.")
    if lat is not None and (not math.isfinite(lat) or not -90 <= lat <= 90):
        raise ValidationError({"lat": "Latitude must be between -90 and 90."})
    if lng is not None and (not math.isfinite(lng) or not -180 <= lng <= 180):
        raise ValidationError({"lng": "Longitude must be between -180 and 180."})

    candidates = Business.objects.filter(status="active", is_demo=False).exclude(
        banner_image=""
    ).select_related("owner").order_by("name")
    shops = []
    rad = math.pi / 180
    for biz in candidates:
        if not biz.is_live:
            continue
        distance_km = None
        if lat is not None and lng is not None and biz.lat is not None and biz.lng is not None:
            dlat, dlng = (biz.lat - lat) * rad, (biz.lng - lng) * rad
            a = math.sin(dlat / 2) ** 2 + math.cos(lat * rad) * math.cos(biz.lat * rad) * math.sin(dlng / 2) ** 2
            distance_km = 6371 * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0, 1 - a)))
        shops.append({
            "name": biz.name,
            "shop_code": biz.shop_code,
            "tagline": biz.tagline,
            "banner_image_url": biz.banner_image.url,
            "distance_km": round(distance_km, 1) if distance_km is not None else None,
        })
    if lat is not None and lng is not None:
        shops.sort(key=lambda shop: (
            shop["distance_km"] is None,
            shop["distance_km"] if shop["distance_km"] is not None else 0,
            shop["name"],
        ))
    return Response({"shops": shops[:20]})


@api_view(["GET"])
@permission_classes([AllowAny])
def public_business(request, code):
    """Landing page data for the scanned QR: profile, active programs, Pay link."""
    biz = get_object_or_404(Business, shop_code=code)
    if not biz.is_live:
        return Response({"name": biz.name, "paused": True})
    data = BusinessSerializer(biz).data
    category = blueprints.BLUEPRINTS.get(biz.category, blueprints.BLUEPRINTS["other"])
    data["category_label"] = category["label"]
    data["category_label_hi"] = category["hi"]
    data["category_emoji"] = category["emoji"]
    data["followed"] = bool(request.user.is_authenticated and ShopFollow.objects.filter(user=request.user, business=biz).exists())
    data["followers_count"] = biz.followers.count()
    rating = Feedback.objects.filter(profile__business=biz).filter(
        Q(entry__status="approved") | Q(booking__status="completed")
    ).aggregate(average=Avg("rating"), count=Count("id"))
    data["rating_average"] = round(float(rating["average"]), 1) if rating["average"] is not None else None
    data["rating_count"] = rating["count"]
    today = timezone.localdate()
    active_programs = biz.programs.filter(active=True).filter(
        Q(start__isnull=True) | Q(start__lte=today)
    ).filter(Q(end__isnull=True) | Q(end__gte=today))
    data["programs"] = ProgramSerializer(active_programs, many=True).data
    if biz.pay_upi_id:
        data["pay_link"] = "upi://pay?" + urlencode({"pa": biz.pay_upi_id, "pn": biz.name, "cu": "INR"})
    from . import engage
    from .serializers import ServiceSerializer
    data["boosts_now"] = [engage.boost_dict(b) for b in engage.active_boosts(biz)]
    data["services"] = ServiceSerializer(biz.services.filter(active=True), many=True).data if biz.bookings_enabled else []
    data["perks"] = {r.trigger: {"title": r.title} for r in biz.perk_rewards.filter(
        trigger__in=("welcome", "referral", "social")
    )}
    data["offers"] = ShopOfferSerializer(
        biz.offers.filter(active=True).filter(
            Q(ends_on__isnull=True) | Q(ends_on__gte=timezone.localdate())).prefetch_related("items"), many=True
    ).data
    data["brand"] = {"name": settings.BRAND_NAME, "domain": settings.BRAND_DOMAIN, "url": settings.BASE_URL}
    shop_chai = getattr(biz, "chai_settings", None)
    data["chai_enabled"] = bool(settings.CHAI_INVITE_ENABLED and (not shop_chai or (shop_chai.enabled and shop_chai.accepting_requests)))
    data["chai_bonus_coins"] = (shop_chai.bonus_coins if shop_chai else
                                 (ChaiInviteSettings.objects.filter(pk=1).values_list("bonus_coins", flat=True).first() or 20))
    data["chai_invite_cost_coins"] = shop_chai.invite_cost_coins if shop_chai else 10
    data["chai_invite_radius_km"] = (shop_chai.radius_km if shop_chai else
                                     (ChaiInviteSettings.objects.filter(pk=1).values_list("invite_radius_km", flat=True).first() or 5))
    coin_cfg = getattr(biz, "coin_program", None)
    data["coins"] = ({"spend_per_coin": coin_cfg.spend_per_coin, "visit_coins": coin_cfg.visit_coins,
                      "welcome_bonus": coin_cfg.welcome_bonus, "referrer_bonus": coin_cfg.referrer_bonus,
                      "friend_bonus": coin_cfg.friend_bonus} if coin_cfg and coin_cfg.enabled else None)
    data["tiers"] = [{"tier": t, "visits": n, "perk": perk} for t, n, perk in engage.tier_ladder(biz)[1:]]
    return Response(data)


@api_view(["GET"])
@permission_classes([AllowAny])
def business_qr(request, code):
    biz = get_object_or_404(Business, shop_code=code)
    buf = io.BytesIO()
    segno.make(f"{settings.BASE_URL}/b/{biz.shop_code}", error="m").save(buf, kind="png", scale=10, border=4)
    response = HttpResponse(buf.getvalue(), content_type="image/png")
    if request.GET.get("download") == "1":
        response["Content-Disposition"] = f'attachment; filename="{biz.shop_code}-shop-qr.png"'
    return response


@api_view(["POST"])
def join(request, code):
    biz = get_object_or_404(Business, shop_code=code)
    if not biz.is_live:
        raise ValidationError("This shop is paused.")
    p, created = CustomerProfile.objects.get_or_create(user=request.user, business=biz)
    ref = str(request.data.get("ref", "")).strip().upper()
    if created and ref:  # invited by another customer of this shop
        friend = CustomerProfile.objects.filter(business=biz, referral_code=ref, status="active").exclude(
            user=request.user).first()
        if friend:
            p.referred_by = friend
            p.save(update_fields=["referred_by"])
    if p.hidden_from_customer:
        p.hidden_from_customer = False
        p.save(update_fields=["hidden_from_customer"])
    if "consent" in request.data:
        p.marketing_consent = bool(request.data["consent"])
        p.save()
    return Response({"profile": p.id}, status=201)


@api_view(["POST"])
def submit_entry(request):
    task = get_object_or_404(Task, pk=request.data.get("task"))
    profile = get_object_or_404(CustomerProfile, user=request.user, business=task.program.business)
    e = services.submit_entry(profile, task, request.data.get("value", 1), request.FILES.get("bill_photo"), request.data.get("counter_code", ""),
                             _f(request.data.get("lat")), _f(request.data.get("lng")))
    return Response(EntrySerializer(e).data, status=201)


@api_view(["POST"])
def submit_coin_purchase(request, code):
    _customer_only(request.user)
    profile = get_object_or_404(CustomerProfile, user=request.user, business__shop_code=code)
    serializer = CoinPurchaseSubmitSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    e = services.submit_coin_purchase(
        profile, serializer.validated_data["amount"], serializer.validated_data["bill_photo"],
        _f(request.data.get("lat")), _f(request.data.get("lng")),
    )
    return Response(EntrySerializer(e).data, status=201)


@api_view(["GET"])
def bill_photo(request, pk):
    entry = get_object_or_404(PurchaseEntry.objects.select_related("profile__business"), pk=pk)
    profile = entry.profile
    authorized_customer = request.user.role == "customer" and profile.user_id == request.user.pk
    authorized_manager = request.user.role in ("owner", "staff") and can_manage(
        request.user, profile.business
    )
    if not authorized_customer and not authorized_manager:
        raise PermissionDenied("You cannot view this bill.")
    if not entry.bill_photo:
        raise Http404

    storage = entry.bill_photo.storage
    name = entry.bill_photo.name
    if storage.exists(name):
        bill = storage.open(name, "rb")
    elif default_storage.exists(name):
        bill = default_storage.open(name, "rb")
    else:
        raise Http404
    response = FileResponse(
        bill,
        content_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@api_view(["GET"])
def pending(request):
    _mgr_only(request.user)
    qs = PurchaseEntry.objects.filter(status="pending").filter(
        Q(profile__business__owner=request.user) | Q(profile__business__staff__user=request.user)
    ).select_related("profile__user", "profile__business", "task")
    return Response(EntrySerializer(qs.order_by("created_at"), many=True).data)


@api_view(["POST"])
def review(request, pk):
    _mgr_only(request.user)
    action = request.data.get("action")
    if action not in ("approve", "reject"):
        raise ValidationError("Choose approve or reject.")
    entry = get_object_or_404(PurchaseEntry, pk=pk)  # services.review_entry enforces owner/staff of that shop
    e = services.review_entry(entry, request.user, approve=action == "approve")
    return Response(EntrySerializer(e).data)


@api_view(["POST"])
def redeem(request):
    _mgr_only(request.user)
    g = services.redeem(request.data.get("code", ""), request.data.get("shop_code", ""), request.user)
    return Response({"status": g.status, "reward": g.reward.title})


@api_view(["POST"])
def redeem_lookup(request):
    _mgr_only(request.user)
    return Response(services.lookup_grant(request.data.get("code", ""), request.data.get("shop_code", ""), request.user))


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def reward_qr(request, code):
    """QR of the redeem link for a reward code. No database lookup: it only encodes a link, the code itself is the secret."""
    import re
    code = code.upper()
    if not re.fullmatch(r"[0-9A-F]{8}", code):
        return HttpResponse(status=404)
    buf = io.BytesIO()
    segno.make(f"{settings.BASE_URL}/app/?redeem={code}", error="m").save(buf, kind="png", scale=8, border=2)
    resp = HttpResponse(buf.getvalue(), content_type="image/png")
    resp["Cache-Control"] = "private, max-age=3600"
    return resp


@api_view(["GET"])
def my_shops(request):
    out = []
    for p in request.user.profiles.filter(hidden_from_customer=False).select_related("business"):
        entries = p.entries.select_related("task").order_by("-created_at", "-id")
        if p.history_hidden_before:
            entries = entries.filter(created_at__gte=p.history_hidden_before)
        out.append({
            "shop": p.business.name, "shop_code": p.business.shop_code, "consent": p.marketing_consent,
            "history_hidden_before": p.history_hidden_before,
            "progress": [{"task_id": t.task_id, "task": t.task.title, "task_type": t.task.type,
                          "current": t.current_value, "target": t.target or t.task.target,
                          "completed": t.completed_count} for t in p.progress.select_related("task")],
            "rewards": [{"title": g.reward.title, "type": g.reward.type, "value": g.reward.value,
                         "terms": g.reward.terms, "code": g.code, "status": g.status,
                         "expires_at": g.expires_at, "item_name": g.reward.item_name,
                         "original_price": g.reward.original_price, "offer_price": g.reward.offer_price,
                         "image": g.reward.image.url if g.reward.image else ""} for g in p.grants.select_related("reward")],
            "entries": [{"id": e.id, "task_id": e.task_id,
                         "task_title": e.task.title if e.task_id else "Coin purchase",
                         "task_type": e.task.type if e.task_id else "coin_only",
                         "value": e.value, "status": e.status,
                         "created_at": e.created_at, "reviewed_at": e.reviewed_at,
                         "bill_url": f"/api/entries/{e.pk}/bill/" if e.bill_photo else ""}
                        for e in entries[:10]],
        })
    return Response(out)


@api_view(["GET"])
def hidden_shops(request):
    _customer_only(request.user)
    return Response(list(request.user.profiles.filter(hidden_from_customer=True).select_related(
        "business"
    ).values("business__name", "business__shop_code")))


@api_view(["DELETE"])
def hide_shop(request, code):
    _customer_only(request.user)
    profile = get_object_or_404(CustomerProfile, user=request.user, business__shop_code=code)
    if not profile.hidden_from_customer:
        profile.hidden_from_customer = True
        profile.save(update_fields=["hidden_from_customer"])
    return Response(status=204)


@api_view(["POST"])
def restore_shop(request, code):
    _customer_only(request.user)
    profile = get_object_or_404(CustomerProfile, user=request.user, business__shop_code=code)
    if profile.hidden_from_customer:
        profile.hidden_from_customer = False
        profile.save(update_fields=["hidden_from_customer"])
    return Response({"shop_code": code, "hidden": False})


@api_view(["DELETE", "POST"])
def customer_history(request, code):
    _customer_only(request.user)
    profile = get_object_or_404(CustomerProfile, user=request.user, business__shop_code=code)
    if request.method == "DELETE":
        profile.history_hidden_before = timezone.now()
        profile.save(update_fields=["history_hidden_before"])
    else:
        profile.history_hidden_before = None
        profile.save(update_fields=["history_hidden_before"])
    return Response({"history_hidden_before": profile.history_hidden_before})


from django.contrib.auth import authenticate


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([AuthThrottle])
def login(request):
    mobile = request.data.get("mobile") or request.data.get("username")
    u = authenticate(username=str(mobile or "").strip(), password=request.data.get("password"))
    if not u:
        raise ValidationError("Wrong mobile or password.")
    return Response({"token": Token.objects.get_or_create(user=u)[0].key, "role": u.role, "needs_consent": u.consent_at is None})


@api_view(["GET", "PATCH"])
def profile(request):
    user = request.user
    if request.method == "PATCH":
        fields = []
        if "name" in request.data:
            name = request.data.get("name")
            if not isinstance(name, str) or len(name.strip()) > 150:
                raise ValidationError("Enter a name up to 150 characters.")
            user.first_name = name.strip()
            fields.append("first_name")
        if "dob" in request.data:
            value = request.data.get("dob")
            dob = parse_date(str(value)) if value else None
            if value and (dob is None or dob >= timezone.localdate()):
                raise ValidationError({"dob": "Enter a valid date before today."})
            user.dob = dob
            fields.append("dob")
        if "gender" in request.data:
            gender = str(request.data.get("gender", ""))
            if gender not in dict(User.GENDERS):
                raise ValidationError({"gender": "Choose a valid gender option."})
            user.gender = gender
            fields.append("gender")
        if "match_pref" in request.data:
            preference = str(request.data.get("match_pref", ""))
            if preference not in dict(User.MATCH_PREFERENCES):
                raise ValidationError({"match_pref": "Choose a valid match preference."})
            user.match_pref = preference
            fields.append("match_pref")
        if fields:
            user.save(update_fields=fields)
    return Response({
        "name": user.first_name, "mobile": user.username, "role": user.role,
        "email": user.email, "email_verified": user.email_verified,
        "phone_verified": user.phone_verified, "dob": user.dob, "gender": user.gender,
        "match_pref": user.match_pref, "chai_trust_score": user.chai_trust_score,
        "chai_suspended": user.chai_suspended,
        "chai_successful_meetups": ChaiMatch.objects.filter(status="completed").filter(
            Q(request__requester=user) | Q(accepter=user)
        ).count(),
        "chai_enabled": settings.CHAI_INVITE_ENABLED,
        "is_superuser": user.is_superuser,
    })


@api_view(["GET"])
def my_businesses(request):
    _mgr_only(request.user)
    out = []
    shops = request.user.businesses.all() if request.user.role == "owner" else [request.user.staff_of.business]
    for b in shops:
        d = BusinessSerializer(b).data
        d["programs"] = ProgramSerializer(b.programs.all(), many=True).data
        out.append(d)
    return Response(out)


from . import counter
from .models import StaffMember, can_manage


@api_view(["GET", "POST", "DELETE"])
def staff(request, code):
    biz = get_object_or_404(Business, shop_code=code, owner=request.user)
    if request.method == "GET":
        return Response([{"mobile": m.user.username, "name": m.user.first_name} for m in biz.staff.select_related("user")])
    d, mobile = request.data, str(request.data.get("mobile", "")).strip()
    if request.method == "DELETE":
        User.objects.filter(username=mobile, staff_of__business=biz).delete()
        return Response(status=204)
    if not mobile.isdigit() or len(mobile) < 10 or len(d.get("password", "")) < 6 or User.objects.filter(username=mobile).exists():
        raise ValidationError("Valid unused mobile and 6+ char password required.")
    u = User.objects.create_user(username=mobile, password=d["password"], first_name=d.get("name", ""), role="staff")
    StaffMember.objects.create(user=u, business=biz)
    return Response({"mobile": mobile}, status=201)


@api_view(["GET"])
def counter_code(request, code):
    biz = get_object_or_404(Business, shop_code=code)
    if not can_manage(request.user, biz):
        raise PermissionDenied()
    c, left = counter.current(biz)
    return Response({"code": c, "expires_in": left})


@api_view(["GET"])
@permission_classes([AllowAny])
def counter_qr(request, code):
    """QR for the counter screen. Only renders for a currently valid code (the code itself is the secret)."""
    biz = get_object_or_404(Business, shop_code=code)
    c = request.GET.get("c", "")
    if counter.match(biz, c) is None:
        return HttpResponse(status=404)
    buf = io.BytesIO()
    segno.make(f"{settings.BASE_URL}/b/{biz.shop_code}/?c={c}", error="m").save(buf, kind="png", scale=8, border=3)
    return HttpResponse(buf.getvalue(), content_type="image/png")


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None
