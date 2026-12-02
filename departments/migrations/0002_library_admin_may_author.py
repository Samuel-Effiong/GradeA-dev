from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("departments", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="department",
            name="library_admin_may_author",
            field=models.BooleanField(default=False),
        ),
    ]
