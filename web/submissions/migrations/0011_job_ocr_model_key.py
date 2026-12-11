from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("submissions", "0010_alter_job_options"),
    ]

    operations = [
        migrations.AddField(
            model_name="job",
            name="ocr_model_key",
            field=models.CharField(blank=True, max_length=32),
        ),
    ]
