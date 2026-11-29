from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0028_appappearance"),
    ]

    operations = [
        migrations.CreateModel(
            name="OfferInterest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("message", models.CharField(blank=True, max_length=240)),
                ("status", models.CharField(
                    choices=[("new", "New"), ("contacted", "Contacted"), ("closed", "Closed")],
                    default="new", max_length=12,
                )),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("item", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="interests", to="core.shopofferitem",
                )),
                ("profile", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="offer_interests", to="core.customerprofile",
                )),
            ],
            options={
                "ordering": ("-created_at", "-id"),
            },
        ),
        migrations.AddConstraint(
            model_name="offerinterest",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "new")),
                fields=("profile", "item"),
                name="one_new_offer_interest_per_item",
            ),
        ),
    ]
