from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0029_offerinterest"),
    ]

    operations = [
        migrations.AddField(
            model_name="business",
            name="is_demo",
            field=models.BooleanField(db_index=True, default=False),
        ),
    ]
