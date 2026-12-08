from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0035_alter_chaimatch_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="chaiinvitesettings",
            name="invite_radius_km",
            field=models.PositiveSmallIntegerField(default=5),
        ),
    ]