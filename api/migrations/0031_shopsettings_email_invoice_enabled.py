# Generated migration for ShopSettings.email_invoice_enabled

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0030_add_language_preferences'),
    ]

    operations = [
        migrations.AddField(
            model_name='shopsettings',
            name='email_invoice_enabled',
            field=models.BooleanField(default=True),
        ),
    ]
