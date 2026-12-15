from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("viewer", "0264_model_optimizations_schema_and_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="gallery",
            name="extra_provider_data",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
