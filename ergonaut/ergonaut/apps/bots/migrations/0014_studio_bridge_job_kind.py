from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ergonaut_bots", "0013_studio_bridge_service_intake")]

    operations = [
        migrations.AddField(
            model_name="studiobridgejob",
            name="kind",
            field=models.CharField(default="image", max_length=16),
        ),
    ]
