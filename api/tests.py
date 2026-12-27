from decimal import Decimal
import json
from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from .models import (
    TenantShop,
    ShopSettings,
    UserProfile,
    Product,
    Transaction,
    TransactionItem,
    Bank,
)
from .serializers import TransactionSerializer, ProductSerializer
from .services import recalculate_product_stock_and_cost, generate_product_cost_log


class WeightedAverageCostAndAccountingTests(TestCase):
    def setUp(self):
        self.shop = TenantShop.objects.create(
            name='Test Hardware Shop',
            plan_type='lifetime',
            is_active=True,
        )
        self.settings = ShopSettings.objects.create(
            shop=self.shop,
            business_name='Test Hardware Shop',
            weighted_average_cost_enabled=True,
        )
        # Provide initial bank/cash liquidity so active purchase balance validation passes
        Bank.objects.create(
            shop=self.shop,
            name='City Bank',
            balance=Decimal('10000000.00'),
        )
        Transaction.objects.create(
            shop=self.shop,
            transaction_type='loan_in',
            status='completed',
            total_amount=Decimal('10000000.00'),
            paid_amount=Decimal('10000000.00'),
            payment_method='cash',
        )

        self.admin_user = User.objects.create_user(
            username='shop_admin',
            email='admin@example.com',
            password='password123',
        )
        admin_profile = UserProfile.objects.get(user=self.admin_user)
        admin_profile.shop = self.shop
        admin_profile.role = 'admin'
        admin_profile.save()
        self.admin_user.refresh_from_db()

        self.manager_user = User.objects.create_user(
            username='shop_manager',
            email='manager@example.com',
            password='password123',
        )
        mgr_profile = UserProfile.objects.get(user=self.manager_user)
        mgr_profile.shop = self.shop
        mgr_profile.role = 'manager'
        mgr_profile.save()
        self.manager_user.refresh_from_db()

    def test_opening_stock_never_drifts_on_repeated_sales(self):
        """Bug 1.1: Selling from a product with opening_stock must never drift WAC."""
        cement = Product.objects.create(
            shop=self.shop,
            name='Holcim Strong Structure',
            category_name='সিমেন্ট',
            unit='বস্তা',
            opening_stock=Decimal('100.00'),
            stock=Decimal('100.00'),
            purchase_price=Decimal('500.00'),
            sell_price=Decimal('540.00'),
        )
        self.assertEqual(cement.opening_purchase_price, Decimal('500.00'))

        # Purchase 100 bags @ 520 -> WAC should be 510.00
        tx_p = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'purchase',
            'status': 'completed',
            'subtotal': '52000.00',
            'total_amount': '52000.00',
            'paid_amount': '0.00',
            'due_amount': '52000.00',
            'payment_method': 'cash',
            'items': [{
                'product': cement.id,
                'product_name': cement.name,
                'quantity': '100.00',
                'price': '520.00',
                'unit': 'বস্তা',
                'total': '52000.00',
            }],
        }).validate_and_create if False else None

        s_p = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'purchase',
            'status': 'completed',
            'subtotal': '52000.00',
            'total_amount': '52000.00',
            'paid_amount': '0.00',
            'due_amount': '52000.00',
            'payment_method': 'cash',
            'items': [{
                'product': cement.id,
                'product_name': cement.name,
                'quantity': '100.00',
                'price': '520.00',
                'unit': 'বস্তা',
                'total': '52000.00',
            }],
        })
        self.assertTrue(s_p.is_valid(), s_p.errors)
        s_p.save()

        cement.refresh_from_db()
        self.assertEqual(cement.stock, Decimal('200.00'))
        self.assertEqual(cement.purchase_price, Decimal('510.00'))

        # Multiple subsequent sales MUST keep purchase_price strictly at 510.00
        for sale_qty in ['10.00', '25.00', '15.00']:
            qty_dec = Decimal(sale_qty)
            tot_dec = qty_dec * Decimal('540.00')
            s_sale = TransactionSerializer(data={
                'shop': self.shop.id,
                'transaction_type': 'sale',
                'status': 'completed',
                'subtotal': str(tot_dec),
                'total_amount': str(tot_dec),
                'paid_amount': str(tot_dec),
                'due_amount': '0.00',
                'payment_method': 'cash',
                'items': [{
                    'product': cement.id,
                    'product_name': cement.name,
                    'quantity': sale_qty,
                    'price': '540.00',
                    'unit': 'বস্তা',
                    'total': str(tot_dec),
                }],
            })
            self.assertTrue(s_sale.is_valid(), s_sale.errors)
            sale_tx = s_sale.save()
            cement.refresh_from_db()
            self.assertEqual(cement.purchase_price, Decimal('510.00'))
            self.assertAlmostEqual(TransactionSerializer(sale_tx).data['profit'], float(qty_dec * Decimal('30.00')))

        self.assertEqual(cement.stock, Decimal('150.00'))

    def test_historical_sale_profit_snapshot_preserved_in_manual_mode(self):
        """Bug 1.4: Manual purchase_price edits must not alter past sales' COGS/profit."""
        self.settings.weighted_average_cost_enabled = False
        self.settings.save()

        prod = Product.objects.create(
            shop=self.shop,
            name='King Brand Cement',
            category_name='সিমেন্ট',
            unit='বস্তা',
            opening_stock=Decimal('100.00'),
            stock=Decimal('100.00'),
            purchase_price=Decimal('500.00'),
            sell_price=Decimal('530.00'),
        )

        # Sale #1 when manual cost is 500 -> profit should be (530 - 500) * 10 = 300
        s1 = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'sale',
            'status': 'completed',
            'subtotal': '5300.00',
            'total_amount': '5300.00',
            'paid_amount': '5300.00',
            'due_amount': '0.00',
            'payment_method': 'cash',
            'items': [{
                'product': prod.id,
                'product_name': prod.name,
                'quantity': '10.00',
                'price': '530.00',
                'unit': 'বস্তা',
                'total': '5300.00',
            }],
        })
        self.assertTrue(s1.is_valid(), s1.errors)
        sale1 = s1.save()

        # Admin manually changes purchase_price to 550
        prod.purchase_price = Decimal('550.00')
        prod.save(update_fields=['purchase_price'])

        # Sale #2 at 580 -> profit should be (580 - 550) * 10 = 300
        s2 = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'sale',
            'status': 'completed',
            'subtotal': '5800.00',
            'total_amount': '5800.00',
            'paid_amount': '5800.00',
            'due_amount': '0.00',
            'payment_method': 'cash',
            'items': [{
                'product': prod.id,
                'product_name': prod.name,
                'quantity': '10.00',
                'price': '580.00',
                'unit': 'বস্তা',
                'total': '5800.00',
            }],
        })
        self.assertTrue(s2.is_valid(), s2.errors)
        sale2 = s2.save()

        # Verify Sale #1 STILL shows cost 5000 & profit +300 (NOT -200 loss!)
        sale1.refresh_from_db()
        sale1_data = TransactionSerializer(sale1).data
        sale2_data = TransactionSerializer(sale2).data
        self.assertEqual(sale1_data['cost_amount'], 5000.0)
        self.assertEqual(sale1_data['profit'], 300.0)
        self.assertEqual(sale2_data['cost_amount'], 5500.0)
        self.assertEqual(sale2_data['profit'], 300.0)

    def test_commission_deduction_and_purchase_return_wac(self):
        """Bug 2.1 & 2.3: Commission deduction reduces WAC, and purchase_return reverses inflated WAC."""
        prod = Product.objects.create(
            shop=self.shop,
            name='Supercrete Cement',
            category_name='সিমেন্ট',
            unit='বস্তা',
            opening_stock=Decimal('0.00'),
            stock=Decimal('0.00'),
            purchase_price=Decimal('0.00'),
            sell_price=Decimal('560.00'),
        )

        # 100 bags @ 500, commission deducted = 500 (5/bag), shipping = 1000 (10/bag) -> landed = 505.00
        notes = json.dumps({'isLandedCostAuto': True, 'shippingCost': 1000, 'laborCost': 0})
        p1 = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'purchase',
            'status': 'completed',
            'subtotal': '50000.00',
            'discount': '500.00',
            'total_amount': '50500.00',
            'paid_amount': '0.00',
            'due_amount': '49500.00',
            'payment_method': 'cash',
            'notes': notes,
            'items': [{
                'product': prod.id,
                'product_name': prod.name,
                'quantity': '100.00',
                'price': '500.00',
                'unit': 'বস্তা',
                'total': '50000.00',
            }],
        })
        self.assertTrue(p1.is_valid(), p1.errors)
        p1.save()
        prod.refresh_from_db()
        self.assertEqual(prod.purchase_price, Decimal('505.00'))

        # Second purchase: 100 bags @ 605 (no extra) -> WAC = (100*505 + 100*605)/200 = 555.00
        p2 = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'purchase',
            'status': 'completed',
            'subtotal': '60500.00',
            'total_amount': '60500.00',
            'paid_amount': '0.00',
            'due_amount': '60500.00',
            'payment_method': 'cash',
            'items': [{
                'product': prod.id,
                'product_name': prod.name,
                'quantity': '100.00',
                'price': '605.00',
                'unit': 'বস্তা',
                'total': '60500.00',
            }],
        })
        self.assertTrue(p2.is_valid(), p2.errors)
        p2.save()
        prod.refresh_from_db()
        self.assertEqual(prod.purchase_price, Decimal('555.00'))

        # Return the 100 expensive bags @ 605 -> WAC should revert back to 505.00!
        pr = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'purchase_return',
            'status': 'completed',
            'subtotal': '60500.00',
            'total_amount': '60500.00',
            'paid_amount': '0.00',
            'due_amount': '0.00',
            'payment_method': 'cash',
            'items': [{
                'product': prod.id,
                'product_name': prod.name,
                'quantity': '100.00',
                'price': '605.00',
                'unit': 'বস্তা',
                'total': '60500.00',
            }],
        })
        self.assertTrue(pr.is_valid(), pr.errors)
        pr.save()
        prod.refresh_from_db()
        self.assertEqual(prod.stock, Decimal('100.00'))
        self.assertEqual(prod.purchase_price, Decimal('505.00'))

    def test_mixed_unit_purchase_allocates_extra_cost_by_value(self):
        """Bug 2.2: Mixing 1000 kg rod + 50 bags cement must allocate freight proportionally by value."""
        rod = Product.objects.create(
            shop=self.shop, name='BSRM 10mm', category_name='রড', unit='কেজি',
            opening_stock=Decimal('0.00'), stock=Decimal('0.00'), purchase_price=Decimal('0.00'),
        )
        cem = Product.objects.create(
            shop=self.shop, name='Aman Cement', category_name='সিমেন্ট', unit='বস্তা',
            opening_stock=Decimal('0.00'), stock=Decimal('0.00'), purchase_price=Decimal('0.00'),
        )
        # Rod: 1000 kg @ 100 = 100,000; Cement: 50 bags @ 500 = 25,000; Subtotal = 125,000
        # Extra shipping = 2,500 (2% of value) -> Rod landed = 102.00/kg, Cement landed = 510.00/bag
        notes = json.dumps({'isLandedCostAuto': True, 'shippingCost': 2500, 'laborCost': 0})
        s = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'purchase',
            'status': 'completed',
            'subtotal': '125000.00',
            'total_amount': '127500.00',
            'paid_amount': '0.00',
            'due_amount': '125000.00',
            'payment_method': 'cash',
            'notes': notes,
            'items': [
                {'product': rod.id, 'product_name': rod.name, 'quantity': '1000.00', 'price': '100.00', 'unit': 'কেজি', 'total': '100000.00'},
                {'product': cem.id, 'product_name': cem.name, 'quantity': '50.00', 'price': '500.00', 'unit': 'বস্তা', 'total': '25000.00'},
            ],
        })
        self.assertTrue(s.is_valid(), s.errors)
        s.save()
        rod.refresh_from_db()
        cem.refresh_from_db()
        self.assertEqual(rod.purchase_price, Decimal('102.00'))
        self.assertEqual(cem.purchase_price, Decimal('510.00'))

    def test_wac_toggle_sync_and_settings_permissions_and_cost_log(self):
        """Bug 1.3, 2.4 & 2.5: Toggling WAC ON syncs products, manager blocked from PATCH settings, OPENING-STOCK log keys valid."""
        prod = Product.objects.create(
            shop=self.shop,
            name='SCRM 12mm',
            category_name='রড',
            unit='কেজি',
            opening_stock=Decimal('100.00'),
            stock=Decimal('100.00'),
            purchase_price=Decimal('90.00'),
        )
        # Turn WAC OFF and add purchase @ 100
        self.settings.weighted_average_cost_enabled = False
        self.settings.save()

        p = TransactionSerializer(data={
            'shop': self.shop.id,
            'transaction_type': 'purchase',
            'status': 'completed',
            'subtotal': '10000.00',
            'total_amount': '10000.00',
            'paid_amount': '0.00',
            'due_amount': '10000.00',
            'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '100.00', 'price': '100.00', 'unit': 'কেজি', 'total': '10000.00'}],
        })
        self.assertTrue(p.is_valid(), p.errors)
        p.save()
        prod.refresh_from_db()
        # Because WAC is OFF, purchase_price remained 90.00
        self.assertEqual(prod.purchase_price, Decimal('90.00'))

        # Manager CANNOT toggle settings via API
        mgr_client = APIClient()
        mgr_client.force_authenticate(user=self.manager_user)
        res_get = mgr_client.get(f'/api/settings/{self.settings.id}/')
        self.assertEqual(res_get.status_code, 200)
        res_patch_mgr = mgr_client.patch(f'/api/settings/{self.settings.id}/', {'weighted_average_cost_enabled': True}, format='json')
        self.assertEqual(res_patch_mgr.status_code, 403)

        # Admin CAN toggle WAC ON, and it immediately recalculates prod.purchase_price to 95.00!
        adm_client = APIClient()
        adm_client.force_authenticate(user=self.admin_user)
        res_patch_adm = adm_client.patch(f'/api/settings/{self.settings.id}/', {'weighted_average_cost_enabled': True}, format='json')
        self.assertEqual(res_patch_adm.status_code, 200)
        prod.refresh_from_db()
        self.assertEqual(prod.purchase_price, Decimal('95.00'))

        # Check OPENING-STOCK log structure
        log_data = generate_product_cost_log(prod)
        opening_entry = log_data['logs'][-1]
        self.assertEqual(opening_entry['invoice_no'], 'OPENING-STOCK')
        self.assertEqual(opening_entry['transaction_type'], 'opening_stock')
        self.assertEqual(opening_entry['transaction_type_label'], 'প্রারম্ভিক মজুদ (Opening Stock)')
        self.assertEqual(opening_entry['landed_cost'], 90.0)
        self.assertEqual(opening_entry['cost_change'], 0.0)

    def test_product_wac_guard_and_bulk_import_stock_persistence(self):
        """ProductSerializer protects WAC when purchases exist, and bulk_import persists opening_stock across sales."""
        adm_client = APIClient()
        adm_client.force_authenticate(user=self.admin_user)

        # 1. Pre-create product with 0 stock, then update via bulk-import to stock=200, purchase_price=480
        prod = Product.objects.create(
            shop=self.shop, name='Fresh Cement', category_name='সিমেন্ট', unit='বস্তা',
            opening_stock=Decimal('0.00'), stock=Decimal('0.00'), purchase_price=Decimal('0.00'), sell_price=Decimal('520.00'),
        )
        res_imp = adm_client.post('/api/products/bulk-import/', {
            'products': [{'name': 'Fresh Cement', 'category_name': 'সিমেন্ট', 'unit': 'বস্তা', 'stock': 200, 'purchase_price': 480, 'sell_price': 520}],
        }, format='json')
        self.assertEqual(res_imp.status_code, 200)
        prod.refresh_from_db()
        self.assertEqual(prod.stock, Decimal('200.00'))
        self.assertEqual(prod.opening_stock, Decimal('200.00'))
        self.assertEqual(prod.opening_purchase_price, Decimal('480.00'))

        # Sale of 20 bags must leave 180 bags (NOT wipe out imported stock to 0!)
        s_sale = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'sale', 'status': 'completed',
            'subtotal': '10400.00', 'total_amount': '10400.00', 'paid_amount': '10400.00', 'due_amount': '0.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '20.00', 'price': '520.00', 'unit': 'বস্তা', 'total': '10400.00'}],
        })
        self.assertTrue(s_sale.is_valid(), s_sale.errors)
        s_sale.save()
        prod.refresh_from_db()
        self.assertEqual(prod.stock, Decimal('180.00'))
        self.assertEqual(prod.purchase_price, Decimal('480.00'))

        # Add a purchase of 180 bags @ 500 -> stock=360, WAC = (200*480 + 180*500)... wait: running_stock at purchase is 180!
        # (180*480 + 180*500)/360 = 490.00
        s_pur = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'purchase', 'status': 'completed',
            'subtotal': '90000.00', 'total_amount': '90000.00', 'paid_amount': '0.00', 'due_amount': '90000.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '180.00', 'price': '500.00', 'unit': 'বস্তা', 'total': '90000.00'}],
        })
        self.assertTrue(s_pur.is_valid(), s_pur.errors)
        s_pur.save()
        prod.refresh_from_db()
        self.assertEqual(prod.purchase_price, Decimal('490.00'))

        # While WAC is ON and active purchases exist, PATCH purchase_price must NOT overwrite 490.00
        res_patch = adm_client.patch(f'/api/products/{prod.id}/', {'purchase_price': '999.00', 'sell_price': '535.00'}, format='json')
        self.assertEqual(res_patch.status_code, 200)
        prod.refresh_from_db()
        self.assertEqual(prod.purchase_price, Decimal('490.00'))
        self.assertEqual(prod.sell_price, Decimal('535.00'))

    def test_pending_sale_approved_after_later_purchase_conserves_stock_and_cogs(self):
        """Approving two earlier-timestamped pending sales after a stock-in purchase must deduct exact net stock (10, not 30!)."""
        prod = Product.objects.create(
            shop=self.shop, name='Crown Cement', category_name='সিমেন্ট', unit='বস্তা',
            opening_stock=Decimal('20.00'), stock=Decimal('20.00'), purchase_price=Decimal('500.00'), sell_price=Decimal('550.00'),
        )
        # 1. Two pending sales of 20 bags each created while current stock is 20 (before stock deduction)
        s_pend1 = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'sale', 'status': 'pending',
            'subtotal': '11000.00', 'total_amount': '11000.00', 'paid_amount': '0.00', 'due_amount': '11000.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '20.00', 'price': '550.00', 'unit': 'বস্তা', 'total': '11000.00'}],
        })
        self.assertTrue(s_pend1.is_valid(), s_pend1.errors)
        pending_sale1 = s_pend1.save()

        s_pend2 = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'sale', 'status': 'pending',
            'subtotal': '11000.00', 'total_amount': '11000.00', 'paid_amount': '0.00', 'due_amount': '11000.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '20.00', 'price': '550.00', 'unit': 'বস্তা', 'total': '11000.00'}],
        })
        self.assertTrue(s_pend2.is_valid(), s_pend2.errors)
        pending_sale2 = s_pend2.save()

        # 2. Purchase of 30 bags @ 520 arrives and is completed -> total available becomes 50 bags
        s_pur = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'purchase', 'status': 'completed',
            'subtotal': '15600.00', 'total_amount': '15600.00', 'paid_amount': '0.00', 'due_amount': '15600.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '30.00', 'price': '520.00', 'unit': 'বস্তা', 'total': '15600.00'}],
        })
        self.assertTrue(s_pur.is_valid(), s_pur.errors)
        s_pur.save()
        prod.refresh_from_db()
        self.assertEqual(prod.stock, Decimal('50.00'))

        # 3. Approve both earlier pending sales -> 20 - 20 - 20 + 30 MUST equal 10.00 bags (NOT 30.00!)
        s_app1 = TransactionSerializer(pending_sale1, data={'status': 'approved'}, partial=True)
        self.assertTrue(s_app1.is_valid(), s_app1.errors)
        s_app1.save()

        s_app2 = TransactionSerializer(pending_sale2, data={'status': 'approved'}, partial=True)
        self.assertTrue(s_app2.is_valid(), s_app2.errors)
        s_app2.save()

        prod.refresh_from_db()
        self.assertEqual(prod.stock, Decimal('10.00'))

    def test_manual_mode_zero_cost_product_initializes_on_first_purchase(self):
        """In manual cost mode (WAC OFF), a 0-cost product gets initialized from its first purchase to prevent 100% fake profit."""
        self.settings.weighted_average_cost_enabled = False
        self.settings.save()

        prod = Product.objects.create(
            shop=self.shop, name='Akij Cement', category_name='সিমেন্ট', unit='বস্তা',
            opening_stock=Decimal('0.00'), stock=Decimal('0.00'), purchase_price=Decimal('0.00'), sell_price=Decimal('540.00'),
        )
        s_pur = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'purchase', 'status': 'completed',
            'subtotal': '51000.00', 'total_amount': '51000.00', 'paid_amount': '0.00', 'due_amount': '51000.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '100.00', 'price': '510.00', 'unit': 'বস্তা', 'total': '51000.00'}],
        })
        self.assertTrue(s_pur.is_valid(), s_pur.errors)
        s_pur.save()
        prod.refresh_from_db()
        self.assertEqual(prod.purchase_price, Decimal('510.00'))

        # Subsequent purchase @ 530 while WAC is OFF must NOT overwrite manual price 510.00
        s_pur2 = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'purchase', 'status': 'completed',
            'subtotal': '53000.00', 'total_amount': '53000.00', 'paid_amount': '0.00', 'due_amount': '53000.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '100.00', 'price': '530.00', 'unit': 'বস্তা', 'total': '53000.00'}],
        })
        self.assertTrue(s_pur2.is_valid(), s_pur2.errors)
        s_pur2.save()
        prod.refresh_from_db()
        self.assertEqual(prod.purchase_price, Decimal('510.00'))
        self.assertEqual(prod.stock, Decimal('200.00'))

    def test_per_invoice_historical_mode_preserved_across_on_off_on_toggles(self):
        """ON-period invoices stay ON, and OFF-period invoices (manual sale profit & non-landed purchase freight) stay OFF even after toggling WAC ON again."""
        prod = Product.objects.create(
            shop=self.shop, name='Premier Cement', category_name='সিমেন্ট', unit='বস্তা',
            opening_stock=Decimal('0.00'), stock=Decimal('0.00'), purchase_price=Decimal('0.00'), sell_price=Decimal('560.00'),
        )

        # Phase 1 (WAC ON): Purchase 100 @ 500 + 1000 freight -> landed WAC = 510, Sale #1 of 10 @ 560 -> profit = 500
        p_on = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'purchase', 'status': 'completed',
            'subtotal': '50000.00', 'total_amount': '51000.00', 'paid_amount': '0.00', 'due_amount': '50000.00', 'payment_method': 'cash',
            'notes': json.dumps({'isLandedCostAuto': True, 'shippingCost': 1000, 'laborCost': 0}),
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '100.00', 'price': '500.00', 'unit': 'বস্তা', 'total': '50000.00'}],
        })
        self.assertTrue(p_on.is_valid(), p_on.errors)
        tx_p_on = p_on.save()
        meta_p_on = json.loads(tx_p_on.notes.split('\n')[0])
        self.assertTrue(meta_p_on['wacApplied'])
        self.assertTrue(meta_p_on['isLandedCostAuto'])

        s_on = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'sale', 'status': 'completed',
            'subtotal': '5600.00', 'total_amount': '5600.00', 'paid_amount': '5600.00', 'due_amount': '0.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '10.00', 'price': '560.00', 'unit': 'বস্তা', 'total': '5600.00'}],
        })
        self.assertTrue(s_on.is_valid(), s_on.errors)
        sale_on = s_on.save()
        self.assertEqual(TransactionSerializer(sale_on).data['profit'], 500.0)

        # Phase 2 (WAC OFF): Toggle WAC OFF, set manual price 525, Purchase 100 @ 540 + 2000 freight, Sale #2 of 10 @ 560 -> profit = (560-525)*10 = 350
        self.settings.weighted_average_cost_enabled = False
        self.settings.save()
        prod.refresh_from_db()
        prod.purchase_price = Decimal('525.00')
        prod.save(update_fields=['purchase_price'])

        p_off = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'purchase', 'status': 'completed',
            'subtotal': '54000.00', 'total_amount': '56000.00', 'paid_amount': '0.00', 'due_amount': '54000.00', 'payment_method': 'cash',
            'notes': json.dumps({'isLandedCostAuto': True, 'shippingCost': 2000, 'laborCost': 0}),
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '100.00', 'price': '540.00', 'unit': 'বস্তা', 'total': '54000.00'}],
        })
        self.assertTrue(p_off.is_valid(), p_off.errors)
        tx_p_off = p_off.save()
        meta_p_off = json.loads(tx_p_off.notes.split('\n')[0])
        # Backend must stamp wacApplied=False and force isLandedCostAuto=False on OFF-period purchase!
        self.assertFalse(meta_p_off['wacApplied'])
        self.assertFalse(meta_p_off['isLandedCostAuto'])

        s_off = TransactionSerializer(data={
            'shop': self.shop.id, 'transaction_type': 'sale', 'status': 'completed',
            'subtotal': '5600.00', 'total_amount': '5600.00', 'paid_amount': '5600.00', 'due_amount': '0.00', 'payment_method': 'cash',
            'items': [{'product': prod.id, 'product_name': prod.name, 'quantity': '10.00', 'price': '560.00', 'unit': 'বস্তা', 'total': '5600.00'}],
        })
        self.assertTrue(s_off.is_valid(), s_off.errors)
        sale_off = s_off.save()
        self.assertEqual(TransactionSerializer(sale_off).data['profit'], 350.0)

        # Phase 3 (Toggle WAC back ON via API!):
        adm_client = APIClient()
        adm_client.force_authenticate(user=self.admin_user)
        res = adm_client.patch(f'/api/settings/{self.settings.id}/', {'weighted_average_cost_enabled': True}, format='json')
        self.assertEqual(res.status_code, 200)

        # Verify:
        # 1) Sale #1 (WAC ON period) STILL reports profit = 500.0
        # 2) Sale #2 (WAC OFF period) STILL reports its manual-mode profit = 350.0 (NOT overwritten!)
        # 3) OFF-period purchase freight (2000) was NOT added into current WAC: (90*510 + 100*540)/190 = 99900/190 = 525.79
        sale_on.refresh_from_db()
        sale_off.refresh_from_db()
        prod.refresh_from_db()
        self.assertEqual(TransactionSerializer(sale_on).data['profit'], 500.0)
        self.assertEqual(TransactionSerializer(sale_off).data['profit'], 350.0)
        self.assertEqual(prod.purchase_price, Decimal('525.79'))


