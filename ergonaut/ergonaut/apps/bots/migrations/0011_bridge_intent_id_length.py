from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ergonaut_bots", "0010_studio_render_bridge")]

    operations = [
        migrations.AlterField(
            model_name="studiobridgeintent",
            name="intent_id",
            field=models.CharField(max_length=64),
        ),
    ]
