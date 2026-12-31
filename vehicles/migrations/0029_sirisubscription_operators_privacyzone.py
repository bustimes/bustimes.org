import django.contrib.gis.db.models.fields
from django.db import migrations, models


def unlimit_siri_feeds(apps, schema_editor):
    # real SIRI feeds, as opposed to Overland/Traccar tokens
    apps.get_model("vehicles", "SiriSubscription").objects.exclude(
        source__name="bustimes.org"
    ).update(operators="")


class Migration(migrations.Migration):
    dependencies = [
        ("vehicles", "0028_vehiclelocationhistory"),
    ]

    operations = [
        migrations.AlterField(
            model_name="sirisubscription",
            name="name",
            field=models.CharField(blank=True, max_length=64, unique=True),
        ),
        migrations.AddField(
            model_name="sirisubscription",
            name="operators",
            field=models.CharField(
                blank=True,
                default="NABO",
                help_text="Operator codes this token can post vehicles for, separated by spaces. Leave blank for no limit (e.g. a real SIRI feed)",
                max_length=255,
            ),
        ),
        migrations.CreateModel(
            name="PrivacyZone",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("name", models.CharField(max_length=64)),
                (
                    "geometry",
                    django.contrib.gis.db.models.fields.PolygonField(
                        help_text="Make it bigger than necessary, and not centred on the place to hide",
                        srid=4326,
                    ),
                ),
            ],
        ),
        migrations.RunPython(unlimit_siri_feeds, migrations.RunPython.noop),
    ]