class DualLanguageApiTests(TestCase):
    def setUp(self):
        self.shop = TenantShop.objects.create(
            name='Dual Lang Hardware',
            plan_type='lifetime',
            is_active=True,
        )
        self.settings = ShopSettings.objects.create(
            shop=self.shop,
            business_name='Dual Lang Hardware',
            default_language='bn',
            print_language='bn',
        )
        self.admin_user = User.objects.create_user(
            username='i18n_admin',
            email='i18n_admin@example.com',
            password='password123',
        )
        admin_profile = UserProfile.objects.get(user=self.admin_user)
        admin_profile.shop = self.shop
        admin_profile.role = 'admin'
        admin_profile.save()
        self.admin_user.refresh_from_db()

        self.manager_user = User.objects.create_user(
            username='i18n_manager',
            email='i18n_manager@example.com',
            password='password123',
        )
        mgr_profile = UserProfile.objects.get(user=self.manager_user)
        mgr_profile.shop = self.shop
        mgr_profile.role = 'manager'
        mgr_profile.save()
        self.manager_user.refresh_from_db()

    def test_login_and_me_respect_accept_language(self):
        client = APIClient()
        res_en = client.post(
            '/api/auth/login/',
            {'email': 'i18n_admin@example.com', 'password': 'wrongpassword'},
            format='json',
            HTTP_ACCEPT_LANGUAGE='en',
        )
        self.assertEqual(res_en.status_code, 401)
        self.assertIn('Incorrect password', res_en.data['detail'])

        res_bn = client.post(
            '/api/auth/login/',
            {'email': 'i18n_admin@example.com', 'password': 'wrongpassword'},
            format='json',
            HTTP_ACCEPT_LANGUAGE='bn',
        )
        self.assertEqual(res_bn.status_code, 401)
        self.assertIn('পাসওয়ার্ড ভুল', res_bn.data['detail'])

        client.force_authenticate(user=self.admin_user)
        me_en = client.get('/api/auth/me/', HTTP_ACCEPT_LANGUAGE='en')
        self.assertEqual(me_en.status_code, 200)
        self.assertIn('Admin', me_en.data['role_badge'])

        me_bn = client.get('/api/auth/me/', HTTP_ACCEPT_LANGUAGE='bn')
        self.assertEqual(me_bn.status_code, 200)
        self.assertIn('অ্যাডমিন', me_bn.data['role_badge'])

    def test_permission_denied_and_stock_validation_respect_accept_language(self):
        mgr_client = APIClient()
        mgr_client.force_authenticate(user=self.manager_user)

        res_en = mgr_client.patch(
            f'/api/settings/{self.settings.id}/',
            {'business_name': 'Blocked'},
            format='json',
            HTTP_ACCEPT_LANGUAGE='en',
        )
        self.assertEqual(res_en.status_code, 403)
        self.assertIn('modify shop settings', res_en.data['detail'].lower())

        res_bn = mgr_client.patch(
            f'/api/settings/{self.settings.id}/',
            {'business_name': 'Blocked'},
            format='json',
            HTTP_ACCEPT_LANGUAGE='bn',
        )
        self.assertEqual(res_bn.status_code, 403)
        self.assertIn('সেটিংস পরিবর্তন', res_bn.data['detail'])

        prod = Product.objects.create(
            shop=self.shop,
            name='BSRM 16mm',
            category_name='রড',
            unit='কেজি',
            opening_stock=Decimal('5.00'),
            stock=Decimal('5.00'),
            purchase_price=Decimal('90.00'),
            sell_price=Decimal('100.00'),
        )
        adm_client = APIClient()
        adm_client.force_authenticate(user=self.admin_user)
        tx_payload = {
            'shop': self.shop.id,
            'transaction_type': 'sale',
            'status': 'completed',
            'subtotal': '1000.00',
            'total_amount': '1000.00',
            'paid_amount': '1000.00',
            'due_amount': '0.00',
            'payment_method': 'cash',
            'items': [{
                'product': prod.id,
                'product_name': prod.name,
                'quantity': '10.00',
                'price': '100.00',
                'unit': 'কেজি',
                'total': '1000.00',
            }],
        }
        sale_en = adm_client.post('/api/transactions/', tx_payload, format='json', HTTP_ACCEPT_LANGUAGE='en')
        self.assertEqual(sale_en.status_code, 400)
        self.assertIn('Insufficient stock', str(sale_en.data))

        sale_bn = adm_client.post('/api/transactions/', tx_payload, format='json', HTTP_ACCEPT_LANGUAGE='bn')
        self.assertEqual(sale_bn.status_code, 400)
        self.assertIn('স্টকে পর্যাপ্ত পণ্য নেই', str(sale_bn.data))

    def test_cost_log_and_sms_support_dual_language(self):
        from .sms_utils import format_invoice_sms

        prod = Product.objects.create(
            shop=self.shop,
            name='AKS 12mm',
            category_name='রড',
            unit='কেজি',
            opening_stock=Decimal('50.00'),
            stock=Decimal('50.00'),
            purchase_price=Decimal('92.00'),
            sell_price=Decimal('98.00'),
        )
        log_en = generate_product_cost_log(prod, lang='en')
        self.assertEqual(log_en['logs'][0]['transaction_type_label'], 'Opening Stock')
        self.assertIn('Opening Stock', log_en['logs'][0]['formula'])

        log_bn = generate_product_cost_log(prod, lang='bn')
        self.assertEqual(log_bn['logs'][0]['transaction_type_label'], 'প্রারম্ভিক মজুদ (Opening Stock)')

        tx = Transaction.objects.create(
            shop=self.shop,
            invoice_no='INV-I18N-1',
            party_name='Karim Builders',
            transaction_type='sale',
            status='completed',
            total_amount=Decimal('5000.00'),
            paid_amount=Decimal('3000.00'),
            due_amount=Decimal('2000.00'),
            payment_method='cash',
        )
        sms_en = format_invoice_sms(self.settings, tx, lang='en')
        self.assertIn('Invoice #INV-I18N-1', sms_en)
        self.assertIn('Thank you', sms_en)

        sms_bn = format_invoice_sms(self.settings, tx, lang='bn')
        self.assertIn('INV-I18N-1', sms_bn)
        self.assertIn('ধন্যবাদ', sms_bn)
