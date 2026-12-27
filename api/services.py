from decimal import Decimal
import json
from django.db.models import Sum
from .models import Product, TransactionItem, ShopSettings
from .i18n import msg


def _is_wac_enabled_for_shop(shop):
    """
    Checks whether Weighted Average Cost (WAC) is enabled for a given TenantShop (or default shop).
    Defaults to True for backward compatibility if no ShopSettings record exists.
    """
    try:
        shop_id = getattr(shop, 'id', shop) if shop is not None else None
        if shop_id:
            settings_obj = ShopSettings.objects.filter(shop_id=shop_id).first()
        else:
            settings_obj = ShopSettings.objects.first()
        if settings_obj is not None:
            return bool(settings_obj.weighted_average_cost_enabled)
    except Exception:
        pass
    return True


def _is_wac_enabled_for_product(product):
    """
    Checks whether Weighted Average Cost (WAC) is enabled for the product's shop.
    Defaults to True for backward compatibility if no ShopSettings record exists.
    """
    return _is_wac_enabled_for_shop(getattr(product, 'shop_id', None))


def _normalize_unit_family(unit_str):
    u = (unit_str or '').strip().lower()
    if u in ('কেজি', 'kg', 'kilogram', 'টন', 'ton', 'tonne'):
        return 'weight'
    if u in ('বস্তা', 'ব্যাগ', 'bag', 'sack'):
        return 'bag'
    if u in ('পিস', 'টি', 'pcs', 'pc', 'piece'):
        return 'piece'
    if u in ('ফুট', 'ft', 'সেফটি', 'cft'):
        return 'volume'
    return u or 'piece'


def _unit_weight_multiplier(unit_str):
    u = (unit_str or '').strip().lower()
    if u in ('টন', 'ton', 'tonne'):
        return 1000.0
    return 1.0


def _get_purchase_extra_per_unit(tx):
    """
    Extracts simple shipping + labor extra cost per unit from transaction notes JSON
    when isLandedCostAuto is enabled (legacy single-unit helper).
    """
    if not tx or not tx.notes or not tx.notes.strip().startswith('{'):
        return 0.0
    try:
        first_line = tx.notes.split('\n')[0]
        meta = json.loads(first_line)
        is_landed_auto = meta.get('isLandedCostAuto', True)
        if is_landed_auto is not False and is_landed_auto != 'false' and is_landed_auto != 0:
            ship = float(meta.get('shippingCost') or 0.0)
            lab = float(meta.get('laborCost') or 0.0)
            tot_extra = ship + lab
            if tot_extra > 0:
                tot_qty = float(tx.items.aggregate(total=Sum('quantity'))['total'] or 0)
                if tot_qty > 0:
                    return tot_extra / tot_qty
    except Exception:
        pass
    return 0.0


