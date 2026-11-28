from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0027_purchaseentry_bill_fingerprint_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="AppAppearance",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ("design", models.CharField(
                    choices=[
                        ("minimal", "Modern minimal"),
                        ("aurora", "Aurora glass"),
                        ("brutal", "Neo-brutal pop"),
                        ("midnight", "Midnight luxe"),
                        ("organic", "Organic editorial"),
                    ],
                    default="minimal",
                    max_length=16,
                )),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
