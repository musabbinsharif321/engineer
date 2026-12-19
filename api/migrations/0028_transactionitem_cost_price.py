# Generated manually for TransactionItem.cost_price historical COGS snapshot

from decimal import Decimal
import json
from django.db import migrations, models


def backfill_transaction_item_cost_prices(apps, schema_editor):
    Product = apps.get_model('api', 'Product')
    TransactionItem = apps.get_model('api', 'TransactionItem')

    inactive_statuses = {'pending', 'draft', 'cancelled', 'rejected'}

    for prod in Product.objects.all():
        items = list(
            TransactionItem.objects
            .filter(product_id=prod.id)
            .select_related('transaction')
            .order_by('transaction__created_at', 'transaction__id', 'id')
        )
        if not items:
            continue

        running_stock = float(prod.opening_stock or 0.0)
        running_price = float(prod.opening_purchase_price or prod.purchase_price or 0.0) if running_stock > 0 else 0.0
        to_update = []

        for item in items:
            tx = item.transaction
            if not tx or tx.status in inactive_statuses:
                continue

            tx_type = tx.transaction_type
            qty = float(item.quantity or 0.0)
            unit_price = float(item.price or 0.0)

            if tx_type == 'purchase':
                extra_per_unit = 0.0
                discount_per_unit = 0.0
                tx_items = list(TransactionItem.objects.filter(transaction_id=tx.id))
                tot_qty = sum(float(i.quantity or 0.0) for i in tx_items)
                items_sub = sum(float(i.price or 0.0) * float(i.quantity or 0.0) for i in tx_items)

                disc = float(tx.discount or 0.0)
                if disc > 0:
                    if items_sub > 0 and unit_price > 0:
                        discount_per_unit = disc * (unit_price / items_sub)
                    elif tot_qty > 0:
                        discount_per_unit = disc / tot_qty

                if tx.notes and tx.notes.strip().startswith('{'):
                    try:
                        meta = json.loads(tx.notes.split('\n')[0])
                        is_landed = meta.get('isLandedCostAuto', True)
                        if is_landed is not False and is_landed != 'false' and is_landed != 0:
                            tot_extra = float(meta.get('shippingCost') or 0.0) + float(meta.get('laborCost') or 0.0)
                            if tot_extra > 0 and tot_qty > 0:
                                extra_per_unit = tot_extra / tot_qty
                    except Exception:
                        pass

                landed_price = max(0.0, unit_price - discount_per_unit) + extra_per_unit
                if landed_price > 0:
                    if running_stock > 0 and running_price > 0 and (running_stock + qty) > 0:
                        running_price = ((running_stock * running_price) + (qty * landed_price)) / (running_stock + qty)
                    else:
                        running_price = landed_price
                running_stock += qty

            elif tx_type in ('sale', 'sale_return'):
                snap = running_price if running_price > 0 else float(prod.purchase_price or 0.0)
                if item.cost_price is None and snap > 0:
                    item.cost_price = Decimal(str(round(snap, 2)))
                    to_update.append(item)
                if tx_type == 'sale':
                    running_stock = max(0.0, running_stock - qty)
                else:
                    running_stock += qty

            elif tx_type == 'purchase_return':
                if running_stock > qty > 0 and running_price > 0 and unit_price > 0:
                    new_stock = running_stock - qty
                    rem_val = (running_stock * running_price) - (qty * unit_price)
                    if rem_val > 0:
                        running_price = rem_val / new_stock
                running_stock = max(0.0, running_stock - qty)

        if to_update:
            TransactionItem.objects.bulk_update(to_update, ['cost_price'])


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0027_product_opening_purchase_price'),
    ]

    operations = [
        migrations.AddField(
            model_name='transactionitem',
            name='cost_price',
            field=models.DecimalField(blank=True, decimal_places=2, default=None, max_digits=12, null=True),
        ),
        migrations.RunPython(backfill_transaction_item_cost_prices, migrations.RunPython.noop),
    ]
