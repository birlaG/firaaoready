import hashlib
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core import blueprints
from core.models import (
    Business, CoinProgram, CoinReward, ScratchCampaign, ShopOffer, ShopOfferItem,
    SpinSegment, SpinWheel, Subscription, User,
)


DEMO_SHOPS = {
    "cafe": ("Demo Coffee Corner", "Coffee, quick bites and a sample Coffee Club.", "#8b5e3c",
             "percent_off", 15, [("Masala chai", 45, 38), ("Almond croissant", 120, 99)]),
    "restaurant": ("Demo Saffron Kitchen", "A sample dining rewards experience.", "#b9573e",
                   "bogo", 0, [("Lunch thali", 280, 0), ("Mango lassi", 90, 0)]),
    "grocery": ("Demo Neighbour Grocery", "Everyday essentials with neighbour rewards.", "#348060",
                "fixed_price", 0, [("Basmati rice · 1 kg", 180, 155), ("Fresh juice", 95, 80)]),
    "retail": ("Demo Style Studio", "New looks, member-only perks and sample offers.", "#8c4c7a",
               "percent_off", 20, [("Cotton kurta", 1499, 0), ("Canvas tote", 499, 0)]),
    "salon": ("Demo Glow Salon", "Explore salon bookings and visit rewards.", "#b34c78",
              "fixed_price", 0, [("Hair spa", 1200, 899), ("Beard trim", 250, 199)]),
    "fitness": ("Demo Motion Fitness", "Classes, sessions and consistency rewards.", "#357a91",
                "bogo", 0, [("Group class", 300, 0), ("Trial session", 0, 0)]),
    "services": ("Demo Handy Home Services", "Sample repair services, appointments and rewards.", "#596b84",
                 "percent_off", 10, [("Home inspection", 900, 0), ("Appliance tune-up", 1500, 0)]),
    "other": ("Demo Corner Market", "A sample loyalty programme for local shops.", "#5e63a6",
              "fixed_price", 0, [("Everyday essentials pack", 250, 199), ("Gift bundle", 500, 425)]),
    "agri_inputs": ("Demo Greenfield Agro", "Seeds and farm essentials with sample rewards.", "#648743",
                    "percent_off", 10, [("Garden seed kit", 220, 0), ("Organic soil mix", 350, 0)]),
    "medical_store": ("Demo Wellcare Pharmacy", "A sample pharmacy catalogue and loyalty programme.", "#3c8b87",
                      "fixed_price", 0, [("First-aid kit", 450, 399), ("Thermometer", 650, 575)]),
    "books_stationery": ("Demo Paper & Pages", "Books, stationery and member rewards.", "#bd8142",
                         "bogo", 0, [("Notebook set", 180, 0), ("Story book", 250, 0)]),
    "electronics": ("Demo Bright Tech", "Sample electronics offers and coin rewards.", "#4e76a5",
                    "percent_off", 12, [("USB-C charger", 899, 0), ("Wireless mouse", 799, 0)]),
    "hardware": ("Demo Build & Fix", "Tools, supplies and a sample customer rewards club.", "#a06c45",
                 "fixed_price", 0, [("Tool kit", 1250, 1099), ("LED work light", 650, 575)]),
    "automotive": ("Demo RoadReady Auto", "Sample vehicle-care offers and service rewards.", "#536b83",
                   "percent_off", 15, [("Car-care kit", 999, 0), ("Wiper pair", 750, 0)]),
    "pet_supplies": ("Demo Happy Paws", "Pet essentials, treats and sample member perks.", "#b17248",
                     "bogo", 0, [("Pet treat box", 320, 0), ("Toy bundle", 450, 0)]),
    "bakery_sweets": ("Demo Sweet Crumbs Bakery", "Fresh bakes with a sample buy-one-get-one offer.", "#b85c5b",
                      "bogo", 0, [("Assorted mithai box", 550, 0), ("Brownie box", 360, 0)]),
}


