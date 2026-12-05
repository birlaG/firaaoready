from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0032_alter_purchaseentry_bill_photo"),
    ]

    operations = [
        migrations.CreateModel(
            name="DonationLinkSettings",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ("donation_url", models.URLField(
                    blank=True,
                    help_text="Public HTTP(S) URL opened from the donation icon in the app header.",
                    max_length=500,
                )),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