def _get_purchase_item_cost_components(tx, item, tx_items_cache=None):
    """
    Computes exact (net_unit_price, discount_per_unit, extra_per_unit, landed_price)
    for a purchase TransactionItem:
    1. Deducts supplier invoice commission/discount (`tx.discount`) proportionally across items.
    2. Allocates shipping + labor (`isLandedCostAuto`):
       - Per normalized unit when all items share the same unit family (e.g. all bags or all kg/ton).
       - Proportionally by item value when incompatible unit families (e.g. kg rod + bag cement)
         are mixed on the same purchase invoice.
    """
    unit_price = float(item.price or 0.0)
    if not tx:
        return unit_price, 0.0, 0.0, unit_price

    if tx_items_cache is not None and tx.id in tx_items_cache:
        tx_items = tx_items_cache[tx.id]
    else:
        tx_items = list(tx.items.all())
        if tx_items_cache is not None:
            tx_items_cache[tx.id] = tx_items

    items_subtotal = sum(float(i.price or 0.0) * float(i.quantity or 0.0) for i in tx_items)
    raw_tot_qty = sum(float(i.quantity or 0.0) for i in tx_items)

    # 1. Supplier commission / invoice-level discount deduction per unit
    discount_per_unit = 0.0
    tx_discount = float(tx.discount or 0.0)
    if tx_discount > 0:
        if items_subtotal > 0 and unit_price > 0:
            discount_per_unit = tx_discount * (unit_price / items_subtotal)
        elif raw_tot_qty > 0:
            discount_per_unit = tx_discount / raw_tot_qty

    net_unit_price = max(0.0, unit_price - discount_per_unit)

    # 2. Extra shipping + labor allocation per unit (when isLandedCostAuto is active)
    extra_per_unit = 0.0
    if tx.notes and tx.notes.strip().startswith('{'):
        try:
            first_line = tx.notes.split('\n')[0]
            meta = json.loads(first_line)
            is_landed_auto = meta.get('isLandedCostAuto', True)
            if is_landed_auto is not False and is_landed_auto != 'false' and is_landed_auto != 0:
                ship = float(meta.get('shippingCost') or 0.0)
                lab = float(meta.get('laborCost') or 0.0)
                tot_extra = ship + lab
                if tot_extra > 0 and tx_items:
                    families = {_normalize_unit_family(i.unit) for i in tx_items}
                    if len(families) == 1:
                        item_mult = _unit_weight_multiplier(item.unit)
                        norm_tot_qty = sum(
                            float(i.quantity or 0.0) * _unit_weight_multiplier(i.unit)
                            for i in tx_items
                        )
                        if norm_tot_qty > 0:
                            extra_per_unit = (tot_extra / norm_tot_qty) * item_mult
                    else:
                        # Mixed unit families (e.g. kg rod + bag cement): allocate by line value share
                        if items_subtotal > 0 and unit_price > 0:
                            extra_per_unit = tot_extra * (unit_price / items_subtotal)
                        elif raw_tot_qty > 0:
                            extra_per_unit = tot_extra / raw_tot_qty
        except Exception:
            pass

    landed_price = net_unit_price + extra_per_unit
    return net_unit_price, discount_per_unit, extra_per_unit, landed_price


def _compute_weighted_average_cost(running_stock, running_price, qty, landed_price):
    """
    Computes weighted average purchase cost:
    ((current_stock * current_avg_cost) + (new_qty * new_landed_cost)) / (current_stock + new_qty)
    """
    if landed_price <= 0:
        return running_price
    if running_stock > 0 and running_price > 0 and (running_stock + qty) > 0:
        return ((running_stock * running_price) + (qty * landed_price)) / (running_stock + qty)
    return landed_price


def _compute_wac_after_purchase_return(running_stock, running_price, return_qty, return_price):
    """
    Adjusts weighted average purchase cost when purchased goods are returned to a supplier:
    ((current_stock * current_avg_cost) - (return_qty * return_rate)) / (current_stock - return_qty)
    Guards against negative or zero remaining valuation.
    """
    if return_qty <= 0 or return_price <= 0 or running_price <= 0:
        return running_price
    if running_stock > return_qty:
        new_stock = running_stock - return_qty
        remaining_value = (running_stock * running_price) - (return_qty * return_price)
        if remaining_value > 0 and new_stock > 0:
            return remaining_value / new_stock
    return running_price