class Command(BaseCommand):
    help = "Create or update the shared, clearly marked customer demo shops."

    @transaction.atomic
    def handle(self, *args, **options):
        created = 0
        for category, data in blueprints.BLUEPRINTS.items():
            if category not in DEMO_SHOPS:
                raise CommandError(f"Missing demo shop data for category {category}.")
            created += self.seed_shop(category, data, DEMO_SHOPS[category])
        self.stdout.write(self.style.SUCCESS(
            f"Shared demo shop catalogue ready ({len(DEMO_SHOPS)} categories; {created} newly created)."
        ))

    def seed_shop(self, category, blueprint, demo):
        name, tagline, color, offer_type, offer_value, products = demo
        username = "demo" + hashlib.sha256(category.encode()).hexdigest()[:6]
        owner, owner_created = User.objects.get_or_create(
            username=username,
            defaults={"role": "owner", "first_name": "Demo", "last_name": "Shop"},
        )
        if not owner_created and not owner.businesses.filter(is_demo=True).exists():
            raise CommandError(f"Reserved demo account {username} is already in use.")
        if owner_created or owner.has_usable_password():
            owner.set_unusable_password()
            owner.role = "owner"
            owner.first_name = "Demo"
            owner.last_name = "Shop"
            owner.save(update_fields=["password", "role", "first_name", "last_name"])

        future = timezone.now() + timedelta(days=36500)
        subscription, _ = Subscription.objects.get_or_create(
            owner=owner, defaults={"trial_ends": future, "paid_until": future},
        )
        if subscription.paid_until is None or subscription.paid_until < timezone.now() + timedelta(days=365):
            subscription.paid_until = future
            subscription.save(update_fields=["paid_until"])

        business, was_created = Business.objects.get_or_create(
            owner=owner,
            defaults={
                "name": name, "category": category, "tagline": tagline,
                "address": "Sample listing · not a real shop",
                "about": "Shared demo shop. Prices, offers and rewards are examples for exploring OFFLet.",
                "brand_color": color, "status": "active", "is_demo": True,
                "approval_mode": "auto", "cooldown_minutes": 0, "daily_cap": 50,
                "require_bill_photo": False, "bookings_enabled": blueprint["bookings"],
            },
        )
        if not was_created and not business.is_demo:
            raise CommandError(f"Reserved demo business {name} is already in use.")
        if not was_created:
            business.name = name
            business.category = category
            business.tagline = tagline
            business.address = "Sample listing · not a real shop"
            business.about = "Shared demo shop. Prices, offers and rewards are examples for exploring OFFLet."
            business.brand_color = color
            business.status = "active"
            business.is_demo = True
            business.approval_mode = "auto"
            business.cooldown_minutes = 0
            business.daily_cap = 50
            business.require_bill_photo = False
            business.bookings_enabled = blueprint["bookings"]
            business.save()

        if not business.programs.exists():
            blueprints.apply(business, category)
        self.seed_offer(business, name, offer_type, offer_value, products)
        CoinProgram.objects.get_or_create(
            business=business,
            defaults={"enabled": True, "spend_per_coin": 100, "daily_cap": 500,
                      "welcome_bonus": 20, "visit_coins": 5},
        )
        for title, description, cost in (
            ("Demo free item", "A sample reward to explore coin redemption.", 30),
            ("Demo ₹50 voucher", "A sample voucher for trying the coin wallet.", 75),
        ):
            CoinReward.objects.get_or_create(
                business=business, title=title,
                defaults={"description": description, "cost": cost},
            )
        ScratchCampaign.objects.get_or_create(
            business=business,
            defaults={
                "active": True, "prize_title": "10% off a future visit",
                "prize_type": "percent_off", "prize_value": 10,
                "prize_terms": "Sample prize for exploring the demo shop.",
                "expiry_days": 14, "cards_per_deck": 20, "winning_cards": 2,
            },
        )
        self.seed_wheel(business)
        return int(was_created)

    @staticmethod
    def seed_offer(business, name, offer_type, offer_value, products):
        offer, _ = ShopOffer.objects.get_or_create(
            business=business, title="Demo shop special",
            defaults={"offer_type": offer_type, "value": offer_value, "active": True},
        )
        if not offer.items.exists():
            for item_name, price, offer_price in products:
                ShopOfferItem.objects.create(
                    offer=offer, name=item_name, price=price, offer_price=offer_price,
                )

    @staticmethod
    def seed_wheel(business):
        wheel, _ = SpinWheel.objects.get_or_create(
            business=business, name="Demo Spin & Win",
            defaults={"active": True, "audience": "all", "spins_per_day": 1},
        )
        if not wheel.segments.exists():
            for position, values in enumerate((
                ("Free treat", "free_item", 35, "🎁", 0, "#e07a5f"),
                ("10% off", "percent_off", 25, "🏷️", 10, "#3d9970"),
                ("₹50 off", "flat_off", 25, "🪙", 50, "#5577bb"),
                ("Try again", "empty", 15, "✨", 0, "#9574b8"),
            )):
                label, reward_type, probability, icon, value, color = values
                SpinSegment.objects.create(
                    wheel=wheel, position=position, label=label, reward_type=reward_type,
                    probability=probability, icon=icon, value=value, color=color, expiry_days=14,
                )
