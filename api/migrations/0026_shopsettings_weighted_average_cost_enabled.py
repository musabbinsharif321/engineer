# Generated manually for ShopSettings.weighted_average_cost_enabled

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0025_emailotp'),
    ]

    operations = [
        migrations.AddField(
            model_name='shopsettings',
            name='weighted_average_cost_enabled',
            field=models.BooleanField(default=True),
        ),
    ]