def recalculate_product_stock_and_cost(product_or_id):
    """
    Chronologically recalculates stock (always), weighted average purchase price
    (only when ShopSettings.weighted_average_cost_enabled is True), and synchronizes
    chronological sale item COGS snapshots (`TransactionItem.cost_price`).
    """
    if not product_or_id:
        return None

    if isinstance(product_or_id, (int, str)):
        try:
            product = Product.objects.get(id=int(product_or_id))
        except (Product.DoesNotExist, ValueError):
            return None
    else:
        product = product_or_id

    wac_enabled = _is_wac_enabled_for_product(product)

    items_list = list(
        TransactionItem.objects
        .filter(product=product)
        .select_related('transaction')
        .order_by('transaction__created_at', 'transaction__id', 'id')
    )

    inactive_statuses = {'pending', 'draft', 'cancelled', 'rejected'}
    active_items = [
        it for it in items_list
        if it.transaction
        and it.transaction.status not in inactive_statuses
        and 'isHistoricalLedger' not in (it.transaction.notes or '')
    ]
    has_active_purchases = any(
        it.transaction.transaction_type == 'purchase'
        for it in active_items
    )

    running_stock = float(product.opening_stock or 0.0)
    manual_cost_initialized = False
    if wac_enabled:
        opening_cost = float(product.opening_purchase_price or 0.0)
        # Self-heal legacy products that had opening_stock > 0 before opening_purchase_price existed
        if running_stock > 0 and opening_cost <= 0 and not has_active_purchases and float(product.purchase_price or 0.0) > 0:
            opening_cost = float(product.purchase_price)
            product.opening_purchase_price = product.purchase_price
            product.save(update_fields=['opening_purchase_price'])
        running_purchase_price = opening_cost if running_stock > 0 else (
            float(product.purchase_price or 0.0) if not has_active_purchases else 0.0
        )
    else:
        running_purchase_price = float(product.purchase_price or 0.0)
        # If manual mode product was created with 0 purchase_price and later purchased, initialize from first positive purchase
        if running_purchase_price <= 0 and has_active_purchases:
            first_pos_purchase = next(
                (float(it.price or 0.0) for it in active_items if it.transaction.transaction_type == 'purchase' and float(it.price or 0.0) > 0),
                0.0,
            )
            if first_pos_purchase > 0:
                running_purchase_price = first_pos_purchase
                manual_cost_initialized = True

    if not active_items:
        product.stock = product.opening_stock or Decimal('0.00')
        if wac_enabled and running_stock > 0 and running_purchase_price > 0:
            product.purchase_price = Decimal(str(round(running_purchase_price, 2)))
            product.save(update_fields=['stock', 'purchase_price'])
        else:
            product.save(update_fields=['stock'])
        return product

    tx_items_cache = {}
    cost_snapshot_updates = []
    zero_cost_sale_items = []

    for item in active_items:
        tx = item.transaction
        tx_type = tx.transaction_type
        qty = float(item.quantity or 0.0)
        unit_price = float(item.price or 0.0)

        if tx_type == 'purchase':
            if wac_enabled:
                _, _, _, landed_price = _get_purchase_item_cost_components(tx, item, tx_items_cache)
                running_purchase_price = _compute_weighted_average_cost(
                    max(0.0, running_stock), running_purchase_price, qty, landed_price
                )
            running_stock += qty

        elif tx_type in ('sale', 'sale_return'):
            tx_wac_applied = True
            if tx.notes and tx.notes.strip().startswith('{'):
                try:
                    tx_meta = json.loads(tx.notes.split('\n')[0])
                    if tx_meta.get('wacApplied') is False or tx_meta.get('wacApplied') == 'false':
                        tx_wac_applied = False
                except Exception:
                    pass

            effective_cost = running_purchase_price if running_purchase_price > 0 else float(product.purchase_price or 0.0)
            if effective_cost > 0:
                target_dec = Decimal(str(round(effective_cost, 2)))
                # Only auto-recompute sale cost_price if BOTH current shop WAC is ON AND the sale itself occurred under WAC ON
                if wac_enabled and tx_wac_applied:
                    if item.cost_price != target_dec:
                        item.cost_price = target_dec
                        cost_snapshot_updates.append(item)
                elif item.cost_price is None or item.cost_price <= 0:
                    item.cost_price = target_dec
                    cost_snapshot_updates.append(item)
            else:
                zero_cost_sale_items.append((item, tx_wac_applied))

            if tx_type == 'sale':
                # Do not clamp mid-loop so pending orders approved after a subsequent stock-in purchase conserve exact net stock
                running_stock -= qty
            else:
                running_stock += qty

        elif tx_type == 'purchase_return':
            if wac_enabled:
                running_purchase_price = _compute_wac_after_purchase_return(
                    max(0.0, running_stock), running_purchase_price, qty, unit_price
                )
            running_stock -= qty

    # Backfill any earlier-timestamped sale items (e.g. pending order created minutes before a stock-in purchase)
    if zero_cost_sale_items and running_purchase_price > 0:
        fallback_dec = Decimal(str(round(running_purchase_price, 2)))
        for z_item, z_wac_applied in zero_cost_sale_items:
            if (wac_enabled and z_wac_applied) or z_item.cost_price is None or z_item.cost_price <= 0:
                z_item.cost_price = fallback_dec
                cost_snapshot_updates.append(z_item)

    if cost_snapshot_updates:
        # Deduplicate items before bulk_update
        unique_updates = list({it.id: it for it in cost_snapshot_updates}.values())
        TransactionItem.objects.bulk_update(unique_updates, ['cost_price'])

    product.stock = Decimal(str(round(max(0.0, running_stock), 2)))
    if (wac_enabled or manual_cost_initialized) and running_purchase_price > 0:
        product.purchase_price = Decimal(str(round(running_purchase_price, 2)))
        product.save(update_fields=['stock', 'purchase_price'])
    else:
        product.save(update_fields=['stock'])
    return product


