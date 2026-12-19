# Generated manually for Product.opening_purchase_price

from django.db import migrations, models


def backfill_opening_purchase_price(apps, schema_editor):
    Product = apps.get_model('api', 'Product')
    for prod in Product.objects.filter(opening_stock__gt=0):
        if (prod.opening_purchase_price is None or prod.opening_purchase_price == 0) and prod.purchase_price:
            prod.opening_purchase_price = prod.purchase_price
            prod.save(update_fields=['opening_purchase_price'])


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0026_shopsettings_weighted_average_cost_enabled'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='opening_purchase_price',
            field=models.DecimalField(decimal_places=2, default=0.0, max_digits=12),
        ),
        migrations.RunPython(backfill_opening_purchase_price, migrations.RunPython.noop),
    ]
