from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("users", "0003_api_key")]
    operations = [
        migrations.AddField(
            model_name="user", name="voice_preferences", field=models.JSONField(blank=True, default=dict)
        )
    ]