def recalculate_all_shop_products_wac(shop=None):
    """
    Recalculates stock & weighted average purchase price across all products of a shop
    (used when WAC is toggled ON in ShopSettings so inventory costs sync immediately).
    """
    qs = Product.objects.filter(shop=shop) if shop is not None else Product.objects.all()
    count = 0
    for prod in qs:
        recalculate_product_stock_and_cost(prod)
        count += 1
    return count


def generate_product_cost_log(product_or_id, lang='bn'):
    """
    Generates a full chronological step-by-step history log for a product,
    showing every invoice, quantity change, rate, and weighted cost calculation formula
    (or manual stock history when WAC is disabled).
    """
    lang = 'en' if str(lang or '').lower().startswith('en') else 'bn'
    if not product_or_id:
        return None

    if isinstance(product_or_id, (int, str)):
        try:
            product = Product.objects.get(id=int(product_or_id))
        except (Product.DoesNotExist, ValueError):
            return None
    else:
        product = product_or_id

    wac_enabled = _is_wac_enabled_for_product(product)

    items_list = list(
        TransactionItem.objects
        .filter(product=product)
        .select_related('transaction', 'transaction__party')
        .order_by('transaction__created_at', 'transaction__id', 'id')
    )

    inactive_statuses = {'pending', 'draft', 'cancelled', 'rejected'}
    has_active_purchases = any(
        it.transaction and it.transaction.transaction_type == 'purchase' and it.transaction.status not in inactive_statuses
        for it in items_list
    )

    logs = []
    running_stock = float(product.opening_stock or 0.0)
    if wac_enabled:
        opening_cost = float(product.opening_purchase_price or 0.0)
        if running_stock > 0 and opening_cost <= 0 and not has_active_purchases and float(product.purchase_price or 0.0) > 0:
            opening_cost = float(product.purchase_price)
        running_purchase_price = opening_cost if running_stock > 0 else (
            float(product.purchase_price or 0.0) if not has_active_purchases else 0.0
        )
    else:
        running_purchase_price = float(product.purchase_price or 0.0)
    any_prior_edited = False

    if product.opening_stock and float(product.opening_stock) > 0:
        opening_qty = round(float(product.opening_stock), 2)
        opening_rate = round(running_purchase_price, 2)
        logs.append({
            'transaction_id': 0,
            'invoice_no': 'OPENING-STOCK',
            'date': product.created_at.strftime('%d/%m/%Y %I:%M %p') if product.created_at else '',
            'raw_date': product.created_at.isoformat() if product.created_at else '',
            'type': 'opening_stock',
            'type_bn': msg(lang, 'প্রারম্ভিক মজুদ (Opening Stock)', 'Opening Stock'),
            'transaction_type': 'opening_stock',
            'transaction_type_label': msg(lang, 'প্রারম্ভিক মজুদ (Opening Stock)', 'Opening Stock'),
            'party_name': msg(lang, 'দোকান মজুদ', 'Shop Stock'),
            'quantity': opening_qty,
            'unit': product.unit,
            'rate': opening_rate,
            'unit_price': opening_rate,
            'extra_per_unit': 0.0,
            'extra_cost_per_unit': 0.0,
            'discount_per_unit': 0.0,
            'landed_cost': opening_rate,
            'landed_price': opening_rate,
            'stock_before': 0.0,
            'stock_after': opening_qty,
            'cost_before': 0.0,
            'cost_after': opening_rate,
            'cost_change': 0.0,
            'formula': msg(
                lang,
                f"প্রারম্ভিক মজুদ: +{opening_qty} {product.unit} (প্রারম্ভিক দর: ৳{opening_rate})",
                f"Opening Stock: +{opening_qty} {product.unit} (Opening Rate: ৳{opening_rate})",
            ),
            'is_edited': False,
            'edited_at': '',
            'recalculation_reason': '',
            'subsequent_purchases_recalculated': 0,
            'subsequent_transactions_recalculated': 0,
            'was_recomputed_due_to_prior_edit': False,
        })

    tx_items_cache = {}

    for idx, item in enumerate(items_list):
        tx = item.transaction
        if not tx or tx.status in inactive_statuses or 'isHistoricalLedger' in (tx.notes or ''):
            continue

        tx_type = tx.transaction_type
        qty = float(item.quantity or 0.0)
        unit_price = float(item.price or 0.0)
        stock_before = running_stock
        cost_before = running_purchase_price

        formula = ""
        extra_per_unit = 0.0
        discount_per_unit = 0.0
        landed_cost_val = unit_price

        if tx_type == 'purchase':
            if wac_enabled:
                net_unit_price, discount_per_unit, extra_per_unit, landed_price = _get_purchase_item_cost_components(
                    tx, item, tx_items_cache
                )
                landed_cost_val = landed_price
                running_purchase_price = _compute_weighted_average_cost(
                    stock_before, cost_before, qty, landed_price
                )
                if stock_before > 0 and cost_before > 0 and (stock_before + qty) > 0 and landed_price > 0:
                    formula = (
                        f"(({round(stock_before, 2)} × ৳{round(cost_before, 2)}) + "
                        f"({round(qty, 2)} × ৳{round(landed_price, 2)})) ÷ "
                        f"{round(stock_before + qty, 2)} = ৳{round(running_purchase_price, 2)}"
                    )
                elif landed_price > 0:
                    parts = [msg(lang, f"মূল ৳{round(unit_price, 2)}", f"Base ৳{round(unit_price, 2)}")]
                    if discount_per_unit > 0:
                        parts.append(msg(lang, f"- কমিশন ৳{round(discount_per_unit, 2)}", f"- Commission ৳{round(discount_per_unit, 2)}"))
                    if extra_per_unit > 0:
                        parts.append(msg(lang, f"+ খরচ ৳{round(extra_per_unit, 2)}", f"+ Expense ৳{round(extra_per_unit, 2)}"))
                    if len(parts) > 1:
                        formula = msg(
                            lang,
                            f"নতুন গড় ক্রয়মূল্য: {' '.join(parts)} = ৳{round(landed_price, 2)}",
                            f"New Avg Cost: {' '.join(parts)} = ৳{round(landed_price, 2)}",
                        )
                    else:
                        formula = msg(
                            lang,
                            f"নতুন গড় ক্রয়মূল্য: ৳{round(landed_price, 2)}",
                            f"New Avg Cost: ৳{round(landed_price, 2)}",
                        )
                else:
                    formula = msg(
                        lang,
                        f"ক্রয়: +{round(qty, 2)} {product.unit}",
                        f"Purchase: +{round(qty, 2)} {product.unit}",
                    )
            else:
                formula = msg(
                    lang,
                    f"ক্রয়: +{round(qty, 2)} {product.unit} (ম্যানুয়াল ক্রয়মূল্য মোড — গড় ক্রয়মূল্য বন্ধ)",
                    f"Purchase: +{round(qty, 2)} {product.unit} (Manual cost mode — WAC off)",
                )

            running_stock += qty

        elif tx_type == 'sale':
            running_stock = max(0.0, running_stock - qty)
            sale_snap = float(item.cost_price) if (item.cost_price is not None and item.cost_price > 0) else round(running_purchase_price, 2)
            formula = msg(
                lang,
                f"বিক্রি: -{round(qty, 2)} {product.unit} (হিসাবকৃত ক্রয়মূল্য ৳{round(sale_snap, 2)})",
                f"Sale: -{round(qty, 2)} {product.unit} (Recorded Cost ৳{round(sale_snap, 2)})",
            )

        elif tx_type == 'sale_return':
            running_stock += qty
            formula = msg(
                lang,
                f"বিক্রয় ফেরত: +{round(qty, 2)} {product.unit} (ক্রয়মূল্য ৳{round(running_purchase_price, 2)})",
                f"Sale Return: +{round(qty, 2)} {product.unit} (Cost ৳{round(running_purchase_price, 2)})",
            )

        elif tx_type == 'purchase_return':
            if wac_enabled:
                running_purchase_price = _compute_wac_after_purchase_return(
                    stock_before, cost_before, qty, unit_price
                )
            running_stock = max(0.0, running_stock - qty)
            if wac_enabled and round(running_purchase_price, 2) != round(cost_before, 2) and running_stock > 0:
                prefix = msg(lang, 'ক্রয় ফেরত সমন্বয়', 'Purchase Return Adjustment')
                formula = (
                    f"{prefix}: (({round(stock_before, 2)} × ৳{round(cost_before, 2)}) - "
                    f"({round(qty, 2)} × ৳{round(unit_price, 2)})) ÷ "
                    f"{round(running_stock, 2)} = ৳{round(running_purchase_price, 2)}"
                )
            else:
                formula = msg(
                    lang,
                    f"ক্রয় ফেরত: -{round(qty, 2)} {product.unit} (ক্রয়মূল্য ৳{round(running_purchase_price, 2)})",
                    f"Purchase Return: -{round(qty, 2)} {product.unit} (Cost ৳{round(running_purchase_price, 2)})",
                )

        party_name = tx.party_name or (tx.party.name if tx.party else '')

        type_labels = {
            'purchase': msg(lang, 'ক্রয় (Purchase)', 'Purchase'),
            'sale': msg(lang, 'বিক্রয় (Sale)', 'Sale'),
            'sale_return': msg(lang, 'বিক্রয় ফেরত (Sale Return)', 'Sale Return'),
            'purchase_return': msg(lang, 'ক্রয় ফেরত (Purchase Return)', 'Purchase Return'),
            'payment_in': msg(lang, 'পেমেন্ট গ্রহণ', 'Payment Received'),
            'payment_out': msg(lang, 'পেমেন্ট প্রদান', 'Payment Made'),
            'loan_in': msg(lang, 'লোন গ্রহণ', 'Loan Received'),
        }

        # Check if transaction was edited/updated after its creation
        is_edited = False
        edit_date_str = ""
        subsequent_purchases_count = 0
        subsequent_total_count = 0
        recalc_reason = ""

        if tx.updated_at and tx.created_at:
            time_diff = (tx.updated_at - tx.created_at).total_seconds()
            if time_diff > 10:  # edited more than 10s after initial creation
                is_edited = True
                any_prior_edited = True
                edit_date_str = tx.updated_at.strftime('%d/%m/%Y %I:%M %p')
                subsequent_items = items_list[idx + 1:]
                subsequent_purchases_count = sum(1 for it in subsequent_items if it.transaction and it.transaction.transaction_type == 'purchase')
                subsequent_total_count = len(subsequent_items)
                recalc_reason = msg(
                    lang,
                    "চালানটিতে পণ্য বা পরিমাণ সংশোধন করায় পূর্ববর্তী স্টক পরিবর্তিত হয়েছিল।",
                    "Items or quantities were edited in this invoice, recalculating prior stock & cost.",
                )

        logs.append({
            'transaction_id': tx.id,
            'invoice_no': tx.invoice_no,
            'date': tx.created_at.strftime('%d/%m/%Y %I:%M %p') if tx.created_at else '',
            'raw_date': tx.created_at.isoformat() if tx.created_at else '',
            'is_edited': is_edited,
            'edited_at': edit_date_str,
            'recalculation_reason': recalc_reason,
            'subsequent_purchases_recalculated': subsequent_purchases_count,
            'subsequent_transactions_recalculated': subsequent_total_count,
            'was_recomputed_due_to_prior_edit': (not is_edited) and any_prior_edited,
            'transaction_type': tx_type,
            'transaction_type_label': type_labels.get(tx_type, tx_type),
            'party_name': party_name,
            'quantity': qty,
            'unit': product.unit,
            'rate': unit_price,
            'extra_per_unit': round(extra_per_unit, 2),
            'discount_per_unit': round(discount_per_unit, 2),
            'landed_cost': round(landed_cost_val, 2),
            'stock_before': round(stock_before, 2),
            'stock_after': round(running_stock, 2),
            'cost_before': round(cost_before, 2),
            'cost_after': round(running_purchase_price, 2),
            'cost_change': round(running_purchase_price - cost_before, 2),
            'formula': formula
        })

    has_recalculations = any(l.get('is_edited', False) for l in logs)
    latest_recalc_date = max([l.get('edited_at', '') for l in logs if l.get('is_edited', False)], default="")

    return {
        'product_id': product.id,
        'product_name': product.name,
        'unit': product.unit,
        'wac_enabled': wac_enabled,
        'current_stock': float(product.stock),
        'current_purchase_price': float(product.purchase_price),
        'has_recalculations': has_recalculations,
        'latest_recalculation_date': latest_recalc_date,
        'logs': logs[::-1]  # Latest first
    }
