import ipaddress
import ipaddress
from rest_framework import viewsets, status, permissions
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.authtoken.models import Token
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.db.models import Sum, Count, F, Q, Case, When, Value, IntegerField
from django.db import transaction
from django.utils import timezone
from django.conf import settings
from django.core.mail import send_mail
from datetime import timedelta
from decimal import Decimal
import html
import logging
import re
import secrets
import threading

logger = logging.getLogger(__name__)

from .permissions import RoleBasedAccessPermission, IsAdminUserOnly, get_user_role
from .i18n import get_request_lang, msg, rmsg
from .models import (
    TenantShop,
    ShopSettings,
    Party,
    CustomerSite,
    Category,
    Product,
    Bank,
    Transaction,
    TransactionItem,
    ExpenseCategory,
    Expense,
    Hawlat,
    UserProfile,
    EmailOTP
)
from .serializers import (
    TenantShopSerializer,
    ShopSettingsSerializer,
    PartySerializer,
    CustomerSiteSerializer,
    CategorySerializer,
    ProductSerializer,
    BankSerializer,
    TransactionSerializer,
    ExpenseCategorySerializer,
    ExpenseSerializer,
    HawlatSerializer,
    UserSerializer,
    UserProfileSerializer
)

def get_request_shop(request):
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return None
    role = get_user_role(user)
    if role == 'developer':
        shop_id = None
        if hasattr(request, 'headers'):
            shop_id = request.headers.get('X-Shop-Id')
        if not shop_id and hasattr(request, 'query_params'):
            shop_id = request.query_params.get('shop_id')
        if shop_id:
            target = TenantShop.objects.filter(id=shop_id).first()
            if target:
                return target
        profile = getattr(user, 'profile', None)
        if profile and profile.shop_id:
            return profile.shop
        return None
    profile = getattr(user, 'profile', None)
    if profile and profile.shop_id:
        return profile.shop
    return None


class TenantScopedMixin:
    def get_queryset(self):
        qs = super().get_queryset()
        shop = get_request_shop(self.request)
        if shop is not None:
            return qs.filter(shop=shop)
        if get_user_role(getattr(self.request, 'user', None)) == 'developer':
            return qs
        return qs.none()

    def perform_create(self, serializer):
        shop = get_request_shop(self.request)
        serializer.save(shop=shop)


class ShopSettingsViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = ShopSettings.objects.all()
    serializer_class = ShopSettingsSerializer
    permission_classes = [RoleBasedAccessPermission]
    is_settings_view = True

    def get_queryset(self):
        shop = get_request_shop(self.request)
        if shop is not None:
            if not ShopSettings.objects.filter(shop=shop).exists():
                ShopSettings.objects.create(shop=shop, business_name=shop.name)
            return ShopSettings.objects.filter(shop=shop)
        if not ShopSettings.objects.exists():
            ShopSettings.objects.create()
        return ShopSettings.objects.all()

    def perform_update(self, serializer):
        from .services import recalculate_all_shop_products_wac
        prev_wac = bool(serializer.instance.weighted_average_cost_enabled) if serializer.instance else True
        instance = serializer.save()
        # If Weighted Average Cost was just toggled ON, immediately sync all products' WAC
        if not prev_wac and instance.weighted_average_cost_enabled:
            recalculate_all_shop_products_wac(shop=instance.shop)

    @action(detail=False, methods=['post'], url_path='test-sms')
    def test_sms(self, request):
        from .sms_utils import send_sms_via_gateway
        lang = get_request_lang(request)
        role = get_user_role(request.user)
        if role not in ['admin', 'developer']:
            return Response(
                {'detail': msg(lang, 'শুধুমাত্র অ্যাডমিন বা ডেভেলপার টেস্ট SMS পাঠাতে পারবেন।', 'Only Admin or Developer can send a test SMS.')},
                status=status.HTTP_403_FORBIDDEN,
            )

        phone = (request.data.get('phone') or '').strip()
        default_msg = msg(lang, 'HTS GHOR ERP থেকে টেস্ট SMS সফলভাবে পাঠানো হয়েছে।', 'Test SMS sent successfully from HTS GHOR ERP.')
        message = (request.data.get('message') or default_msg).strip()
        shop = get_request_shop(request)
        settings_obj = (
            ShopSettings.objects.filter(shop=shop).first()
            if shop is not None
            else ShopSettings.objects.first()
        ) or ShopSettings.objects.create(shop=shop)
        ok, info = send_sms_via_gateway(settings_obj, phone, message, lang=lang)
        if ok:
            return Response({'success': True, 'detail': msg(lang, 'টেস্ট SMS পাঠানো হয়েছে।', 'Test SMS sent successfully.'), 'gateway_response': info})
        return Response({'success': False, 'detail': info}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'], url_path='test-email')
    def test_email(self, request):
        from .invoice_email_utils import send_test_invoice_email
        lang = get_request_lang(request)
        role = get_user_role(request.user)
        if role not in ['admin', 'developer']:
            return Response(
                {'detail': msg(lang, 'শুধুমাত্র অ্যাডমিন বা ডেভেলপার টেস্ট ইমেইল পাঠাতে পারবেন।', 'Only Admin or Developer can send a test email.')},
                status=status.HTTP_403_FORBIDDEN,
            )

        to_email = (request.data.get('email') or '').strip()
        shop = get_request_shop(request)
        settings_obj = (
            ShopSettings.objects.filter(shop=shop).first()
            if shop is not None
            else ShopSettings.objects.first()
        ) or ShopSettings.objects.create(shop=shop)
        ok, info = send_test_invoice_email(settings_obj, to_email, lang=lang)
        if ok and info == 'console':
            return Response(
                {
                    'success': False,
                    'provider': 'console',
                    'detail': msg(
                        lang,
                        'সার্ভারে ইমেইল প্রোভাইডার সেট করা নেই! backend/.env ফাইলে BREVO_API_KEY অথবা Gmail SMTP (EMAIL_HOST_USER ও EMAIL_HOST_PASSWORD) যোগ করে সার্ভার রিস্টার্ট করুন।',
                        'No email provider is configured on the server! Add BREVO_API_KEY or Gmail SMTP (EMAIL_HOST_USER & EMAIL_HOST_PASSWORD) in backend/.env and restart the server.',
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if ok:
            return Response({'success': True, 'detail': msg(lang, 'টেস্ট ইনভয়েস ইমেইল পাঠানো হয়েছে।', 'Test invoice email sent successfully.'), 'provider': info})
        return Response({'success': False, 'detail': info}, status=status.HTTP_400_BAD_REQUEST)

class PartyViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = Party.objects.prefetch_related('sites').order_by('-created_at')
    serializer_class = PartySerializer
    permission_classes = [RoleBasedAccessPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        party_type = self.request.query_params.get('party_type')
        search = self.request.query_params.get('search')

        if party_type:
            if party_type == 'customer':
                qs = qs.filter(Q(party_type='customer') | Q(party_type='both'))
            elif party_type == 'supplier':
                qs = qs.filter(Q(party_type='supplier') | Q(party_type='both'))
            elif party_type == 'engineer':
                qs = qs.filter(party_type='engineer')
            elif party_type == 'partner':
                qs = qs.filter(party_type='partner')
        
        if search:
            qs = qs.filter(
                Q(name__icontains=search) |
                Q(phone__icontains=search) |
                Q(business_name__icontains=search)
            )

        return qs

    def perform_create(self, serializer):
        from .serializers import recalculate_party_balances
        shop = get_request_shop(self.request)
        instance = serializer.save(shop=shop)
        recalculate_party_balances(instance)
        _provision_party_portal_account(instance, force_reset=False)

    def perform_update(self, serializer):
        from .serializers import recalculate_party_balances
        prev_email = (serializer.instance.email or '').strip().lower() if serializer.instance else ''
        instance = serializer.save()
        recalculate_party_balances(instance)
        new_email = (instance.email or '').strip().lower()
        if new_email and new_email != prev_email:
            _provision_party_portal_account(instance, force_reset=False)

    @action(detail=True, methods=['post'], url_path='resend-portal-credentials')
    def resend_portal_credentials(self, request, pk=None):
        lang = get_request_lang(request)
        party = self.get_object()
        if party.party_type not in ('customer', 'both', 'engineer'):
            return Response(
                {'detail': msg(lang, 'শুধুমাত্র কাস্টমার বা ইঞ্জিনিয়ারের জন্য পোর্টাল অ্যাক্সেস পাঠানো যায়।', 'Portal access can only be sent for customers or engineers.')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        email = (party.email or '').strip()
        if not email or '@' not in email:
            return Response(
                {'detail': msg(lang, 'এই প্রোফাইলে বৈধ জিমেইল (Email) যুক্ত নেই। আগে প্রোফাইল এডিট করে জিমেইল যোগ করুন।', 'No valid email is linked to this profile. Please edit the profile and add an email first.')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        result = _provision_party_portal_account(party, force_reset=True, lang=lang)
        if not result.get('ok'):
            return Response({'detail': result.get('message', msg(lang, 'পোর্টাল পাসওয়ার্ড পাঠানো যায়নি।', 'Failed to send portal password.'))}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'detail': result.get('message', msg(lang, 'পোর্টাল লগইন তথ্য ইমেইলে পাঠানো হয়েছে।', 'Portal login credentials have been sent via email.')), 'email': email}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        parties_data = request.data.get('parties', [])
        if not isinstance(parties_data, list):
            return Response({'error': 'parties must be a list'}, status=status.HTTP_400_BAD_REQUEST)

        shop = get_request_shop(request)
        created_count = 0
        updated_count = 0
        errors = []

        with transaction.atomic():
            for idx, item in enumerate(parties_data):
                phone = str(item.get('phone', '')).strip()
                name = str(item.get('name', '')).strip()
                business_name = str(item.get('business_name', '')).strip()
                address = str(item.get('address', '')).strip()
                if not name:
                    errors.append(rmsg(request, f"রো #{idx + 1}: কাস্টমার/সাপ্লায়ারের নাম প্রদান করা আবশ্যক।", f"Row #{idx + 1}: Customer/Supplier name is required."))
                    continue
                if not phone:
                    phone = f"01000{idx+1:06d}"
                    party = Party.objects.filter(shop=shop, name=name, address=address).first() if address else None
                else:
                    party = Party.objects.filter(shop=shop, phone=phone).first()

                party_type = item.get('party_type', 'customer')
                if party_type not in ['customer', 'supplier', 'engineer', 'both']:
                    party_type = 'customer'


                try:
                    opening_balance = Decimal(str(item.get('opening_balance', 0) or 0))
                except Exception:
                    opening_balance = Decimal('0.00')

                try:
                    total_due = Decimal(str(item.get('total_due', opening_balance) or opening_balance))
                except Exception:
                    total_due = opening_balance

                from .serializers import recalculate_party_balances
                if party:
                    party.name = name
                    if business_name:
                        party.business_name = business_name
                    if address:
                        party.address = address
                    if 'opening_balance' in item:
                        party.opening_balance = opening_balance
                    if 'total_due' in item or 'opening_balance' in item:
                        party.total_due = total_due
                    party.save()
                    recalculate_party_balances(party)
                    updated_count += 1
                else:
                    new_p = Party.objects.create(
                        shop=shop,
                        name=name,
                        phone=phone,
                        party_type=party_type,
                        business_name=business_name,
                        address=address,
                        opening_balance=opening_balance,
                        total_due=total_due
                    )
                    recalculate_party_balances(new_p)
                    created_count += 1

        return Response({
            'success': True,
            'created_count': created_count,
            'updated_count': updated_count,
            'errors': errors
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-import-ledger')
    def bulk_import_ledger(self, request):
        """
        Bulk imports historical customer ledger entries from Excel / CSV.
        Guarantees ZERO adverse effects on live inventory stock, cash balances, or bank accounts.
        Just creates ledger transactions and items, and updates the customer's total_sales and total_due.
        """
        import json
        from datetime import datetime, date

        def parse_date(val):
            if not val:
                return timezone.now()
            if isinstance(val, (datetime, timezone.datetime)):
                return timezone.make_aware(val) if timezone.is_naive(val) else val
            if isinstance(val, date):
                return timezone.make_aware(datetime.combine(val, datetime.min.time()))
            try:
                fval = float(val)
                if 20000 < fval < 70000:
                    dt = datetime(1899, 12, 30) + timedelta(days=fval)
                    return timezone.make_aware(dt)
            except (ValueError, TypeError):
                pass
            val_str = str(val).strip()
            bn_to_en = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')
            val_str = val_str.translate(bn_to_en)
            for fmt in ['%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d', '%d.%m.%Y', '%Y-%m-%d %H:%M:%S', '%d-%m-%Y %H:%M:%S']:
                try:
                    raw_p = val_str.split('T')[0] if ('T' in val_str and fmt in ['%Y-%m-%d', '%d-%m-%Y']) else val_str
                    dt = datetime.strptime(raw_p, fmt)
                    return timezone.make_aware(dt)
                except Exception:
                    continue
            return timezone.now()

        entries_data = request.data.get('entries', [])
        default_party_id = request.data.get('party_id')
        clear_existing = request.data.get('clear_existing', False)
        group_by_date = request.data.get('group_by_date', True)  # Default True: combine same date items into one invoice

        if not isinstance(entries_data, list):
            return Response({'error': 'entries must be a list'}, status=status.HTTP_400_BAD_REQUEST)

        shop = get_request_shop(request)
        default_party = None
        if default_party_id:
            default_party = Party.objects.filter(shop=shop, id=default_party_id).first()

        created_transactions_count = 0
        affected_parties = set()
        errors = []

        with transaction.atomic():
            if clear_existing and default_party:
                Transaction.objects.filter(
                    Q(party=default_party) | Q(party_name__iexact=default_party.name),
                    Q(notes__icontains='isHistoricalLedger') | Q(invoice_no__icontains=f"-LEG-{default_party.id}-") | Q(invoice_no__icontains='-LEG-'),
                    shop=shop
                ).delete()

            if group_by_date:
                # Group sales entries by (party_key, date_key) so they become 1 invoice with multiple items
                # And process payments individually or grouped
                grouped_orders = {}
                direct_receipts = []

                for idx, item in enumerate(entries_data):
                    # 1. Resolve Party
                    party = None
                    p_id = item.get('party_id')
                    if p_id:
                        party = Party.objects.filter(shop=shop, id=p_id).first()
                    if not party and default_party:
                        party = default_party

                    p_phone = str(item.get('phone', '') or item.get('customer_phone', '')).strip()
                    p_name = str(item.get('name', '') or item.get('customer_name', '') or item.get('party_name', '')).strip()

                    if not party and p_phone:
                        party = Party.objects.filter(shop=shop, phone=p_phone).first()
                    if not party and p_name:
                        clean_p_name = p_name.strip()
                        party = Party.objects.filter(shop=shop, name__iexact=clean_p_name).first()
                        if not party:
                            party = Party.objects.filter(shop=shop, name__icontains=clean_p_name).first()

                    if not party:
                        if p_name:
                            party = Party.objects.create(
                                shop=shop,
                                name=p_name,
                                phone=p_phone or f"01000{Party.objects.count() + 1:06d}",
                                party_type='customer',
                                address=str(item.get('address', '')),
                                opening_balance=Decimal('0.00'),
                                total_due=Decimal('0.00'),
                                total_sales=Decimal('0.00')
                            )
                        else:
                            errors.append(rmsg(request, f"রো #{idx + 1}: কাস্টমার চিহ্নিত করা যায়নি।", f"Row #{idx + 1}: Could not identify customer."))
                            continue

                    affected_parties.add(party)

                    # Parse values
                    entry_date = parse_date(item.get('date') or item.get('created_at'))
                    d_str = entry_date.strftime('%Y%m%d')
                    desc = str(item.get('description') or item.get('particulars') or item.get('product_name') or '').strip()
                    note_text = str(item.get('note') or item.get('notes') or item.get('remarks') or '').strip()
                    inv_no = str(item.get('invoice_no') or item.get('voucher_no') or item.get('ref_no') or '').strip()

                    method = str(item.get('payment_method') or 'cash').strip().lower()
                    if 'bank' in method or 'ব্যাংক' in method:
                        method = 'bank'
                    elif 'cheque' in method or 'চেক' in method:
                        method = 'cheque'
                    elif 'bkash' in method or 'nagad' in method or 'মোবাইল' in method:
                        method = 'mobile_banking'
                    else:
                        method = 'cash'

                    try:
                        debit = Decimal(str(item.get('debit', 0) or item.get('bill_amount', 0) or item.get('sale_amount', 0) or 0))
                    except Exception:
                        debit = Decimal('0.00')

                    try:
                        credit = Decimal(str(item.get('credit', 0) or item.get('paid_amount', 0) or item.get('deposit_amount', 0) or 0))
                    except Exception:
                        credit = Decimal('0.00')

                    try:
                        qty = Decimal(str(item.get('quantity', 1) or 1))
                    except Exception:
                        qty = Decimal('1.00')

                    try:
                        rate = Decimal(str(item.get('rate', 0) or item.get('price', 0) or 0))
                    except Exception:
                        rate = Decimal('0.00')

                    unit = str(item.get('unit') or 'টি').strip()

                    # Opening Balance Check
                    is_opening = (
                        'opening' in desc.lower() or
                        'প্রারম্ভিক' in desc or
                        'পূর্বের জের' in desc or
                        'পূর্বের বকেয়া' in desc or
                        'পূর্বের বকেয়া' in desc or
                        item.get('type') == 'opening'
                    )
                    if is_opening:
                        op_amt = debit if debit > 0 else (credit if credit > 0 else Decimal('0.00'))
                        if op_amt > 0:
                            party.opening_balance = op_amt
                            party.save(update_fields=['opening_balance'])
                        continue

                    # If this row is a sale item (debit > 0)
                    if debit > 0:
                        group_key = f"{party.id}_{d_str}_{inv_no}"
                        if group_key not in grouped_orders:
                            grouped_orders[group_key] = {
                                'party': party,
                                'date': entry_date,
                                'd_str': d_str,
                                'inv_no': inv_no,
                                'method': method,
                                'total_debit': Decimal('0.00'),
                                'total_credit': Decimal('0.00'),
                                'items': [],
                                'notes': []
                            }
                        grouped_orders[group_key]['total_debit'] += debit
                        grouped_orders[group_key]['total_credit'] += credit
                        grouped_orders[group_key]['items'].append({
                            'desc': desc or 'পণ্য বিক্রয়',
                            'qty': qty if qty > 0 else Decimal('1.00'),
                            'rate': rate if rate > 0 else debit,
                            'unit': unit,
                            'total': debit
                        })
                        if note_text:
                            grouped_orders[group_key]['notes'].append(note_text)

                    # If this row is a payment in (credit > 0 without debit)
                    elif credit > 0:
                        direct_receipts.append({
                            'party': party,
                            'date': entry_date,
                            'd_str': d_str,
                            'inv_no': inv_no,
                            'method': method,
                            'amount': credit,
                            'desc': desc or 'নগদ জমা',
                            'note': note_text
                        })

                # Create Grouped Sale Invoices (1 invoice per date)
                for g_idx, (g_key, g_data) in enumerate(grouped_orders.items()):
                    party = g_data['party']
                    total_amount = g_data['total_debit']
                    paid_amount = g_data['total_credit']
                    due_amount = max(Decimal('0.00'), total_amount - paid_amount)
                    base_inv = g_data['inv_no'] or f"INV-LEG-{party.id}-{g_data['d_str']}"
                    unique_inv = base_inv
                    c = 1
                    while Transaction.objects.filter(invoice_no=unique_inv).exists():
                        unique_inv = f"{base_inv}-{c}"
                        c += 1

                    notes_meta = {
                        'isHistoricalLedger': True,
                        'userNote': " | ".join(g_data['notes']) if g_data['notes'] else 'পূর্বের খতিয়ান চালান'
                    }

                    tx = Transaction.objects.create(
                        shop=shop,
                        party=party,
                        party_name=party.name,
                        party_phone=party.phone,
                        transaction_type='sale',
                        status='completed',
                        subtotal=total_amount,
                        total_amount=total_amount,
                        paid_amount=paid_amount,
                        due_amount=due_amount,
                        payment_method=g_data['method'],
                        invoice_no=unique_inv,
                        created_at=g_data['date'],
                        notes=json.dumps(notes_meta)
                    )
                    created_transactions_count += 1

                    # Add all item lines to this single invoice
                    for itm in g_data['items']:
                        TransactionItem.objects.create(
                            transaction=tx,
                            product=None,
                            product_name=itm['desc'],
                            quantity=itm['qty'],
                            price=itm['rate'],
                            unit=itm['unit'],
                            total=itm['total']
                        )

                # Create Receipt Transactions
                for r_idx, r_data in enumerate(direct_receipts):
                    party = r_data['party']
                    base_inv = r_data['inv_no'] or f"RCV-LEG-{party.id}-{r_data['d_str']}-{r_idx+1:03d}"
                    unique_inv = base_inv
                    c = 1
                    while Transaction.objects.filter(invoice_no=unique_inv).exists():
                        unique_inv = f"{base_inv}-{c}"
                        c += 1

                    notes_meta = {
                        'isHistoricalLedger': True,
                        'userNote': r_data['note'] or r_data['desc'] or 'টাকা জমা'
                    }

                    Transaction.objects.create(
                        shop=shop,
                        party=party,
                        party_name=party.name,
                        party_phone=party.phone,
                        transaction_type='payment_in',
                        status='completed',
                        subtotal=Decimal('0.00'),
                        total_amount=r_data['amount'],
                        paid_amount=r_data['amount'],
                        due_amount=Decimal('0.00'),
                        payment_method=r_data['method'],
                        invoice_no=unique_inv,
                        created_at=r_data['date'],
                        notes=json.dumps(notes_meta)
                    )
                    created_transactions_count += 1

            else:
                # Row by row mode (independent line entries)
                for idx, item in enumerate(entries_data):
                    # 1. Resolve Party
                    party = None
                    p_id = item.get('party_id')
                    if p_id:
                        party = Party.objects.filter(shop=shop, id=p_id).first()
                    if not party and default_party:
                        party = default_party

                    p_phone = str(item.get('phone', '') or item.get('customer_phone', '')).strip()
                    p_name = str(item.get('name', '') or item.get('customer_name', '') or item.get('party_name', '')).strip()

                    if not party and p_phone:
                        party = Party.objects.filter(shop=shop, phone=p_phone).first()
                    if not party and p_name:
                        clean_p_name = p_name.strip()
                        party = Party.objects.filter(shop=shop, name__iexact=clean_p_name).first()
                        if not party:
                            party = Party.objects.filter(shop=shop, name__icontains=clean_p_name).first()

                    if not party:
                        if p_name:
                            party = Party.objects.create(
                                shop=shop,
                                name=p_name,
                                phone=p_phone or f"01000{Party.objects.count() + 1:06d}",
                                party_type='customer',
                                address=str(item.get('address', '')),
                                opening_balance=Decimal('0.00'),
                                total_due=Decimal('0.00'),
                                total_sales=Decimal('0.00')
                            )
                        else:
                            errors.append(rmsg(request, f"রো #{idx + 1}: কাস্টমার চিহ্নিত করা যায়নি।", f"Row #{idx + 1}: Could not identify customer."))
                            continue

                    affected_parties.add(party)

                    # 2. Parse Date & Details
                    entry_date = parse_date(item.get('date') or item.get('created_at'))
                    d_str = entry_date.strftime('%Y%m%d')

                    desc = str(item.get('description') or item.get('particulars') or item.get('product_name') or '').strip()
                    note_text = str(item.get('note') or item.get('notes') or item.get('remarks') or '').strip()
                    inv_no = str(item.get('invoice_no') or item.get('voucher_no') or item.get('ref_no') or '').strip()
                    method = str(item.get('payment_method') or 'cash').strip().lower()
                    if 'bank' in method or 'ব্যাংক' in method:
                        method = 'bank'
                    elif 'cheque' in method or 'চেক' in method:
                        method = 'cheque'
                    elif 'bkash' in method or 'nagad' in method or 'মোবাইল' in method:
                        method = 'mobile_banking'
                    else:
                        method = 'cash'

                    try:
                        debit = Decimal(str(item.get('debit', 0) or item.get('bill_amount', 0) or item.get('sale_amount', 0) or 0))
                    except Exception:
                        debit = Decimal('0.00')

                    try:
                        credit = Decimal(str(item.get('credit', 0) or item.get('paid_amount', 0) or item.get('deposit_amount', 0) or 0))
                    except Exception:
                        credit = Decimal('0.00')

                    try:
                        qty = Decimal(str(item.get('quantity', 1) or 1))
                    except Exception:
                        qty = Decimal('1.00')

                    try:
                        rate = Decimal(str(item.get('rate', 0) or item.get('price', 0) or 0))
                    except Exception:
                        rate = Decimal('0.00')

                    unit = str(item.get('unit') or 'টি').strip()

                    # Check if Opening Balance
                    is_opening = (
                        'opening' in desc.lower() or
                        'প্রারম্ভিক' in desc or
                        'পূর্বের জের' in desc or
                        'পূর্বের বকেয়া' in desc or
                        'পূর্বের বকেয়া' in desc or
                        item.get('type') == 'opening'
                    )

                    if is_opening:
                        op_amt = debit if debit > 0 else (credit if credit > 0 else Decimal('0.00'))
                        if op_amt > 0:
                            party.opening_balance = op_amt
                            party.save(update_fields=['opening_balance'])
                        continue

                    notes_meta = {
                        'isHistoricalLedger': True,
                        'userNote': note_text or desc or 'পূর্বের খতিয়ান এন্ট্রি'
                    }

                    # Sale / Bill entry
                    if debit > 0:
                        base_inv = inv_no or f"INV-LEG-{party.id}-{d_str}-{idx+1:03d}"
                        unique_inv = base_inv
                        c = 1
                        while Transaction.objects.filter(invoice_no=unique_inv).exists():
                            unique_inv = f"{base_inv}-{c}"
                            c += 1

                        due = max(Decimal('0.00'), debit - credit)
                        tx = Transaction.objects.create(
                            party=party,
                            party_name=party.name,
                            party_phone=party.phone,
                            transaction_type='sale',
                            status='completed',
                            subtotal=debit,
                            total_amount=debit,
                            paid_amount=credit,
                            due_amount=due,
                            payment_method=method,
                            invoice_no=unique_inv,
                            created_at=entry_date,
                            notes=json.dumps(notes_meta)
                        )
                        created_transactions_count += 1

                        TransactionItem.objects.create(
                            transaction=tx,
                            product=None,
                            product_name=desc or 'পণ্য বিক্রয়',
                            quantity=qty if qty > 0 else Decimal('1.00'),
                            price=rate if rate > 0 else debit,
                            unit=unit,
                            total=debit
                        )

                    elif credit > 0:
                        base_inv = inv_no or f"RCV-LEG-{party.id}-{d_str}-{idx+1:03d}"
                        unique_inv = base_inv
                        c = 1
                        while Transaction.objects.filter(invoice_no=unique_inv).exists():
                            unique_inv = f"{base_inv}-{c}"
                            c += 1

                        Transaction.objects.create(
                            party=party,
                            party_name=party.name,
                            party_phone=party.phone,
                            transaction_type='payment_in',
                            status='completed',
                            subtotal=Decimal('0.00'),
                            total_amount=credit,
                            paid_amount=credit,
                            due_amount=Decimal('0.00'),
                            payment_method=method,
                            invoice_no=unique_inv,
                            created_at=entry_date,
                            notes=json.dumps(notes_meta)
                        )
                        created_transactions_count += 1

            # 3. Synchronize party total_sales, total_due, and advance_balance
            from .serializers import recalculate_party_balances
            for party in affected_parties:
                recalculate_party_balances(party)

        return Response({
            'success': True,
            'created_count': created_transactions_count,
            'affected_parties_count': len(affected_parties),
            'errors': errors
        }, status=status.HTTP_200_OK)

class CustomerSiteViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = CustomerSite.objects.all().order_by('-created_at')
    serializer_class = CustomerSiteSerializer
    permission_classes = [RoleBasedAccessPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        customer_id = self.request.query_params.get('customer') or self.request.query_params.get('customer_id') or self.request.query_params.get('party')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(name__icontains=search) |
                Q(address__icontains=search) |
                Q(contact_person__icontains=search) |
                Q(contact_phone__icontains=search)
            )
        return qs

class CategoryViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = Category.objects.all().order_by('name')
    serializer_class = CategorySerializer
    permission_classes = [RoleBasedAccessPermission]

from rest_framework.decorators import action
from .services import recalculate_product_stock_and_cost, generate_product_cost_log

def apply_product_custom_ordering(qs):
    cat_order = Case(
        When(Q(category_name='রড') | Q(category__name='রড') | Q(name__icontains='রড') | Q(brand__iexact='BSRM') | Q(brand__iexact='SCRM') | Q(brand__iexact='SCRM TMX') | Q(brand__iexact='KSML') | Q(brand__iexact='HKG') | Q(brand__iexact='DSRM'), then=Value(1)),
        When(Q(category_name='রিং') | Q(category__name='রিং') | Q(name__icontains='রিং') | Q(name__icontains='ring'), then=Value(2)),
        When(Q(category_name='সিমেন্ট') | Q(category__name='সিমেন্ট') | Q(name__icontains='সিমেন্ট') | Q(name__icontains='cement') | Q(brand__icontains='Holcim') | Q(brand__icontains='King') | Q(brand__icontains='Aman'), then=Value(3)),
        default=Value(4),
        output_field=IntegerField()
    )

    sub_order = Case(
        # Rods: BSRM (1), SCRM (2), SCRM TMX (3), KSML (4), HKG (5), DSRM (6)
        When(Q(brand__iexact='BSRM') | Q(name__icontains='BSRM'), then=Value(10)),
        When(Q(brand__iexact='SCRM TMX') | Q(name__icontains='SCRM TMX') | Q(name__icontains='TMX'), then=Value(30)),
        When(Q(brand__iexact='SCRM') | Q(name__icontains='SCRM'), then=Value(20)),
        When(Q(brand__iexact='KSML') | Q(name__icontains='KSML'), then=Value(40)),
        When(Q(brand__iexact='HKG') | Q(name__icontains='HKG'), then=Value(50)),
        When(Q(brand__iexact='DSRM') | Q(name__icontains='DSRM'), then=Value(60)),

        # Rings: 3-3, 3-4, 3-7, 7-7, 7-9, Pistol
        When(Q(name__icontains='3-3') | Q(name__icontains='3*3') | Q(name__icontains='3x3') | Q(name__icontains='৩-৩'), then=Value(100)),
        When(Q(name__icontains='3-4') | Q(name__icontains='3*4') | Q(name__icontains='3x4') | Q(name__icontains='৩-৪'), then=Value(110)),
        When(Q(name__icontains='3-7') | Q(name__icontains='3*7') | Q(name__icontains='3x7') | Q(name__icontains='৩-৭'), then=Value(120)),
        When(Q(name__icontains='7-7') | Q(name__icontains='7*7') | Q(name__icontains='7x7') | Q(name__icontains='৭-৭'), then=Value(130)),
        When(Q(name__icontains='7-9') | Q(name__icontains='7*9') | Q(name__icontains='7x9') | Q(name__icontains='৭-৯'), then=Value(140)),
        When(Q(name__icontains='pistol') | Q(name__icontains='পিস্তল'), then=Value(150)),

        # Cements: Strong Structure, Supercrete, Supercrete Plus, Coastal Guard, Waterprotect, King Brand, Aman
        When(Q(name__icontains='Strong Structure') | Q(name__icontains='স্ট্রং স্ট্রাকচার'), then=Value(200)),
        When(Q(name__icontains='Supercrete Plus') | Q(name__icontains='সুপারক্রিট প্লাস'), then=Value(220)),
        When(Q(name__icontains='Supercrete') | Q(name__icontains='সুপারক্রিট'), then=Value(210)),
        When(Q(name__icontains='Coastal Guard') | Q(name__icontains='কোস্টাল গার্ড'), then=Value(230)),
        When(Q(name__icontains='Waterprotect') | Q(name__icontains='ওয়াটারপ্রটেক্ট'), then=Value(240)),
        When(Q(brand__icontains='King Brand') | Q(name__icontains='King Brand') | Q(name__icontains='কিং ব্র্যান্ড'), then=Value(250)),
        When(Q(brand__icontains='Aman') | Q(name__icontains='Aman') | Q(name__icontains='আমান'), then=Value(260)),

        default=Value(999),
        output_field=IntegerField()
    )

    size_order = Case(
        When(Q(name__icontains='৮ মিলি') | Q(name__icontains='8mm') | Q(name__icontains='8 মিলি') | Q(name__icontains='8 মি.লি') | Q(name__icontains='8মি.লি'), then=Value(8)),
        When(Q(name__icontains='১০ মিলি') | Q(name__icontains='10mm') | Q(name__icontains='10 মিলি') | Q(name__icontains='10 মি.লি') | Q(name__icontains='10মি.লি'), then=Value(10)),
        When(Q(name__icontains='১২ মিলি') | Q(name__icontains='12mm') | Q(name__icontains='12 মিলি') | Q(name__icontains='12 মি.লি') | Q(name__icontains='12মি.লি'), then=Value(12)),
        When(Q(name__icontains='১৬ মিলি') | Q(name__icontains='16mm') | Q(name__icontains='16 মিলি') | Q(name__icontains='16 মি.লি') | Q(name__icontains='16মি.লি'), then=Value(16)),
        When(Q(name__icontains='২০ মিলি') | Q(name__icontains='20mm') | Q(name__icontains='20 মিলি') | Q(name__icontains='20 মি.লি') | Q(name__icontains='20মি.লি'), then=Value(20)),
        When(Q(name__icontains='২৫ মিলি') | Q(name__icontains='25mm') | Q(name__icontains='25 মিলি') | Q(name__icontains='25 মি.লি') | Q(name__icontains='25মি.লি'), then=Value(25)),
        default=Value(999),
        output_field=IntegerField()
    )

    return qs.annotate(
        cat_order=cat_order,
        sub_order=sub_order,
        size_order=size_order
    ).order_by('cat_order', 'category_name', 'sub_order', 'size_order', 'name')

class ProductViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = Product.objects.select_related('category').all()
    serializer_class = ProductSerializer
    permission_classes = [RoleBasedAccessPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        low_stock = self.request.query_params.get('low_stock')
        category_id = self.request.query_params.get('category')
        search = self.request.query_params.get('search')

        if low_stock == 'true':
            qs = qs.filter(stock__lte=F('min_stock'))

        if category_id:
            qs = qs.filter(category_id=category_id)

        if search:
            qs = qs.filter(
                Q(name__icontains=search) |
                Q(sku__icontains=search) |
                Q(brand__icontains=search)
            )

        return apply_product_custom_ordering(qs)

    @action(detail=False, methods=['get'], url_path='cost_logs')
    def cost_logs(self, request):
        lang = get_request_lang(request)
        scoped_qs = self.get_queryset()
        product_id = request.query_params.get('product_id')
        if product_id:
            target_p = scoped_qs.filter(id=product_id).first()
            data = generate_product_cost_log(target_p, lang=lang) if target_p else None
            return Response(
                data if data else {'error': msg(lang, 'পণ্য খুঁজে পাওয়া যায়নি', 'Product not found.')},
                status=status.HTTP_200_OK if data else status.HTTP_404_NOT_FOUND,
            )
        
        # If no product_id specified, return logs for all products in this shop with transactions
        all_logs = []
        for p in scoped_qs.order_by('name'):
            p_log = generate_product_cost_log(p, lang=lang)
            if p_log and p_log['logs']:
                all_logs.append(p_log)
        return Response(all_logs, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        products_data = request.data.get('products', [])
        if not isinstance(products_data, list):
            return Response({'error': 'products must be a list'}, status=status.HTTP_400_BAD_REQUEST)

        shop = get_request_shop(request)
        created_count = 0
        updated_count = 0
        errors = []

        with transaction.atomic():
            for idx, item in enumerate(products_data):
                name = str(item.get('name', '')).strip()
                if not name:
                    errors.append(rmsg(request, f"রো #{idx + 1}: পণ্যের নাম প্রদান করা আবশ্যক।", f"Row #{idx + 1}: Product name is required."))
                    continue

                category_name = str(item.get('category_name', '') or item.get('category', '') or '').strip()
                category = None
                if category_name:
                    category, _ = Category.objects.get_or_create(shop=shop, name=category_name)

                try:
                    stock = Decimal(str(item.get('stock', 0) or 0))
                except Exception:
                    stock = Decimal('0.00')

                try:
                    min_stock = Decimal(str(item.get('min_stock', 5) or 5))
                except Exception:
                    min_stock = Decimal('5.00')

                try:
                    purchase_price = Decimal(str(item.get('purchase_price', 0) or 0))
                except Exception:
                    purchase_price = Decimal('0.00')

                try:
                    sell_price = Decimal(str(item.get('sell_price', 0) or 0))
                except Exception:
                    sell_price = Decimal('0.00')

                unit = str(item.get('unit', 'পিস') or 'পিস').strip()
                sku = str(item.get('sku', '') or '').strip() or None
                brand = str(item.get('brand', '') or '').strip()

                product = None
                if sku:
                    product = Product.objects.filter(shop=shop, sku=sku).first()
                if not product:
                    product = Product.objects.filter(shop=shop, name__iexact=name).first()

                if product:
                    from .services import _is_wac_enabled_for_product, recalculate_product_stock_and_cost
                    has_active_tx = (
                        TransactionItem.objects
                        .filter(product=product)
                        .exclude(transaction__status__in=['pending', 'draft', 'cancelled', 'rejected'])
                        .exists()
                    )
                    has_active_purchases = (
                        TransactionItem.objects
                        .filter(product=product, transaction__transaction_type='purchase')
                        .exclude(transaction__status__in=['pending', 'draft', 'cancelled', 'rejected'])
                        .exists()
                    )
                    wac_on = _is_wac_enabled_for_product(product)

                    if not has_active_tx:
                        product.opening_stock = stock
                        product.stock = stock
                    else:
                        # Adjust opening_stock by delta so imported stock persists across future recalculations
                        stock_delta = stock - (product.stock or Decimal('0.00'))
                        product.opening_stock = max(Decimal('0.00'), (product.opening_stock or Decimal('0.00')) + stock_delta)
                        product.stock = stock

                    if not wac_on or not has_active_purchases:
                        product.purchase_price = purchase_price
                        if not has_active_purchases:
                            product.opening_purchase_price = purchase_price

                    product.sell_price = sell_price
                    if category:
                        product.category = category
                        product.category_name = category.name
                    if unit:
                        product.unit = unit
                    if brand:
                        product.brand = brand
                    product.save()
                    if has_active_tx:
                        recalculate_product_stock_and_cost(product)
                    updated_count += 1
                else:
                    Product.objects.create(
                        shop=shop,
                        name=name,
                        sku=sku,
                        category=category,
                        category_name=category.name if category else '',
                        opening_stock=stock,
                        stock=stock,
                        min_stock=min_stock,
                        unit=unit,
                        purchase_price=purchase_price,
                        opening_purchase_price=purchase_price,
                        sell_price=sell_price,
                        brand=brand
                    )
                    created_count += 1

        return Response({
            'success': True,
            'created_count': created_count,
            'updated_count': updated_count,
            'errors': errors
        }, status=status.HTTP_200_OK)

class BankViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = Bank.objects.all().order_by('name')
    serializer_class = BankSerializer
    permission_classes = [RoleBasedAccessPermission]

from .services import recalculate_product_stock_and_cost

class TransactionViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = Transaction.objects.select_related('party').prefetch_related('items', 'items__product').order_by('-created_at')
    serializer_class = TransactionSerializer
    permission_classes = [RoleBasedAccessPermission]
    is_transaction_view = True

    def get_queryset(self):
        qs = super().get_queryset()
        transaction_type = self.request.query_params.get('transaction_type')
        party_id = self.request.query_params.get('party')
        cheque_status = self.request.query_params.get('cheque_status')
        search = self.request.query_params.get('search')

        if transaction_type:
            qs = qs.filter(transaction_type=transaction_type)

        if party_id:
            qs = qs.filter(party_id=party_id)

        if cheque_status:
            qs = qs.filter(cheque_status=cheque_status)

        if search:
            qs = qs.filter(
                Q(invoice_no__icontains=search) |
                Q(party_name__icontains=search) |
                Q(party_phone__icontains=search) |
                Q(cheque_number__icontains=search)
            )

        # Historical ledger entries should strictly only be visible in party-specific history/ledger views
        # Never in general orders, sales lists, transactions lists, or dashboards
        include_historical = self.request.query_params.get('include_historical')
        if include_historical == 'false':
            qs = qs.exclude(notes__contains='isHistoricalLedger')
        elif include_historical != 'true' and not party_id:
            qs = qs.exclude(notes__contains='isHistoricalLedger')

        return qs

    def update(self, request, *args, **kwargs):
        role = get_user_role(request.user)
        if role not in ['admin', 'developer']:
            return Response({'detail': rmsg(request, 'ইনভয়েস বা লেনদেন সম্পাদনা (Edit) করার অনুমতি শুধুমাত্র অ্যাডমিন (Admin) বা ডেভেলপার (Developer) এর রয়েছে।', 'Only Admin or Developer has permission to edit invoices or transactions.')}, status=status.HTTP_403_FORBIDDEN)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        role = get_user_role(request.user)
        if role not in ['admin', 'developer']:
            return Response({'detail': rmsg(request, 'ইনভয়েস বা লেনদেন সম্পাদনা (Edit) করার অনুমতি শুধুমাত্র অ্যাডমিন (Admin) বা ডেভেলপার (Developer) এর রয়েছে।', 'Only Admin or Developer has permission to edit invoices or transactions.')}, status=status.HTTP_403_FORBIDDEN)
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        role = get_user_role(request.user)
        if role != 'developer':
            return Response({'detail': rmsg(request, 'ইনভয়েস বা লেনদেন মুছে ফেলার (Delete) অনুমতি শুধুমাত্র ডেভেলপার (Developer) এর রয়েছে।', 'Only Developer has permission to delete invoices or transactions.')}, status=status.HTTP_403_FORBIDDEN)
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        role = get_user_role(request.user)
        if role not in ['admin', 'developer']:
            return Response({'detail': rmsg(request, 'ইনভয়েস অনুমোদন (Approve) করার অনুমতি শুধুমাত্র অ্যাডমিন (Admin) বা ডেভেলপার (Developer) এর রয়েছে।', 'Only Admin or Developer has permission to approve invoices.')}, status=status.HTTP_403_FORBIDDEN)
        
        instance = self.get_object()
        if instance.status in ['completed', 'approved']:
            return Response({'detail': rmsg(request, 'ইনভয়েসটি ইতিমধ্যে অনুমোদিত হয়েছে', 'This invoice is already approved.'), 'status': instance.status}, status=status.HTTP_200_OK)
        
        serializer = self.get_serializer(instance, data={'status': 'approved'}, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({'detail': rmsg(request, 'ইনভয়েস সফলভাবে অনুমোদন করা হয়েছে', 'Invoice approved successfully.'), 'data': serializer.data}, status=status.HTTP_200_OK)

    def perform_create(self, serializer):
        shop = get_request_shop(self.request)
        instance = serializer.save(shop=shop)
        from .sms_utils import send_invoice_sms_async
        from .invoice_email_utils import send_invoice_email_async
        send_invoice_sms_async(instance)
        # If the frontend will immediately attach the exact printable InvoiceMemo PDF via send-email,
        # defer the backend-only HTML email to avoid sending a duplicate email without PDF.
        if not bool(self.request.data.get('defer_email')):
            send_invoice_email_async(instance)

    @action(detail=True, methods=['post'], url_path='send-email')
    def send_email(self, request, pk=None):
        import base64
        from .invoice_email_utils import send_invoice_email_sync
        lang = get_request_lang(request)
        instance = self.get_object()
        target_email = (request.data.get('email') or (instance.party.email if instance.party else '') or '').strip()
        if not target_email:
            return Response(
                {'success': False, 'detail': msg(lang, 'গ্রাহকের ইমেইল ঠিকানা পাওয়া যায়নি। ইমেইল দিন অথবা কাস্টমার প্রোফাইলে ইমেইল সেভ করুন।', 'Customer email address not found. Enter an email or save one on the customer profile.')},
                status=status.HTTP_400_BAD_REQUEST,
            )

        pdf_bytes = None
        pdf_filename = (request.data.get('pdf_filename') or f'Invoice_{instance.invoice_no or instance.id}.pdf').strip()
        raw_b64 = request.data.get('pdf_base64')
        if isinstance(raw_b64, str) and raw_b64.strip():
            try:
                cleaned_b64 = raw_b64.split(',', 1)[1] if ',' in raw_b64 else raw_b64
                decoded = base64.b64decode(cleaned_b64.strip())
                # Cap attachment size at 10 MB for safety
                if 0 < len(decoded) <= 10 * 1024 * 1024:
                    pdf_bytes = decoded
            except Exception:
                pdf_bytes = None

        settings_obj = (
            ShopSettings.objects.filter(shop=instance.shop).first()
            if getattr(instance, 'shop_id', None)
            else ShopSettings.objects.first()
        ) or ShopSettings.objects.create(shop=instance.shop)
        ok, info = send_invoice_email_sync(
            settings_obj,
            instance,
            target_email,
            lang=lang,
            pdf_bytes=pdf_bytes,
            pdf_filename=pdf_filename,
        )
        if ok and info == 'console':
            return Response(
                {
                    'success': False,
                    'provider': 'console',
                    'detail': msg(
                        lang,
                        'সার্ভারে ইমেইল প্রোভাইডার সেট করা নেই! backend/.env-এ BREVO_API_KEY অথবা Gmail SMTP (EMAIL_HOST_USER ও EMAIL_HOST_PASSWORD) যোগ করে ব্যাকএন্ড রিস্টার্ট করুন।',
                        'No email provider is configured on the server! Add BREVO_API_KEY or Gmail SMTP (EMAIL_HOST_USER & EMAIL_HOST_PASSWORD) in backend/.env and restart the backend.',
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if ok:
            return Response({
                'success': True,
                'detail': msg(lang, f'{target_email}-এ PDF ইনভয়েস ইমেইল পাঠানো হয়েছে।', f'PDF invoice email sent to {target_email}.'),
                'provider': info,
                'has_pdf': bool(pdf_bytes),
            })
        return Response({'success': False, 'detail': info}, status=status.HTTP_400_BAD_REQUEST)

    def perform_destroy(self, instance):
        from .serializers import recalculate_party_balances, recalculate_product_stock_and_cost
        old_party = Party.objects.filter(id=instance.party_id).first() if instance.party_id else None
        was_active = instance.status not in ['pending', 'draft', 'cancelled', 'rejected']

        affected_product_ids = set(instance.items.exclude(product__isnull=True).values_list('product_id', flat=True))
        for item in instance.items.filter(product__isnull=True):
            if item.product_name:
                prod_qs_del = Product.objects.filter(shop=instance.shop) if instance.shop is not None else Product.objects.all()
                matched_p = prod_qs_del.filter(name__iexact=item.product_name.strip()).first()
                if matched_p:
                    affected_product_ids.add(matched_p.id)

        instance.delete()

        if old_party and was_active:
            recalculate_party_balances(old_party)

        if was_active:
            for pid in affected_product_ids:
                recalculate_product_stock_and_cost(pid)

class ExpenseCategoryViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = ExpenseCategory.objects.all().order_by('name')
    serializer_class = ExpenseCategorySerializer
    permission_classes = [RoleBasedAccessPermission]

class ExpenseViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = Expense.objects.all().order_by('-date', '-created_at')
    serializer_class = ExpenseSerializer
    permission_classes = [RoleBasedAccessPermission]

    def create(self, request, *args, **kwargs):
        shop = get_request_shop(request)
        title = (request.data.get('title') or '').strip()
        date = request.data.get('date')
        amount = request.data.get('amount')

        # 1. Prevent duplicate loading/unloading or invoice-linked expenses (within same shop)
        if title and 'চালান #' in title:
            existing = Expense.objects.filter(shop=shop, title=title).order_by('-id').first()
            if existing:
                serializer = self.get_serializer(existing)
                return Response(serializer.data, status=status.HTTP_200_OK)

        # 2. Prevent rapid duplicate submissions within 60 seconds (within same shop)
        if title and amount:
            one_min_ago = timezone.now() - timedelta(seconds=60)
            dup = Expense.objects.filter(
                shop=shop,
                title=title,
                amount=amount,
                created_at__gte=one_min_ago
            ).first()
            if dup:
                serializer = self.get_serializer(dup)
                return Response(serializer.data, status=status.HTTP_200_OK)

        return super().create(request, *args, **kwargs)

    def get_queryset(self):
        qs = super().get_queryset()
        category_id = self.request.query_params.get('category')
        search = self.request.query_params.get('search')

        if category_id:
            qs = qs.filter(category_id=category_id)

        if search:
            qs = qs.filter(
                Q(title__icontains=search) |
                Q(category_name__icontains=search) |
                Q(reference_no__icontains=search)
            )

        return qs

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        expenses_data = request.data.get('expenses', [])
        if not isinstance(expenses_data, list):
            return Response({'error': 'expenses must be a list'}, status=status.HTTP_400_BAD_REQUEST)

        shop = get_request_shop(request)
        created_count = 0
        errors = []

        with transaction.atomic():
            for idx, item in enumerate(expenses_data):
                title = str(item.get('title', '')).strip()
                if not title:
                    errors.append(rmsg(request, f"রো #{idx + 1}: খরচের বিবরণ প্রদান করা আবশ্যক।", f"Row #{idx + 1}: Expense description is required."))
                    continue

                category_name = str(item.get('category_name', '') or item.get('category', 'সাধারণ খরচ') or 'সাধারণ খরচ').strip()
                cat, _ = ExpenseCategory.objects.get_or_create(shop=shop, name=category_name)

                try:
                    amount = Decimal(str(item.get('amount', 0) or 0))
                except Exception:
                    amount = Decimal('0.00')

                date_str = item.get('date')
                payment_method = str(item.get('payment_method', 'ক্যাশ') or 'ক্যাশ').strip()

                expense = Expense(
                    shop=shop,
                    title=title,
                    category=cat,
                    category_name=cat.name,
                    amount=amount,
                    payment_method=payment_method,
                    notes=item.get('notes', '')
                )
                if date_str:
                    expense.date = date_str
                expense.save()
                created_count += 1

        return Response({
            'success': True,
            'created_count': created_count,
            'errors': errors
        }, status=status.HTTP_200_OK)

class DashboardStatsView(APIView):
    """
    High performance server-side aggregator for instant ERP Dashboard loading.
    """
    permission_classes = [RoleBasedAccessPermission]

    def get(self, request):
        now = timezone.now()
        first_day_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        shop = get_request_shop(request)
        is_dev = get_user_role(request.user) == 'developer'

        # Sales aggregates (excluding pending / unapproved and historical ledger import)
        if shop is not None:
            tx_base = Transaction.objects.filter(shop=shop)
            party_base = Party.objects.filter(shop=shop)
            exp_base = Expense.objects.filter(shop=shop)
            prod_base = Product.objects.filter(shop=shop)
        elif is_dev:
            tx_base = Transaction.objects.all()
            party_base = Party.objects.all()
            exp_base = Expense.objects.all()
            prod_base = Product.objects.all()
        else:
            tx_base = Transaction.objects.none()
            party_base = Party.objects.none()
            exp_base = Expense.objects.none()
            prod_base = Product.objects.none()

        sales_qs = tx_base.filter(transaction_type='sale').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).exclude(notes__contains='isHistoricalLedger')
        total_sales = sales_qs.aggregate(total=Sum('total_amount'))['total'] or 0
        sales_paid = sales_qs.aggregate(total=Sum('paid_amount'))['total'] or 0
        # Customer total due should reflect actual Party accounts
        customer_dues = party_base.filter(party_type='customer').aggregate(total=Sum('total_due'))['total'] or 0
        customer_advances = party_base.filter(party_type='customer').aggregate(total=Sum('advance_balance'))['total'] or 0
        total_dues = customer_dues
        total_advances = customer_advances
        monthly_sales = sales_qs.filter(created_at__gte=first_day_of_month).aggregate(total=Sum('total_amount'))['total'] or 0

        # Purchase aggregates (excluding pending / unapproved)
        purchases_qs = tx_base.filter(transaction_type='purchase').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
        total_purchases = purchases_qs.aggregate(total=Sum('total_amount'))['total'] or 0
        purchases_paid = purchases_qs.aggregate(total=Sum('paid_amount'))['total'] or 0
        monthly_purchases = purchases_qs.filter(created_at__gte=first_day_of_month).aggregate(total=Sum('total_amount'))['total'] or 0

        # Expense aggregates
        total_expenses = exp_base.aggregate(total=Sum('amount'))['total'] or 0
        monthly_expenses = exp_base.filter(date__gte=first_day_of_month.date()).aggregate(total=Sum('amount'))['total'] or 0

        # Cash & Bank Balance (Unified real calculation)
        from .serializers import get_available_balances
        cash_balance, bank_balance = get_available_balances(shop=shop)
        total_cash = float(cash_balance)
        total_bank = float(bank_balance)

        # Inventory Low Stock
        low_stock_count = prod_base.filter(stock__lte=F('min_stock')).count()
        total_products_count = prod_base.count()

        # Last 7 Days Sales & Purchase Trend
        weekly_data = []
        bn_days = {0: 'সোম', 1: 'মঙ্গল', 2: 'বুধ', 3: 'বৃহস্পতি', 4: 'শুক্র', 5: 'শনি', 6: 'রবি'}
        today = now.date()
        for i in range(6, -1, -1):
            day_date = today - timedelta(days=i)
            day_name = bn_days[day_date.weekday()]
            
            day_sales = tx_base.filter(
                transaction_type='sale',
                created_at__date=day_date
            ).exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(total=Sum('total_amount'))['total'] or 0

            day_purchases = tx_base.filter(
                transaction_type='purchase',
                created_at__date=day_date
            ).exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(total=Sum('total_amount'))['total'] or 0

            weekly_data.append({
                'name': day_name,
                'বিক্রয়': float(day_sales),
                'ক্রয়': float(day_purchases)
            })

        # Recent Transactions
        recent_txs = tx_base.select_related('party').prefetch_related('items', 'items__product').order_by('-created_at')[:10]
        recent_tx_serializer = TransactionSerializer(recent_txs, many=True)

        return Response({
            'totalSales': float(total_sales),
            'monthlySales': float(monthly_sales),
            'totalPurchases': float(total_purchases),
            'monthlyPurchases': float(monthly_purchases),
            'totalDues': float(total_dues),
            'totalAdvances': float(total_advances),
            'totalExpenses': float(total_expenses),
            'monthlyExpenses': float(monthly_expenses),
            'totalCash': total_cash,
            'totalBank': total_bank,
            'lowStockCount': low_stock_count,
            'totalProductsCount': total_products_count,
            'weeklyData': weekly_data,
            'recentTransactions': recent_tx_serializer.data,
        })

class HawlatViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    queryset = Hawlat.objects.all().order_by('-created_at')
    serializer_class = HawlatSerializer
    permission_classes = [RoleBasedAccessPermission]


# ==========================================
# AUTHENTICATION & USER MANAGEMENT API VIEWS
# ==========================================

class LoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        def to_en_digits(val):
            if not val:
                return ''
            val = str(val).strip()
            bn = "০১২৩৪৫৬৭৮৯"
            en = "0123456789"
            for b, e in zip(bn, en):
                val = val.replace(b, e)
            return val

        raw_id = str(
            request.data.get('email') or 
            request.data.get('username') or 
            request.data.get('identifier') or 
            ''
        ).strip()
        raw_pass = str(request.data.get('password') or '').strip()

        identifier = to_en_digits(raw_id)
        password = to_en_digits(raw_pass)

        if not identifier or not raw_pass:
            return Response({'detail': rmsg(request, 'আপনার অনুমোদিত জিমেইল (Gmail) এবং পাসওয়ার্ড প্রদান করুন।', 'Please provide your authorized email and password.')}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Lookup by Email / Gmail
        user = User.objects.filter(email__iexact=identifier).first() or User.objects.filter(email__iexact=raw_id).first()

        # 2. Lookup by Username (backward compatibility)
        if not user:
            user = User.objects.filter(username__iexact=identifier).first() or User.objects.filter(username__iexact=raw_id).first()

        # 3. Lookup by Profile Phone
        if not user:
            profile = UserProfile.objects.filter(phone=identifier).first() or UserProfile.objects.filter(phone=raw_id).first()
            if profile:
                user = profile.user

        # If user does not exist or has no access in the system
        if not user:
            return Response({
                'detail': rmsg(
                    request,
                    'এই জিমেইল অ্যাকাউন্টে প্রবেশের কোনো অনুমতি (অ্যাক্সেস) দেওয়া হয়নি। অনুগ্রহ করে অ্যাডমিনের সাথে যোগাযোগ করে অ্যাক্সেস নিন।',
                    'This account does not have access permission. Please contact your administrator.',
                )
            }, status=status.HTTP_403_FORBIDDEN)

        # If user account is deactivated / access revoked
        if not user.is_active or (hasattr(user, 'profile') and user.profile and not user.profile.is_active):
            return Response({
                'detail': rmsg(
                    request,
                    'আপনার জিমেইল অ্যাকাউন্টটির অ্যাক্সেস বন্ধ/নিষ্ক্রিয় করা হয়েছে। অ্যাডমিনের সাথে যোগাযোগ করুন।',
                    'Your account access has been deactivated. Please contact your administrator.',
                )
            }, status=status.HTTP_403_FORBIDDEN)

        # Check password correctness
        if not (user.check_password(raw_pass) or user.check_password(password)):
            return Response({
                'detail': rmsg(request, 'পাসওয়ার্ড ভুল হয়েছে! সঠিক পাসওয়ার্ড দিন।', 'Incorrect password! Please enter the correct password.')
            }, status=status.HTTP_401_UNAUTHORIZED)

        token, _ = Token.objects.get_or_create(user=user)
        _send_login_alert_email_async(user, request)
        serializer = UserSerializer(user, context={'request': request})
        return Response({
            'token': token.key,
            'user': serializer.data,
            'message': rmsg(request, 'সফলভাবে লগইন হয়েছে।', 'Logged in successfully.')
        }, status=status.HTTP_200_OK)


class MeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        serializer = UserSerializer(request.user, context={'request': request})
        return Response(serializer.data)

    def patch(self, request):
        user = request.user
        full_name = request.data.get('full_name')
        phone = request.data.get('phone')
        email = request.data.get('email')
        password = request.data.get('password')
        avatar = request.data.get('avatar')
        preferred_language = request.data.get('preferred_language')

        if password and str(password).strip():
            user.set_password(str(password).strip())

        if email is not None:
            clean_email = str(email).strip().lower()
            if clean_email and User.objects.filter(email__iexact=clean_email).exclude(id=user.id).exists():
                return Response({'detail': rmsg(request, f"'{clean_email}' জিমেইলটি ইতিমধ্যে অন্য একাউন্টে ব্যবহৃত হচ্ছে।", f"'{clean_email}' is already used by another account.")}, status=status.HTTP_400_BAD_REQUEST)
            user.email = clean_email

        if full_name is not None:
            user.first_name = str(full_name).strip()

        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user)
        if full_name is not None:
            profile.full_name = str(full_name).strip()
        if phone is not None:
            profile.phone = str(phone).strip()
        if avatar is not None:
            profile.avatar = avatar
        if preferred_language in ('bn', 'en'):
            profile.preferred_language = preferred_language
        profile.save()

        return Response(UserSerializer(user, context={'request': request}).data, status=status.HTTP_200_OK)

    def put(self, request):
        return self.patch(request)


class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        try:
            if hasattr(request.user, 'auth_token'):
                request.user.auth_token.delete()
        except Exception:
            pass
        logout(request)
        return Response({'message': rmsg(request, 'সফলভাবে লগআউট হয়েছে।', 'Logged out successfully.')}, status=status.HTTP_200_OK)


class UserManagementViewSet(viewsets.ModelViewSet):
    """
    Admin-only endpoint for managing Dokan ERP users (Admin, Manager, Staff, Developer).
    Allows giving Gmail access, revoking access (is_active), and assigning specific roles.
    """
    queryset = User.objects.all().order_by('-date_joined')
    serializer_class = UserSerializer
    permission_classes = [IsAdminUserOnly]

    def get_queryset(self):
        qs = super().get_queryset()
        role = get_user_role(self.request.user)
        if role == 'developer':
            shop_id = self.request.query_params.get('shop_id')
            if shop_id:
                return qs.filter(profile__shop_id=shop_id)
            return qs
        shop = get_request_shop(self.request)
        if shop is not None:
            return qs.filter(profile__shop=shop)
        return qs.none()

    def create(self, request, *args, **kwargs):
        email = request.data.get('email', '').strip().lower()
        username = request.data.get('username', '').strip()
        password = request.data.get('password', '').strip()
        role = request.data.get('role', 'staff').strip()
        if role == 'developer' and get_user_role(request.user) != 'developer':
            role = 'admin'
        full_name = request.data.get('full_name', '').strip()
        phone = request.data.get('phone', '').strip()
        is_active = request.data.get('is_active', True)

        if isinstance(is_active, str):
            is_active = is_active.lower() in ('true', '1', 'yes')

        if not password:
            return Response({'detail': rmsg(request, 'পাসওয়ার্ড প্রদান করা আবশ্যক।', 'Password is required.')}, status=status.HTTP_400_BAD_REQUEST)

        if not email and not username:
            return Response({'detail': rmsg(request, 'অনুমোদিত জিমেইল (Gmail) অথবা ইউজারনেম দিন।', 'Please provide an authorized email or username.')}, status=status.HTTP_400_BAD_REQUEST)

        # Check unique email
        if email and User.objects.filter(email__iexact=email).exists():
            return Response({'detail': rmsg(request, f"'{email}' জিমেইলটি ইতিমধ্যে সিস্টেমে তালিকাভুক্ত রয়েছে।", f"'{email}' is already registered in the system.")}, status=status.HTTP_400_BAD_REQUEST)

        # Auto-generate username from email if not provided
        if not username and email:
            base_username = email.split('@')[0].replace('.', '_').replace('-', '_')
            username = base_username
            counter = 1
            while User.objects.filter(username__iexact=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1

        if User.objects.filter(username__iexact=username).exists():
            return Response({'detail': rmsg(request, f"'{username}' ইউজারনেম ইতিমধ্যে ব্যবহার করা হয়েছে। অন্য নাম দিন।", f"Username '{username}' is already taken. Please choose another.")}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.create_user(
            username=username,
            password=password,
            email=email,
            first_name=full_name
        )
        user.is_active = bool(is_active)

        if role == 'developer':
            user.is_staff = True
            user.is_superuser = True
        elif role == 'admin':
            user.is_staff = True
            user.is_superuser = False
        else:
            user.is_staff = False
            user.is_superuser = False
        user.save()

        shop = get_request_shop(request)
        if shop is None and get_user_role(request.user) == 'developer':
            req_shop_id = request.data.get('shop_id')
            if req_shop_id:
                shop = TenantShop.objects.filter(id=req_shop_id).first()
            if shop is None and role != 'developer':
                shop = TenantShop.objects.order_by('id').first()
        profile, _ = UserProfile.objects.get_or_create(user=user)
        if shop is not None:
            profile.shop = shop
        profile.role = role
        profile.full_name = full_name
        profile.phone = phone
        avatar = request.data.get('avatar')
        if avatar is not None:
            profile.avatar = avatar
        profile.is_active = bool(is_active)
        profile.save()
        user.refresh_from_db()

        return Response(UserSerializer(user, context={'request': request}).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        user = self.get_object()
        role = request.data.get('role')
        full_name = request.data.get('full_name')
        phone = request.data.get('phone')
        password = request.data.get('password')
        email = request.data.get('email')
        is_active = request.data.get('is_active')
        avatar = request.data.get('avatar')

        if password and str(password).strip():
            user.set_password(str(password).strip())

        if email is not None:
            email = email.strip().lower()
            if email and User.objects.filter(email__iexact=email).exclude(id=user.id).exists():
                return Response({'detail': rmsg(request, f"'{email}' জিমেইলটি ইতিমধ্যে অন্য ব্যবহারকারীর জন্য ব্যবহৃত হয়েছে।", f"'{email}' is already used by another user.")}, status=status.HTTP_400_BAD_REQUEST)
            user.email = email

        if full_name is not None:
            user.first_name = full_name.strip()

        if is_active is not None:
            if isinstance(is_active, str):
                is_active = is_active.lower() in ('true', '1', 'yes')
            user.is_active = bool(is_active)

        if role:
            if role == 'developer':
                user.is_superuser = True
                user.is_staff = True
            elif role == 'admin':
                user.is_superuser = False
                user.is_staff = True
            elif role == 'manager':
                user.is_superuser = False
                user.is_staff = False
            else:
                user.is_superuser = False
                user.is_staff = False
        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user)
        if role:
            profile.role = role
        if full_name is not None:
            profile.full_name = full_name.strip()
        if phone is not None:
            profile.phone = phone.strip()
        if avatar is not None:
            profile.avatar = avatar
        if is_active is not None:
            profile.is_active = bool(is_active)
        profile.save()
        user.refresh_from_db()

        return Response(UserSerializer(user, context={'request': request}).data, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        user = self.get_object()
        if user == request.user:
            return Response({'detail': rmsg(request, 'আপনি নিজের এডমিন একাউন্ট ডিলিট করতে পারবেন না।', 'You cannot delete your own admin account.')}, status=status.HTTP_400_BAD_REQUEST)
        user.delete()
        return Response({'detail': rmsg(request, 'ব্যবহারকারী সফলভাবে মুছে ফেলা হয়েছে।', 'User deleted successfully.')}, status=status.HTTP_204_NO_CONTENT)


def _send_transactional_email(to_email, subject, plain_msg, html_msg):
    """
    Sends transactional email using Brevo HTTPS API (recommended for Railway),
    falling back to Resend HTTPS API, and finally Django SMTP / console backend.
    Returns True if a real email provider/SMTP is configured, False for console dev mode.
    """
    brevo_api_key = getattr(settings, 'BREVO_API_KEY', '').strip()
    resend_api_key = getattr(settings, 'RESEND_API_KEY', '').strip()
    smtp_configured = bool(getattr(settings, 'EMAIL_HOST_USER', '') and getattr(settings, 'EMAIL_HOST_PASSWORD', ''))

    if brevo_api_key:
        import json as _json
        import urllib.request as _urllib_request
        import urllib.error as _urllib_error

        sender_email = (
            getattr(settings, 'BREVO_SENDER_EMAIL', '').strip()
            or getattr(settings, 'EMAIL_HOST_USER', '').strip()
            or 'musabbinsharif321@gmail.com'
        )
        sender_name = getattr(settings, 'BREVO_SENDER_NAME', '').strip() or 'HTS GHOR'
        payload = _json.dumps({
            'sender': {'name': sender_name, 'email': sender_email},
            'to': [{'email': to_email}],
            'subject': subject,
            'htmlContent': html_msg,
            'textContent': plain_msg,
        }).encode('utf-8')
        req = _urllib_request.Request(
            'https://api.brevo.com/v3/smtp/email',
            data=payload,
            headers={
                'api-key': brevo_api_key,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'User-Agent': 'HTS-GHOR-ERP/1.0',
            },
            method='POST',
        )
        try:
            with _urllib_request.urlopen(req, timeout=15) as resp:
                resp.read()
        except _urllib_error.HTTPError as http_err:
            err_body = http_err.read().decode('utf-8', errors='ignore')
            raise RuntimeError(f'Brevo API HTTP {http_err.code}: {err_body}')
        return True

    if resend_api_key:
        import json as _json
        import urllib.request as _urllib_request
        import urllib.error as _urllib_error

        from_addr = getattr(settings, 'RESEND_FROM_EMAIL', '').strip() or 'HTS GHOR <onboarding@resend.dev>'
        payload = _json.dumps({
            'from': from_addr,
            'to': [to_email],
            'subject': subject,
            'html': html_msg,
            'text': plain_msg,
        }).encode('utf-8')
        req = _urllib_request.Request(
            'https://api.resend.com/emails',
            data=payload,
            headers={
                'Authorization': f'Bearer {resend_api_key}',
                'Content-Type': 'application/json',
                'User-Agent': 'HTS-GHOR-ERP/1.0',
            },
            method='POST',
        )
        try:
            with _urllib_request.urlopen(req, timeout=15) as resp:
                resp.read()
        except _urllib_error.HTTPError as http_err:
            err_body = http_err.read().decode('utf-8', errors='ignore')
            raise RuntimeError(f'Resend API HTTP {http_err.code}: {err_body}')
        return True

    send_mail(
        subject=subject,
        message=plain_msg,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[to_email],
        html_message=html_msg,
        fail_silently=False,
    )
    return smtp_configured


def _parse_client_device(user_agent):
    ua = (user_agent or '').strip()
    if not ua:
        return 'অজানা ডিভাইস'

    ua_low = ua.lower()
    if 'edg/' in ua_low or 'edge/' in ua_low:
        browser = 'Microsoft Edge'
    elif 'opr/' in ua_low or 'opera' in ua_low:
        browser = 'Opera'
    elif 'firefox/' in ua_low:
        browser = 'Firefox'
    elif 'chrome/' in ua_low or 'crios/' in ua_low:
        browser = 'Google Chrome'
    elif 'safari/' in ua_low:
        browser = 'Safari'
    else:
        browser = 'ওয়েব ব্রাউজার'

    if 'iphone' in ua_low:
        os_name = 'iPhone (iOS)'
    elif 'ipad' in ua_low:
        os_name = 'iPad (iPadOS)'
    elif 'android' in ua_low:
        os_name = 'Android'
    elif 'windows' in ua_low:
        os_name = 'Windows PC'
    elif 'mac os x' in ua_low or 'macintosh' in ua_low:
        os_name = 'macOS'
    elif 'linux' in ua_low:
        os_name = 'Linux'
    else:
        os_name = 'অজানা OS'

    return f'{browser} ({os_name})'


def _get_client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded:
        ip = forwarded.split(',')[0].strip()
        if ip:
            return ip
    return (request.META.get('REMOTE_ADDR') or 'অজানা').strip()


def _send_login_alert_email_async(user, request):
    """
    Sends a login security alert email to the user's Gmail/email in a background thread
    so login response time is never delayed.
    """
    to_email = (getattr(user, 'email', '') or '').strip().lower()
    if not to_email or not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', to_email):
        return

    profile = getattr(user, 'profile', None)
    display_name = (
        (profile.full_name if profile and profile.full_name else '')
        or user.first_name
        or user.username
    )
    shop_name = (
        profile.shop.name
        if profile and getattr(profile, 'shop', None) and profile.shop.name
        else 'HTS GHOR'
    )
    role_map = {
        'developer': 'ডেভেলপার (Super Admin)',
        'admin': 'অ্যাডমিন',
        'manager': 'ম্যানেজার',
        'staff': 'স্টাফ',
    }
    role_key = get_user_role(user)
    role_label = role_map.get(role_key, role_key)

    local_now = timezone.localtime(timezone.now())
    login_time_str = local_now.strftime('%d %B %Y, %I:%M %p (Bangladesh Time)')
    ip_addr = _get_client_ip(request)
    device_info = _parse_client_device(request.META.get('HTTP_USER_AGENT', ''))

    subject = 'HTS GHOR - নতুন লগইন অ্যালার্ট (Login Alert)'
    plain_msg = (
        f'আসসালামু আলাইকুম {display_name},\n\n'
        f'আপনার {to_email} ইমেইল দিয়ে HTS GHOR অ্যাকাউন্টে নতুন একটি লগইন সম্পন্ন হয়েছে।\n\n'
        f'লগইনের বিবরণ:\n'
        f'- ইমেইল: {to_email}\n'
        f'- দোকান: {shop_name}\n'
        f'- ভূমিকা: {role_label}\n'
        f'- সময় ও তারিখ: {login_time_str}\n'
        f'- ডিভাইস ও ব্রাউজার: {device_info}\n'
        f'- IP ঠিকানা: {ip_addr}\n\n'
        f'যদি আপনি নিজেই লগইন করে থাকেন, তবে এই ইমেইলটি উপেক্ষা করতে পারেন।\n'
        f'আর যদি এটি আপনি না হয়ে থাকেন, তবে এখনই লগইন পেজের "পাসওয়ার্ড ভুলে গেছেন?" অপশন ব্যবহার করে পাসওয়ার্ড পরিবর্তন করুন এবং অ্যাডমিনের সাথে যোগাযোগ করুন।\n\n'
        f'ধন্যবাদ,\nHTS GHOR সিকিউরিটি টিম'
    )

    safe_name = html.escape(display_name)
    safe_email = html.escape(to_email)
    safe_shop = html.escape(shop_name)
    safe_role = html.escape(role_label)
    safe_time = html.escape(login_time_str)
    safe_device = html.escape(device_info)
    safe_ip = html.escape(ip_addr)

    html_msg = (
        '<div style="font-family: Arial, sans-serif; max-width: 520px; margin: 0 auto; padding: 24px; border: 1px solid #e8dfd0; border-radius: 16px; background: #faf8f5;">'
        '<div style="text-align: center; margin-bottom: 18px;">'
        '<h2 style="margin: 0; color: #8c6b1c; font-size: 22px;">HTS GHOR</h2>'
        '<p style="margin: 4px 0 0; color: #6b5a45; font-size: 13px; font-weight: bold;">নতুন লগইন সিকিউরিটি অ্যালার্ট</p>'
        '</div>'
        '<div style="background: #ffffff; border-radius: 12px; padding: 20px; border: 1px solid #e6dcc8;">'
        f'<p style="color: #2e2316; font-size: 14px; margin: 0 0 10px;">আসসালামু আলাইকুম <strong>{safe_name}</strong>,</p>'
        f'<p style="color: #3f3426; font-size: 13.5px; line-height: 1.6; margin: 0 0 16px;">আপনার <strong>{safe_email}</strong> ইমেইল দিয়ে <strong>HTS GHOR</strong> অ্যাকাউন্টে নতুন একটি লগইন সম্পন্ন হয়েছে।</p>'
        '<table style="width: 100%; border-collapse: collapse; font-size: 13px; background: #fdfaf3; border: 1px solid #efe3c8; border-radius: 10px; overflow: hidden;">'
        f'<tr><td style="padding: 9px 12px; color: #6b5a45; border-bottom: 1px solid #efe3c8; width: 38%;"><strong>ইমেইল</strong></td><td style="padding: 9px 12px; color: #1e293b; border-bottom: 1px solid #efe3c8;">{safe_email}</td></tr>'
        f'<tr><td style="padding: 9px 12px; color: #6b5a45; border-bottom: 1px solid #efe3c8;"><strong>দোকানের নাম</strong></td><td style="padding: 9px 12px; color: #1e293b; border-bottom: 1px solid #efe3c8;">{safe_shop}</td></tr>'
        f'<tr><td style="padding: 9px 12px; color: #6b5a45; border-bottom: 1px solid #efe3c8;"><strong>ভূমিকা (Role)</strong></td><td style="padding: 9px 12px; color: #1e293b; border-bottom: 1px solid #efe3c8;">{safe_role}</td></tr>'
        f'<tr><td style="padding: 9px 12px; color: #6b5a45; border-bottom: 1px solid #efe3c8;"><strong>সময় ও তারিখ</strong></td><td style="padding: 9px 12px; color: #1e293b; border-bottom: 1px solid #efe3c8;">{safe_time}</td></tr>'
        f'<tr><td style="padding: 9px 12px; color: #6b5a45; border-bottom: 1px solid #efe3c8;"><strong>ডিভাইস ও ব্রাউজার</strong></td><td style="padding: 9px 12px; color: #1e293b; border-bottom: 1px solid #efe3c8;">{safe_device}</td></tr>'
        f'<tr><td style="padding: 9px 12px; color: #6b5a45;"><strong>IP ঠিকানা</strong></td><td style="padding: 9px 12px; color: #1e293b;">{safe_ip}</td></tr>'
        '</table>'
        '<div style="margin-top: 16px; padding: 12px 14px; background: #fff8eb; border-left: 4px solid #d4af37; border-radius: 6px; font-size: 12.5px; color: #5c4928; line-height: 1.55;">'
        '<strong>নিরাপত্তা নির্দেশনা:</strong> আপনি নিজে লগইন করে থাকলে কিছু করার প্রয়োজন নেই। আর যদি এটি আপনি না হয়ে থাকেন, তবে দ্রুত লগইন পেজের <strong>"পাসওয়ার্ড ভুলে গেছেন?"</strong> অপশন থেকে পাসওয়ার্ড পরিবর্তন করুন এবং অ্যাডমিনের সাথে যোগাযোগ করুন।'
        '</div>'
        '</div>'
        '<p style="text-align: center; color: #8c7b65; font-size: 11px; margin: 14px 0 0;">© HTS GHOR • এটি একটি স্বয়ংক্রিয় নিরাপত্তা নোটিফিকেশন ইমেইল।</p>'
        '</div>'
    )

    def _worker():
        try:
            _send_transactional_email(to_email, subject, plain_msg, html_msg)
        except Exception as exc:
            logger.warning('Failed to send login alert email to %s: %s', to_email, exc)

    threading.Thread(target=_worker, daemon=True).start()


class SendRegistrationOTPView(APIView):
    """
    Sends a 6-digit OTP verification code to the user's email (Gmail) before creating a new shop.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = str(request.data.get('email') or '').strip().lower()
        business_name = str(request.data.get('business_name') or '').strip() or 'HTS GHOR'

        lang = get_request_lang(request)
        if not email or not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
            return Response(
                {'detail': msg(lang, 'অনুগ্রহ করে একটি সঠিক ইমেইল/জিমেইল ঠিকানা দিন।', 'Please provide a valid email address.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        if User.objects.filter(email__iexact=email).exists():
            return Response(
                {'detail': msg(lang, f"'{email}' ইমেইলটি ইতিমধ্যে নিবন্ধিত আছে। অনুগ্রহ করে লগইন করুন।", f"'{email}' is already registered. Please log in.")},
                status=status.HTTP_400_BAD_REQUEST
            )

        latest = EmailOTP.objects.filter(email__iexact=email).order_by('-created_at').first()
        if latest:
            elapsed = (timezone.now() - latest.created_at).total_seconds()
            if elapsed < 60:
                wait_sec = int(60 - elapsed) + 1
                return Response(
                    {'detail': msg(lang, f'নতুন OTP পাঠানোর আগে অনুগ্রহ করে {wait_sec} সেকেন্ড অপেক্ষা করুন।', f'Please wait {wait_sec} seconds before requesting a new OTP.'), 'retry_after': wait_sec},
                    status=status.HTTP_429_TOO_MANY_REQUESTS
                )

        otp_code = f"{secrets.randbelow(900000) + 100000}"
        expires_at = timezone.now() + timedelta(minutes=10)

        EmailOTP.objects.filter(email__iexact=email).delete()
        EmailOTP.objects.create(email=email, otp_code=otp_code, expires_at=expires_at)

        if lang == 'en':
            subject = 'HTS GHOR - Your Email Verification OTP Code'
            plain_msg = (
                f'Hello,\n\n'
                f'Your 6-digit OTP verification code for registering "{business_name}" is: {otp_code}\n\n'
                f'This code is valid for 10 minutes. Please do not share it with anyone.\n\n'
                f'Thanks,\nHTS GHOR Team'
            )
            html_msg = (
                '<div style="font-family: Arial, sans-serif; max-width: 480px; margin: 0 auto; padding: 24px; border: 1px solid #e8dfd0; border-radius: 16px; background: #faf8f5;">'
                '<div style="text-align: center; margin-bottom: 16px;">'
                '<h2 style="margin: 0; color: #8c6b1c; font-size: 22px;">HTS GHOR</h2>'
                '<p style="margin: 4px 0 0; color: #6b5a45; font-size: 13px;">Email Verification Code</p>'
                '</div>'
                '<div style="background: #ffffff; border-radius: 12px; padding: 20px; border: 1px solid #e6dcc8; text-align: center;">'
                f'<p style="color: #2e2316; font-size: 14px; margin: 0 0 12px;">Your OTP code to open <strong>{business_name}</strong>:</p>'
                f'<div style="display: inline-block; font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #b88e2d; background: #fbf5e6; padding: 12px 24px; border-radius: 12px; border: 1px dashed #d4af37;">{otp_code}</div>'
                '<p style="color: #7a6a58; font-size: 12px; margin: 16px 0 0;">This code expires in <strong>10 minutes</strong>. Do not share it with anyone.</p>'
                '</div></div>'
            )
        else:
            subject = 'HTS GHOR - আপনার ইমেইল ভেরিফিকেশন OTP কোড'
            plain_msg = (
                f'আসসালামু আলাইকুম,\n\n'
                f'"{business_name}" দোকান রেজিস্ট্রেশনের জন্য আপনার ৬ সংখ্যার OTP ভেরিফিকেশন কোড হলো: {otp_code}\n\n'
                f'এই কোডটি ১০ মিনিট পর্যন্ত কার্যকর থাকবে। অনুগ্রহ করে এই কোডটি অন্য কারো সাথে শেয়ার করবেন না।\n\n'
                f'ধন্যবাদ,\nHTS GHOR টিম'
            )
            html_msg = (
                '<div style="font-family: Arial, sans-serif; max-width: 480px; margin: 0 auto; padding: 24px; border: 1px solid #e8dfd0; border-radius: 16px; background: #faf8f5;">'
                '<div style="text-align: center; margin-bottom: 16px;">'
                '<h2 style="margin: 0; color: #8c6b1c; font-size: 22px;">HTS GHOR</h2>'
                '<p style="margin: 4px 0 0; color: #6b5a45; font-size: 13px;">ইমেইল ভেরিফিকেশন কোড</p>'
                '</div>'
                '<div style="background: #ffffff; border-radius: 12px; padding: 20px; border: 1px solid #e6dcc8; text-align: center;">'
                f'<p style="color: #2e2316; font-size: 14px; margin: 0 0 12px;"><strong>{business_name}</strong> অ্যাকাউন্ট খোলার জন্য আপনার OTP কোড:</p>'
                f'<div style="display: inline-block; font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #b88e2d; background: #fbf5e6; padding: 12px 24px; border-radius: 12px; border: 1px dashed #d4af37;">{otp_code}</div>'
                '<p style="color: #7a6a58; font-size: 12px; margin: 16px 0 0;">এই কোডটি <strong>১০ মিনিট</strong> পর্যন্ত কার্যকর থাকবে। কারো সাথে শেয়ার করবেন না।</p>'
                '</div></div>'
            )

        try:
            mail_configured = _send_transactional_email(email, subject, plain_msg, html_msg)
        except Exception as exc:
            EmailOTP.objects.filter(email__iexact=email).delete()
            return Response(
                {'detail': msg(lang, f'ইমেইলে OTP পাঠানো যায়নি। ইমেইল সেটিংস যাচাই করুন। ({exc})', f'Failed to send OTP email. Please check email settings. ({exc})')},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        if not mail_configured:
            return Response({
                'message': msg(lang, 'লোকাল ডেভ মোড: ইমেইল API/SMTP সেট না থাকায় OTP ব্যাকএন্ড কনসোলে প্রিন্ট করা হয়েছে।', 'Local dev mode: Email API/SMTP is not configured, so the OTP was printed to the backend console.'),
                'cooldown': 60,
                'smtp_configured': False,
            }, status=status.HTTP_200_OK)

        return Response({
            'message': msg(lang, f'{email} ঠিকানায় ৬ সংখ্যার OTP কোড পাঠানো হয়েছে! অনুগ্রহ করে ইনবক্স (বা Spam ফোল্ডার) চেক করুন।', f'A 6-digit OTP code has been sent to {email}. Please check your inbox (or Spam folder).'),
            'cooldown': 60,
            'smtp_configured': True,
        }, status=status.HTTP_200_OK)


class SendPasswordResetOTPView(APIView):
    """
    Sends a 6-digit OTP verification code to a registered user's email for password reset.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = str(request.data.get('email') or '').strip().lower()

        lang = get_request_lang(request)
        if not email or not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
            return Response(
                {'detail': msg(lang, 'অনুগ্রহ করে একটি সঠিক ইমেইল/জিমেইল ঠিকানা দিন।', 'Please provide a valid email address.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response(
                {'detail': msg(lang, f"'{email}' ইমেইল ঠিকানায় কোনো নিবন্ধিত অ্যাকাউন্ট পাওয়া যায়নি।", f"No registered account found for '{email}'.")},
                status=status.HTTP_404_NOT_FOUND
            )

        if not user.is_active or (hasattr(user, 'profile') and user.profile and not user.profile.is_active):
            return Response(
                {'detail': msg(lang, 'আপনার অ্যাকাউন্টটি নিষ্ক্রিয় করা হয়েছে। অনুগ্রহ করে অ্যাডমিনের সাথে যোগাযোগ করুন।', 'Your account has been deactivated. Please contact your administrator.')},
                status=status.HTTP_403_FORBIDDEN
            )

        latest = EmailOTP.objects.filter(email__iexact=email).order_by('-created_at').first()
        if latest:
            elapsed = (timezone.now() - latest.created_at).total_seconds()
            if elapsed < 60:
                wait_sec = int(60 - elapsed) + 1
                return Response(
                    {'detail': msg(lang, f'নতুন OTP পাঠানোর আগে অনুগ্রহ করে {wait_sec} সেকেন্ড অপেক্ষা করুন।', f'Please wait {wait_sec} seconds before requesting a new OTP.'), 'retry_after': wait_sec},
                    status=status.HTTP_429_TOO_MANY_REQUESTS
                )

        otp_code = f"{secrets.randbelow(900000) + 100000}"
        expires_at = timezone.now() + timedelta(minutes=10)

        EmailOTP.objects.filter(email__iexact=email).delete()
        EmailOTP.objects.create(email=email, otp_code=otp_code, expires_at=expires_at)

        display_name = (
            (user.profile.full_name if hasattr(user, 'profile') and user.profile and user.profile.full_name else '')
            or user.first_name
            or user.username
        )
        if lang == 'en':
            subject = 'HTS GHOR - Password Reset OTP Code'
            plain_msg = (
                f'Hello {display_name},\n\n'
                f'Your 6-digit OTP code to reset your HTS GHOR account password is: {otp_code}\n\n'
                f'This code is valid for 10 minutes. If you did not request this, please ignore this email and do not share the code.\n\n'
                f'Thanks,\nHTS GHOR Team'
            )
            html_msg = (
                '<div style="font-family: Arial, sans-serif; max-width: 480px; margin: 0 auto; padding: 24px; border: 1px solid #e8dfd0; border-radius: 16px; background: #faf8f5;">'
                '<div style="text-align: center; margin-bottom: 16px;">'
                '<h2 style="margin: 0; color: #8c6b1c; font-size: 22px;">HTS GHOR</h2>'
                '<p style="margin: 4px 0 0; color: #6b5a45; font-size: 13px;">Password Reset Verification Code</p>'
                '</div>'
                '<div style="background: #ffffff; border-radius: 12px; padding: 20px; border: 1px solid #e6dcc8; text-align: center;">'
                f'<p style="color: #2e2316; font-size: 14px; margin: 0 0 12px;">Hi <strong>{display_name}</strong>, here is your password reset OTP code:</p>'
                f'<div style="display: inline-block; font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #b88e2d; background: #fbf5e6; padding: 12px 24px; border-radius: 12px; border: 1px dashed #d4af37;">{otp_code}</div>'
                '<p style="color: #7a6a58; font-size: 12px; margin: 16px 0 0;">This code expires in <strong>10 minutes</strong>. For your security, do not share it with anyone.</p>'
                '</div></div>'
            )
        else:
            subject = 'HTS GHOR - পাসওয়ার্ড রিসেট OTP কোড'
            plain_msg = (
                f'আসসালামু আলাইকুম {display_name},\n\n'
                f'আপনার HTS GHOR অ্যাকাউন্টের পাসওয়ার্ড রিসেট করার জন্য ৬ সংখ্যার OTP কোড হলো: {otp_code}\n\n'
                f'এই কোডটি ১০ মিনিট পর্যন্ত কার্যকর থাকবে। আপনি যদি এই অনুরোধ না করে থাকেন, তবে ইমেইলটি উপেক্ষা করুন এবং কোডটি কারো সাথে শেয়ার করবেন না।\n\n'
                f'ধন্যবাদ,\nHTS GHOR টিম'
            )
            html_msg = (
                '<div style="font-family: Arial, sans-serif; max-width: 480px; margin: 0 auto; padding: 24px; border: 1px solid #e8dfd0; border-radius: 16px; background: #faf8f5;">'
                '<div style="text-align: center; margin-bottom: 16px;">'
                '<h2 style="margin: 0; color: #8c6b1c; font-size: 22px;">HTS GHOR</h2>'
                '<p style="margin: 4px 0 0; color: #6b5a45; font-size: 13px;">পাসওয়ার্ড রিসেট ভেরিফিকেশন কোড</p>'
                '</div>'
                '<div style="background: #ffffff; border-radius: 12px; padding: 20px; border: 1px solid #e6dcc8; text-align: center;">'
                f'<p style="color: #2e2316; font-size: 14px; margin: 0 0 12px;">প্রিয় <strong>{display_name}</strong>, আপনার পাসওয়ার্ড রিসেট করার OTP কোড:</p>'
                f'<div style="display: inline-block; font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #b88e2d; background: #fbf5e6; padding: 12px 24px; border-radius: 12px; border: 1px dashed #d4af37;">{otp_code}</div>'
                '<p style="color: #7a6a58; font-size: 12px; margin: 16px 0 0;">এই কোডটি <strong>১০ মিনিট</strong> পর্যন্ত কার্যকর থাকবে। নিরাপত্তার স্বার্থে কোডটি কারো সাথে শেয়ার করবেন না।</p>'
                '</div></div>'
            )

        try:
            mail_configured = _send_transactional_email(email, subject, plain_msg, html_msg)
        except Exception as exc:
            EmailOTP.objects.filter(email__iexact=email).delete()
            return Response(
                {'detail': msg(lang, f'ইমেইলে OTP পাঠানো যায়নি। ইমেইল সেটিংস যাচাই করুন। ({exc})', f'Failed to send OTP email. Please check email settings. ({exc})')},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        if not mail_configured:
            return Response({
                'message': msg(lang, 'লোকাল ডেভ মোড: ইমেইল API/SMTP সেট না থাকায় OTP ব্যাকএন্ড কনসোলে প্রিন্ট করা হয়েছে।', 'Local dev mode: Email API/SMTP is not configured, so the OTP was printed to the backend console.'),
                'cooldown': 60,
                'smtp_configured': False,
            }, status=status.HTTP_200_OK)

        return Response({
            'message': msg(lang, f'{email} ঠিকানায় ৬ সংখ্যার OTP কোড পাঠানো হয়েছে! অনুগ্রহ করে ইনবক্স (বা Spam ফোল্ডার) চেক করুন।', f'A 6-digit OTP code has been sent to {email}. Please check your inbox (or Spam folder).'),
            'cooldown': 60,
            'smtp_configured': True,
        }, status=status.HTTP_200_OK)


class ResetPasswordWithOTPView(APIView):
    """
    Verifies the 6-digit email OTP and resets the user's password.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        def to_en_digits(val):
            if not val:
                return ''
            val = str(val).strip()
            for b, e in zip("০১২৩৪৫৬৭৮৯", "0123456789"):
                val = val.replace(b, e)
            return val

        email = str(request.data.get('email') or '').strip().lower()
        otp_code = to_en_digits(request.data.get('otp') or '')
        new_password = str(request.data.get('new_password') or '').strip()
        confirm_password = request.data.get('confirm_password')

        lang = get_request_lang(request)
        if not email or not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
            return Response(
                {'detail': msg(lang, 'অনুগ্রহ করে একটি সঠিক ইমেইল/জিমেইল ঠিকানা দিন।', 'Please provide a valid email address.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not otp_code or not re.match(r'^\d{6}$', otp_code):
            return Response(
                {'detail': msg(lang, 'অনুগ্রহ করে আপনার ইমেইলে পাঠানো ৬ সংখ্যার OTP কোডটি দিন।', 'Please enter the 6-digit OTP code sent to your email.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not new_password or len(new_password) < 6:
            return Response(
                {'detail': msg(lang, 'নতুন পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে।', 'New password must be at least 6 characters long.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        if confirm_password is not None and str(confirm_password).strip() != new_password:
            return Response(
                {'detail': msg(lang, 'নতুন পাসওয়ার্ড ও কনফার্ম পাসওয়ার্ড মেলেনি।', 'New password and confirm password do not match.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response(
                {'detail': msg(lang, 'এই ইমেইল ঠিকানায় কোনো নিবন্ধিত অ্যাকাউন্ট পাওয়া যায়নি।', 'No registered account found for this email address.')},
                status=status.HTTP_404_NOT_FOUND
            )

        if not user.is_active or (hasattr(user, 'profile') and user.profile and not user.profile.is_active):
            return Response(
                {'detail': msg(lang, 'আপনার অ্যাকাউন্টটি নিষ্ক্রিয় করা হয়েছে। অনুগ্রহ করে অ্যাডমিনের সাথে যোগাযোগ করুন।', 'Your account has been deactivated. Please contact your administrator.')},
                status=status.HTTP_403_FORBIDDEN
            )

        otp_record = EmailOTP.objects.filter(email__iexact=email).order_by('-created_at').first()
        if not otp_record:
            return Response(
                {'detail': msg(lang, 'কোনো OTP পাওয়া যায়নি। প্রথমে "OTP পাঠান" বাটনে ক্লিক করুন।', 'No OTP found. Please click "Send OTP" first.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        if timezone.now() > otp_record.expires_at:
            otp_record.delete()
            return Response(
                {'detail': msg(lang, 'OTP কোডের মেয়াদ শেষ হয়ে গেছে। নতুন OTP পাঠান।', 'OTP code has expired. Please request a new OTP.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        if otp_record.attempts >= 5:
            otp_record.delete()
            return Response(
                {'detail': msg(lang, 'অনেকবার ভুল OTP দেওয়া হয়েছে। অনুগ্রহ করে নতুন OTP পাঠান।', 'Too many incorrect OTP attempts. Please request a new OTP.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not secrets.compare_digest(otp_record.otp_code, otp_code):
            otp_record.attempts += 1
            otp_record.save(update_fields=['attempts'])
            remaining = max(0, 5 - otp_record.attempts)
            return Response(
                {'detail': msg(lang, f'ভুল OTP কোড! আপনার আরও {remaining} বার চেষ্টা করার সুযোগ আছে।', f'Incorrect OTP code! You have {remaining} attempt(s) remaining.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        otp_record.delete()
        user.set_password(new_password)
        user.save(update_fields=['password'])

        # Invalidate existing auth tokens so old sessions must re-authenticate
        Token.objects.filter(user=user).delete()

        return Response({
            'message': msg(lang, 'আপনার পাসওয়ার্ড সফলভাবে পরিবর্তন হয়েছে! এখন নতুন পাসওয়ার্ড দিয়ে লগইন করুন।', 'Your password has been reset successfully! Please log in with your new password.'),
        }, status=status.HTTP_200_OK)


class RegisterShopView(APIView):
    """
    Public self-registration endpoint: creates an isolated TenantShop with a 7-day free trial,
    default ShopSettings, and an Admin user account for the client.
    Requires valid 6-digit email OTP verification.
    """
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        business_name = str(request.data.get('business_name') or '').strip()
        owner_name = str(request.data.get('owner_name') or '').strip()
        phone = str(request.data.get('phone') or '').strip()
        email = str(request.data.get('email') or '').strip().lower()
        password = str(request.data.get('password') or '').strip()
        otp_code = str(request.data.get('otp') or '').strip()

        lang = get_request_lang(request)
        if not business_name or not owner_name or not email or not password:
            return Response(
                {'detail': msg(lang, 'দোকানের নাম, আপনার নাম, ইমেইল এবং পাসওয়ার্ড প্রদান করা আবশ্যক।', 'Shop name, your name, email, and password are required.')},
                status=status.HTTP_400_BAD_REQUEST
            )
        if len(password) < 6:
            return Response(
                {'detail': msg(lang, 'পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে।', 'Password must be at least 6 characters long.')},
                status=status.HTTP_400_BAD_REQUEST
            )
        if User.objects.filter(email__iexact=email).exists():
            return Response(
                {'detail': msg(lang, f"'{email}' ইমেইলটি ইতিমধ্যে নিবন্ধিত আছে। অনুগ্রহ করে লগইন করুন।", f"'{email}' is already registered. Please log in.")},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not otp_code or not re.match(r'^\d{6}$', otp_code):
            return Response(
                {'detail': msg(lang, 'অনুগ্রহ করে আপনার জিমেইলে পাঠানো ৬ সংখ্যার OTP কোডটি দিন।', 'Please enter the 6-digit OTP code sent to your email.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        otp_record = EmailOTP.objects.filter(email__iexact=email).order_by('-created_at').first()
        if not otp_record:
            return Response(
                {'detail': msg(lang, 'কোনো OTP পাওয়া যায়নি। প্রথমে "OTP পাঠান" বাটনে ক্লিক করুন।', 'No OTP found. Please click "Send OTP" first.')},
                status=status.HTTP_400_BAD_REQUEST
            )
        if timezone.now() > otp_record.expires_at:
            otp_record.delete()
            return Response(
                {'detail': msg(lang, 'OTP কোডের মেয়াদ শেষ হয়ে গেছে। নতুন OTP পাঠান।', 'OTP code has expired. Please request a new OTP.')},
                status=status.HTTP_400_BAD_REQUEST
            )
        if otp_record.attempts >= 5:
            otp_record.delete()
            return Response(
                {'detail': msg(lang, 'অনেকবার ভুল OTP দেওয়া হয়েছে। অনুগ্রহ করে নতুন OTP পাঠান।', 'Too many incorrect OTP attempts. Please request a new OTP.')},
                status=status.HTTP_400_BAD_REQUEST
            )
        if not secrets.compare_digest(otp_record.otp_code, otp_code):
            otp_record.attempts += 1
            otp_record.save(update_fields=['attempts'])
            remaining = max(0, 5 - otp_record.attempts)
            return Response(
                {'detail': msg(lang, f'ভুল OTP কোড! আপনার আরও {remaining} বার চেষ্টা করার সুযোগ আছে।', f'Incorrect OTP code! You have {remaining} attempt(s) remaining.')},
                status=status.HTTP_400_BAD_REQUEST
            )

        otp_record.delete()

        base_username = email.split('@')[0].replace('.', '_').replace('-', '_')
        username = base_username
        counter = 1
        while User.objects.filter(username__iexact=username).exists():
            username = f"{base_username}_{counter}"
            counter += 1

        trial_days = int(request.data.get('trial_days') or 7)
        shop = TenantShop.objects.create(
            name=business_name,
            owner_name=owner_name,
            owner_phone=phone,
            owner_email=email,
            plan_type='trial',
            is_active=True,
            trial_ends_at=timezone.now() + timedelta(days=trial_days),
        )
        ShopSettings.objects.create(
            shop=shop,
            business_name=business_name,
            phone=phone or '01700000000',
            email=email,
            default_language=lang,
            print_language=lang,
        )

        user = User.objects.create_user(
            username=username,
            email=email,
            password=password,
            first_name=owner_name,
        )
        user.is_staff = True
        user.is_superuser = False
        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.shop = shop
        profile.role = 'admin'
        profile.full_name = owner_name
        profile.phone = phone
        profile.preferred_language = lang
        profile.is_active = True
        profile.save()
        token, _ = Token.objects.get_or_create(user=user)
        return Response({
            'token': token.key,
            'user': UserSerializer(user, context={'request': request}).data,
            'message': msg(
                lang,
                f'অভিনন্দন! আপনার দোকান "{business_name}" তৈরি হয়েছে ({trial_days} দিনের ফ্রি ট্রায়াল চালু)।',
                f'Congratulations! Your shop "{business_name}" has been created ({trial_days}-day free trial active).',
            ),
        }, status=status.HTTP_201_CREATED)


class IsSuperAdminDeveloper(permissions.BasePermission):
    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and get_user_role(request.user) == 'developer'
        )


class TenantShopViewSet(viewsets.ModelViewSet):
    """
    Super Admin (Developer) Master Panel API to view all client shops,
    create new shops with an owner user, toggle active/lock, and manage trial/subscription plans.
    """
    queryset = TenantShop.objects.all().order_by('-created_at')
    serializer_class = TenantShopSerializer
    permission_classes = [IsSuperAdminDeveloper]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        name = str(request.data.get('name') or '').strip()
        owner_name = str(request.data.get('owner_name') or '').strip()
        owner_phone = str(request.data.get('owner_phone') or '').strip()
        owner_email = str(request.data.get('owner_email') or '').strip().lower()
        password = str(request.data.get('password') or '').strip()
        plan_type = str(request.data.get('plan_type') or 'trial').strip()
        trial_days = int(request.data.get('trial_days') or 7)

        if not name:
            return Response({'detail': rmsg(request, 'দোকানের নাম দিন।', 'Shop name is required.')}, status=status.HTTP_400_BAD_REQUEST)

        if owner_email and User.objects.filter(email__iexact=owner_email).exists():
            return Response({'detail': rmsg(request, f"'{owner_email}' ইমেইলটি ইতিমধ্যে ব্যবহৃত হয়েছে।", f"'{owner_email}' is already in use.")}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        trial_end = (now + timedelta(days=trial_days)) if plan_type == 'trial' else None
        sub_end = None
        if plan_type == 'monthly':
            sub_end = now + timedelta(days=30)
        elif plan_type == 'yearly':
            sub_end = now + timedelta(days=365)

        shop = TenantShop.objects.create(
            name=name,
            owner_name=owner_name,
            owner_phone=owner_phone,
            owner_email=owner_email,
            plan_type=plan_type,
            is_active=True,
            trial_ends_at=trial_end,
            subscription_ends_at=sub_end,
        )
        ShopSettings.objects.create(
            shop=shop,
            business_name=name,
            phone=owner_phone or '01700000000',
            email=owner_email or 'info@htsghor.com',
        )

        if owner_email and password:
            base_username = owner_email.split('@')[0].replace('.', '_').replace('-', '_')
            username = base_username
            counter = 1
            while User.objects.filter(username__iexact=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1
            user = User.objects.create_user(
                username=username,
                email=owner_email,
                password=password,
                first_name=owner_name or name,
            )
            user.is_staff = True
            user.save()
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.shop = shop
            profile.role = 'admin'
            profile.full_name = owner_name or name
            profile.phone = owner_phone
            profile.is_active = True
            profile.save()

        return Response(TenantShopSerializer(shop).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        shop = self.get_object()
        extend_days = request.data.get('extend_days')
        plan_type = request.data.get('plan_type')
        is_active = request.data.get('is_active')

        if is_active is not None:
            shop.is_active = bool(is_active) if not isinstance(is_active, str) else is_active.lower() in ('true', '1', 'yes')

        if plan_type in ('trial', 'monthly', 'yearly', 'lifetime'):
            shop.plan_type = plan_type
            now = timezone.now()
            if plan_type == 'monthly' and not extend_days:
                shop.subscription_ends_at = now + timedelta(days=30)
            elif plan_type == 'yearly' and not extend_days:
                shop.subscription_ends_at = now + timedelta(days=365)
            elif plan_type == 'trial' and not extend_days:
                shop.trial_ends_at = now + timedelta(days=7)

        if extend_days is not None:
            days = int(extend_days)
            now = timezone.now()
            if shop.plan_type == 'trial':
                base = shop.trial_ends_at if shop.trial_ends_at else now
                if days > 0 and base < now:
                    base = now
                shop.trial_ends_at = base + timedelta(days=days)
            else:
                base = shop.subscription_ends_at if shop.subscription_ends_at else now
                if days > 0 and base < now:
                    base = now
                shop.subscription_ends_at = base + timedelta(days=days)

        set_days = request.data.get('set_days')
        if set_days is not None:
            days = int(set_days)
            target_dt = timezone.now() + timedelta(days=days)
            if shop.plan_type == 'trial':
                shop.trial_ends_at = target_dt
            else:
                shop.subscription_ends_at = target_dt

        expiry_date = request.data.get('expiry_date')
        if expiry_date:
            from datetime import datetime
            parsed_dt = None
            try:
                parsed_dt = datetime.fromisoformat(str(expiry_date).replace('Z', '+00:00'))
                if timezone.is_naive(parsed_dt):
                    parsed_dt = timezone.make_aware(parsed_dt)
                parsed_dt = parsed_dt.replace(hour=23, minute=59, second=59)
            except Exception:
                parsed_dt = None
            if parsed_dt is not None:
                if shop.plan_type == 'trial':
                    shop.trial_ends_at = parsed_dt
                else:
                    shop.subscription_ends_at = parsed_dt

        if 'notes' in request.data:
            shop.notes = str(request.data.get('notes') or '')

        if 'discount_note' in request.data:
            shop.discount_note = str(request.data.get('discount_note') or '').strip()[:120]

        for field_name in ('custom_monthly_price', 'custom_yearly_price', 'custom_lifetime_price'):
            if field_name in request.data:
                raw_val = request.data.get(field_name)
                if raw_val in (None, '', 'null'):
                    setattr(shop, field_name, None)
                else:
                    try:
                        parsed_int = int(raw_val)
                        setattr(shop, field_name, max(0, parsed_int))
                    except (TypeError, ValueError):
                        pass

        if 'name' in request.data and str(request.data['name']).strip():
            shop.name = str(request.data['name']).strip()

        shop.save()
        return Response(TenantShopSerializer(shop).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='impersonate')
    def impersonate(self, request, pk=None):
        shop = self.get_object()
        target_profile = (
            UserProfile.objects.select_related('user')
            .filter(shop=shop, user__is_active=True)
            .order_by('id')
            .first()
        )
        if not target_profile or not target_profile.user:
            return Response(
                {'detail': rmsg(request, 'এই দোকানে প্রবেশ করার মতো কোনো সক্রিয় ইউজার পাওয়া যায়নি।', 'No active user found to access this shop.')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        target_user = target_profile.user
        token, _ = Token.objects.get_or_create(user=target_user)
        return Response(
            {
                'token': token.key,
                'user': UserSerializer(target_user, context={'request': request}).data,
            },
            status=status.HTTP_200_OK,
        )


class BackupTriggerView(APIView):
    """
    On-demand database backup trigger to Google Drive.
    Only accessible by Admin/Superuser.
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminUserOnly]

    def post(self, request):
        from .backup_utils import perform_full_backup_to_gdrive
        result = perform_full_backup_to_gdrive()
        if result.get("status") == "success":
            return Response(result, status=status.HTTP_200_OK)
        return Response(result, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class BackupStatusView(APIView):
    """
    Returns current configuration status of automated backup.
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminUserOnly]

    def get(self, request):
        import os
        folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
        has_sa_json = bool(os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip())
        has_sa_file = bool(os.environ.get("GDRIVE_SERVICE_ACCOUNT_FILE", "").strip())
        auto_enabled = os.environ.get("ENABLE_AUTO_BACKUP", "").lower() == "true"
        backup_time = os.environ.get("BACKUP_TIME_DHAKA", "00:00")
        tz = os.environ.get("BACKUP_TIMEZONE", "Asia/Dhaka")
        retention = os.environ.get("BACKUP_RETENTION_DAYS", "30")

        return Response({
            "auto_backup_enabled": auto_enabled,
            "folder_id_configured": bool(folder_id),
            "folder_id": folder_id,
            "credentials_configured": has_sa_json or has_sa_file,
            "backup_time": f"{backup_time} ({tz})",
            "retention_days": retention,
            "ready": auto_enabled and bool(folder_id) and (has_sa_json or has_sa_file)
        })


class SyncHasanahSubscriptionView(APIView):
    """
    Syncs an approved Hasanah Pay subscription back to the current user's TenantShop
    so plan_type, subscription_ends_at, and days_remaining reflect the approved plan.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from datetime import datetime, timedelta, timezone as dt_timezone

        profile = getattr(request.user, 'profile', None)
        shop = getattr(profile, 'shop', None) if profile else None
        if not shop:
            return Response({'detail': 'No shop associated with this account.'}, status=status.HTTP_400_BAD_REQUEST)

        plan_type = str(request.data.get('plan_type') or '').strip().lower()
        if plan_type not in ('monthly', 'yearly', 'lifetime'):
            return Response({'detail': 'Invalid plan_type.'}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        target_end = None
        next_due_ms = request.data.get('next_due_date_ms')
        if next_due_ms:
            try:
                parsed_dt = datetime.fromtimestamp(float(next_due_ms) / 1000.0, tz=dt_timezone.utc)
                if parsed_dt > now:
                    target_end = parsed_dt
            except Exception:
                target_end = None

        if target_end is None:
            if plan_type == 'lifetime':
                target_end = now + timedelta(days=36500)
            elif plan_type == 'yearly':
                target_end = now + timedelta(days=365)
            else:
                target_end = now + timedelta(days=30)

        shop.plan_type = plan_type
        shop.subscription_ends_at = target_end
        shop.is_active = True
        shop.save(update_fields=['plan_type', 'subscription_ends_at', 'is_active'])

        return Response(TenantShopSerializer(shop).data, status=status.HTTP_200_OK)


DEFAULT_SUBSCRIPTION_PLANS = {
    'monthly': {
        'price': 1500,
        'enabled': True,
        'title': 'মাসিক প্ল্যান (Monthly)',
        'subtitle': 'প্রতি মাসে রিনিউ করুন',
        'badge': '',
        'features': [
            'সম্পূর্ণ HTS GHOR ERP অ্যাক্সেস',
            'বিক্রয়, ক্রয়, স্টক ও বাকি খাতা',
            'অটো SMS ও WhatsApp লেজার',
            '২৪/৭ অনলাইন সাপোর্ট',
        ],
    },
    'yearly': {
        'price': 15000,
        'enabled': True,
        'title': 'বাৎসরিক প্ল্যান (Yearly)',
        'subtitle': '১ বছরের জন্য সাশ্রয়ী প্যাকেজ',
        'badge': 'জনপ্রিয়',
        'features': [
            '১ বছরের সম্পূর্ণ ERP অ্যাক্সেস',
            'সব রিপোর্ট, প্রিন্ট মেমো ও ব্যাকআপ',
            'HTS Assistant AI সহায়িকা',
            'প্রায় ২ মাসের খরচ সাশ্রয়',
        ],
    },
    'lifetime': {
        'price': 45000,
        'enabled': True,
        'title': 'লাইফটাইম প্ল্যান (Lifetime)',
        'subtitle': 'একবার পেমেন্ট, আজীবন ব্যবহার',
        'badge': 'সেরা ভ্যালু',
        'features': [
            'আজীবন ERP লাইসেন্স (কোনো মাসিক ফি নেই)',
            'সকল ভবিষ্যৎ আপডেট ফ্রি',
            'প্রায়োরিটি টেকনিক্যাল সাপোর্ট',
            'আনলিমিটেড ইনভয়েস ও কাস্টমার',
        ],
    },
}


class SubscriptionPlanConfigView(APIView):
    """
    GET: Any authenticated user can read ERP subscription plan pricing & copy.
    PUT/PATCH: Only Developer (Super Admin) can update plan pricing & copy.
    """
    permission_classes = [permissions.IsAuthenticated]

    def _merged_config(self, raw):
        merged = {}
        data = raw if isinstance(raw, dict) else {}
        for key, defaults in DEFAULT_SUBSCRIPTION_PLANS.items():
            item = data.get(key) if isinstance(data.get(key), dict) else {}
            features = item.get('features')
            if not isinstance(features, list):
                features = defaults['features']
            merged[key] = {
                'price': int(item.get('price') if item.get('price') is not None else defaults['price']),
                'enabled': bool(item.get('enabled') if item.get('enabled') is not None else defaults['enabled']),
                'title': str(item.get('title') or defaults['title']),
                'subtitle': str(item.get('subtitle') or defaults['subtitle']),
                'badge': str(item.get('badge') if item.get('badge') is not None else defaults['badge']),
                'features': [str(f).strip() for f in features if str(f).strip()],
            }
        return merged

    def get(self, request):
        from .models import SubscriptionPlanConfig
        try:
            obj = SubscriptionPlanConfig.objects.order_by('-id').first()
            return Response(self._merged_config(obj.config if obj else {}), status=status.HTTP_200_OK)
        except Exception:
            return Response(self._merged_config({}), status=status.HTTP_200_OK)

    def put(self, request):
        return self._save(request)

    def patch(self, request):
        return self._save(request)

    def _save(self, request):
        if get_user_role(request.user) != 'developer':
            return Response({'detail': rmsg(request, 'শুধুমাত্র ডেভেলপার এই সেটিংস পরিবর্তন করতে পারবেন।', 'Only Developer can modify these settings.')}, status=status.HTTP_403_FORBIDDEN)
        from .models import SubscriptionPlanConfig
        merged = self._merged_config(request.data)
        obj = SubscriptionPlanConfig.objects.order_by('-id').first()
        if obj is None:
            obj = SubscriptionPlanConfig.objects.create(config=merged)
        else:
            obj.config = merged
            obj.save(update_fields=['config', 'updated_at'])
        return Response(merged, status=status.HTTP_200_OK)


class AssistantLiveContextView(APIView):
    """
    Strictly tenant-isolated live business snapshot for the HTS ERP AI Assistant.
    Resolves the shop exclusively from the authenticated user's token via get_request_shop(request).
    Never trusts any client-supplied shop_id for non-developer users, and masks cost/profit data
    for non-admin/non-developer roles.
    """
    permission_classes = [permissions.IsAuthenticated, RoleBasedAccessPermission]

    def _to_float(self, val):
        try:
            return round(float(val or 0), 2)
        except (TypeError, ValueError):
            return 0.0

    def _extract_keywords(self, raw_query):
        if not raw_query:
            return []
        stop_words = {
            'আজকে', 'আজকের', 'আজ', 'মোট', 'কত', 'টাকা', 'বাকি', 'আদায়', 'আদায়',
            'বিক্রি', 'বিক্রয়', 'বিক্রয়', 'স্টক', 'কম', 'আছে', 'কোন', 'কোনো', 'কার',
            'কাছে', 'সবচেয়ে', 'সবচেয়ে', 'বেশি', 'খরচ', 'কাস্টমার', 'সাপ্লায়ার', 'সাপ্লায়ার',
            'পণ্য', 'পণ্যের', 'হিসাব', 'দেখাও', 'বলো', 'বলেন', 'কি', 'কী', 'এবং', 'ও',
            'today', 'total', 'how', 'much', 'many', 'stock', 'low', 'due', 'dues',
            'sales', 'sale', 'expense', 'customer', 'supplier', 'product', 'show', 'list',
        }
        tokens = re.findall(r'[\w\u0980-\u09FF]+', raw_query.lower())
        keywords = []
        for tok in tokens:
            if len(tok) >= 2 and tok not in stop_words and tok not in keywords:
                keywords.append(tok)
            if len(keywords) >= 5:
                break
        return keywords

    def get(self, request):
        role = get_user_role(request.user)
        shop = get_request_shop(request)

        # Strict isolation: never aggregate across multiple tenants
        if shop is None:
            return Response({
                'scoped': False,
                'role': role,
                'message': rmsg(request, 'কোনো নির্দিষ্ট দোকান নির্বাচিত নেই।', 'No specific shop is selected.'),
            }, status=status.HTTP_200_OK)

        can_see_cost_data = role in ('developer', 'admin')

        now = timezone.localtime(timezone.now())
        today = now.date()
        start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        # All querysets strictly scoped to this single tenant shop
        tx_base = (
            Transaction.objects.filter(shop=shop)
            .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
            .exclude(notes__contains='isHistoricalLedger')
        )
        party_base = Party.objects.filter(shop=shop)
        prod_base = Product.objects.filter(shop=shop)
        exp_base = Expense.objects.filter(shop=shop)
        bank_base = Bank.objects.filter(shop=shop)
        hawlat_base = Hawlat.objects.filter(shop=shop, is_settled=False)

        # Today's aggregates
        today_tx = tx_base.filter(created_at__gte=start_of_today)
        today_sales_agg = today_tx.filter(transaction_type='sale').aggregate(
            total=Sum('total_amount'),
            paid=Sum('paid_amount'),
            due=Sum('due_amount'),
            count=Count('id'),
        )
        today_payment_in = today_tx.filter(transaction_type='payment_in').aggregate(
            total=Sum('paid_amount'), count=Count('id')
        )
        today_payment_out = today_tx.filter(transaction_type='payment_out').aggregate(
            total=Sum('paid_amount')
        )['total']
        today_purchases = today_tx.filter(transaction_type='purchase').aggregate(
            total=Sum('total_amount')
        )['total']
        today_expenses = exp_base.filter(date=today).aggregate(total=Sum('amount'))['total']

        # Month's aggregates
        month_tx = tx_base.filter(created_at__gte=start_of_month)
        month_sales = month_tx.filter(transaction_type='sale').aggregate(
            total=Sum('total_amount'),
            paid=Sum('paid_amount'),
            count=Count('id'),
        )
        month_payment_in = month_tx.filter(transaction_type='payment_in').aggregate(
            total=Sum('paid_amount')
        )['total']
        month_purchases = month_tx.filter(transaction_type='purchase').aggregate(
            total=Sum('total_amount')
        )['total']
        month_expenses = exp_base.filter(date__gte=start_of_month.date()).aggregate(
            total=Sum('amount')
        )['total']

        # Dues, payables, banks, hawlats
        customer_due_total = party_base.filter(party_type__in=['customer', 'both']).aggregate(
            total=Sum('total_due')
        )['total']
        customer_advance_total = party_base.filter(party_type__in=['customer', 'both']).aggregate(
            total=Sum('advance_balance')
        )['total']
        supplier_due_total = party_base.filter(party_type__in=['supplier', 'both']).aggregate(
            total=Sum('total_due')
        )['total']
        unsettled_hawlat_total = hawlat_base.aggregate(total=Sum('amount'))['total']

        top_due_customers = [
            {
                'name': p.name,
                'phone': p.phone,
                'due': self._to_float(p.total_due),
                'credit_limit': self._to_float(p.credit_limit),
            }
            for p in party_base.filter(party_type__in=['customer', 'both'], total_due__gt=0)
            .order_by('-total_due')[:8]
        ]

        banks = [
            {
                'name': b.name,
                'balance': self._to_float(b.balance),
            }
            for b in bank_base.order_by('-balance')[:10]
        ]

        # Pending cheques due within next 7 days (including overdue)
        upcoming_cheque_cutoff = today + timedelta(days=7)
        pending_cheques = [
            {
                'invoice_no': c.invoice_no,
                'party_name': c.party_name or (c.party.name if c.party else ''),
                'amount': self._to_float(c.paid_amount or c.total_amount),
                'due_date': str(c.cheque_due_date) if c.cheque_due_date else None,
            }
            for c in tx_base.filter(
                payment_method='cheque',
                cheque_status='pending',
                cheque_due_date__isnull=False,
                cheque_due_date__lte=upcoming_cheque_cutoff,
            ).order_by('cheque_due_date')[:6]
        ]

        # Inventory summary & low stock
        total_products = prod_base.count()
        out_of_stock_count = prod_base.filter(stock__lte=0).count()
        low_stock_qs = prod_base.filter(stock__lte=F('min_stock')).order_by('stock')
        low_stock_count = low_stock_qs.count()
        low_stock_items = [
            {
                'name': item.name,
                'stock': self._to_float(item.stock),
                'min_stock': self._to_float(item.min_stock),
                'unit': item.unit,
                'sell_price': self._to_float(item.sell_price),
            }
            for item in low_stock_qs[:12]
        ]

        # Optional targeted lookup within THIS shop based on user's question
        raw_q = (request.query_params.get('q') or '').strip()
        keywords = self._extract_keywords(raw_q)
        matched_products = []
        matched_parties = []

        if keywords:
            prod_q = Q()
            party_q = Q()
            for kw in keywords:
                prod_q |= Q(name__icontains=kw) | Q(brand__icontains=kw) | Q(category_name__icontains=kw) | Q(sku__icontains=kw)
                party_q |= Q(name__icontains=kw) | Q(business_name__icontains=kw) | Q(phone__icontains=kw)

            for p in prod_base.filter(prod_q).order_by('-stock')[:10]:
                entry = {
                    'name': p.name,
                    'brand': p.brand or '',
                    'stock': self._to_float(p.stock),
                    'unit': p.unit,
                    'sell_price': self._to_float(p.sell_price),
                }
                if can_see_cost_data:
                    entry['purchase_price'] = self._to_float(p.purchase_price)
                matched_products.append(entry)

            for pt in party_base.filter(party_q).order_by('-total_due')[:8]:
                matched_parties.append({
                    'name': pt.name,
                    'type': pt.party_type,
                    'phone': pt.phone,
                    'due': self._to_float(pt.total_due),
                    'advance': self._to_float(pt.advance_balance),
                    'credit_limit': self._to_float(pt.credit_limit),
                })

        shop_settings = ShopSettings.objects.filter(shop=shop).first()
        shop_display_name = (shop_settings.business_name if shop_settings and shop_settings.business_name else shop.name)
        currency = (shop_settings.currency if shop_settings and shop_settings.currency else '৳')

        payload = {
            'scoped': True,
            'shop_name': shop_display_name,
            'currency': currency,
            'role': role,
            'today_date': str(today),
            'today': {
                'sales_total': self._to_float(today_sales_agg['total']),
                'sales_paid': self._to_float(today_sales_agg['paid']),
                'sales_due': self._to_float(today_sales_agg['due']),
                'sales_count': today_sales_agg['count'] or 0,
                'due_collection_payment_in': self._to_float(today_payment_in['total']),
                'due_collection_count': today_payment_in['count'] or 0,
                'payment_out': self._to_float(today_payment_out),
                'purchases_total': self._to_float(today_purchases),
                'expenses_total': self._to_float(today_expenses),
            },
            'this_month': {
                'sales_total': self._to_float(month_sales['total']),
                'sales_paid': self._to_float(month_sales['paid']),
                'sales_count': month_sales['count'] or 0,
                'due_collection_payment_in': self._to_float(month_payment_in),
                'purchases_total': self._to_float(month_purchases),
                'expenses_total': self._to_float(month_expenses),
            },
            'balances': {
                'customer_total_due': self._to_float(customer_due_total),
                'customer_total_advance': self._to_float(customer_advance_total),
                'supplier_total_due': self._to_float(supplier_due_total),
                'unsettled_hawlat_total': self._to_float(unsettled_hawlat_total),
                'banks': banks,
                'top_due_customers': top_due_customers,
                'upcoming_pending_cheques': pending_cheques,
            },
            'inventory': {
                'total_products': total_products,
                'out_of_stock_count': out_of_stock_count,
                'low_stock_count': low_stock_count,
                'low_stock_items': low_stock_items,
            },
            'matched_products': matched_products,
            'matched_parties': matched_parties,
        }

        if can_see_cost_data:
            stock_value = sum(
                self._to_float(p.stock) * self._to_float(p.purchase_price)
                for p in prod_base.only('stock', 'purchase_price')
                if p.stock and p.stock > 0
            )
            payload['inventory']['estimated_stock_value'] = round(stock_value, 2)

        return Response(payload, status=status.HTTP_200_OK)


def _generate_portal_password():
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return 'HTS' + ''.join(secrets.choice(alphabet) for _ in range(5))


def _send_portal_credentials_email_async(to_email, party_name, portal_label, shop_name, password=None, is_existing_account=False):
    def _worker():
        try:
            safe_name = html.escape(party_name or 'সম্মানিত গ্রাহক')
            safe_shop = html.escape(shop_name or 'HTS GHOR')
            safe_portal = html.escape(portal_label)
            safe_email = html.escape(to_email)

            if password:
                safe_pass = html.escape(password)
                subject = f'{shop_name} — আপনার {portal_label} লগইন তথ্য (HTS GHOR)'
                plain_msg = (
                    f'প্রিয় {party_name},\n\n'
                    f'{shop_name}-এর {portal_label} অ্যাকাউন্ট তৈরি করা হয়েছে।\n'
                    f'আপনার লগইন তথ্য:\n'
                    f'জিমেইল: {to_email}\n'
                    f'পাসওয়ার্ড: {password}\n\n'
                    f'লগইন করার পর প্রোফাইল থেকে যেকোনো সময় পাসওয়ার্ড পরিবর্তন করে নিতে পারবেন।\n'
                    f'ধন্যবাদ,\n{shop_name} (HTS GHOR)'
                )
                html_msg = (
                    f'<div style="font-family:Segoe UI,Arial,sans-serif;max-width:540px;margin:0 auto;padding:24px;border:1px solid #e6dcc8;border-radius:16px;background:#ffffff;color:#2e2316;">'
                    f'<h2 style="margin:0 0 8px;color:#0f293a;">{safe_shop}</h2>'
                    f'<p style="margin:0 0 16px;font-size:13px;color:#9a741c;font-weight:bold;">{safe_portal} অ্যাক্সেস</p>'
                    f'<p style="font-size:14px;line-height:1.6;">প্রিয় <strong>{safe_name}</strong>,<br/>'
                    f'{safe_shop}-এর <strong>{safe_portal}</strong>-এ আপনার অ্যাকাউন্ট চালু করা হয়েছে। নিচের তথ্য দিয়ে আপনি সরাসরি লগইন করে আপনার হিসাব, চালান ও লেজার দেখতে পারবেন:</p>'
                    f'<div style="background:#faf8f5;border:1px solid #e6dcc8;border-radius:12px;padding:16px;margin:16px 0;">'
                    f'<p style="margin:0 0 8px;font-size:14px;"><strong>জিমেইল (Login ID):</strong> {safe_email}</p>'
                    f'<p style="margin:0;font-size:16px;"><strong>পাসওয়ার্ড:</strong> <span style="background:#0f293a;color:#fde68a;padding:4px 10px;border-radius:6px;letter-spacing:1px;font-family:monospace;">{safe_pass}</span></p>'
                    f'</div>'
                    f'<p style="font-size:13px;color:#5c4c3a;">নিরাপত্তার জন্য লগইন করার পর পোর্টাল থেকেই নিজের পছন্দের পাসওয়ার্ড সেট করে নিতে পারবেন।</p>'
                    f'<hr style="border:none;border-top:1px solid #eee;margin:18px 0;"/>'
                    f'<p style="font-size:12px;color:#8c7a65;margin:0;">Powered by HTS GHOR ERP</p>'
                    f'</div>'
                )
            else:
                subject = f'{shop_name} — আপনার {portal_label} যুক্ত করা হয়েছে (HTS GHOR)'
                plain_msg = (
                    f'প্রিয় {party_name},\n\n'
                    f'আপনার বিদ্যমান HTS GHOR অ্যাকাউন্ট ({to_email})-এর সাথে {shop_name}-এর {portal_label} যুক্ত করা হয়েছে। '
                    f'আপনার আগের পাসওয়ার্ড দিয়েই লগইন করে হিসাব দেখতে পারবেন।\n\nধন্যবাদ,\n{shop_name}'
                )
                html_msg = (
                    f'<div style="font-family:Segoe UI,Arial,sans-serif;max-width:540px;margin:0 auto;padding:24px;border:1px solid #e6dcc8;border-radius:16px;background:#ffffff;color:#2e2316;">'
                    f'<h2 style="margin:0 0 8px;color:#0f293a;">{safe_shop}</h2>'
                    f'<p style="font-size:14px;line-height:1.6;">প্রিয় <strong>{safe_name}</strong>,<br/>'
                    f'আপনার বিদ্যমান HTS GHOR অ্যাকাউন্ট (<strong>{safe_email}</strong>)-এর সাথে <strong>{safe_shop}</strong>-এর {safe_portal} যুক্ত করা হয়েছে। আপনার আগের পাসওয়ার্ড দিয়েই লগইন করে হিসাব দেখতে পারবেন।</p>'
                    f'<p style="font-size:12px;color:#8c7a65;margin-top:16px;">Powered by HTS GHOR ERP</p>'
                    f'</div>'
                )

            _send_transactional_email(to_email, subject, plain_msg, html_msg)
        except Exception as exc:
            logger.warning('Portal credential email failed for %s: %s', to_email, exc)

    threading.Thread(target=_worker, daemon=True).start()


def _provision_party_portal_account(party, force_reset=False, lang='bn'):
    """
    Automatically provisions a read-only customer/engineer portal User account when a Party
    has an email address, and emails the auto-generated password.
    Never modifies or resets existing ERP staff/admin/manager/developer accounts.
    """
    lang = 'en' if str(lang or '').lower().startswith('en') else 'bn'
    if not party or party.party_type not in ('customer', 'both', 'engineer'):
        return {'ok': False, 'message': msg(lang, 'এই পার্টির জন্য পোর্টাল প্রযোজ্য নয়।', 'Portal access is not applicable for this party.')}

    email = (party.email or '').strip().lower()
    if not email or '@' not in email:
        return {'ok': False, 'message': msg(lang, 'বৈধ ইমেইল পাওয়া যায়নি।', 'No valid email address found.')}

    target_role = 'engineer' if party.party_type == 'engineer' else 'customer'
    portal_label = (
        msg(lang, 'ইঞ্জিনিয়ার পোর্টাল', 'Engineer Portal')
        if target_role == 'engineer'
        else msg(lang, 'কাস্টমার পোর্টাল', 'Customer Portal')
    )

    shop = party.shop
    shop_settings = ShopSettings.objects.filter(shop=shop).first() if shop else None
    shop_name = (shop_settings.business_name if shop_settings and shop_settings.business_name else (shop.name if shop else 'HTS GHOR'))

    existing_user = User.objects.filter(email__iexact=email).first()

    if existing_user:
        existing_role = get_user_role(existing_user)
        # Never touch existing ERP internal accounts (developer/admin/manager/staff)
        if existing_role not in ('customer', 'engineer'):
            return {
                'ok': False,
                'message': msg(
                    lang,
                    'এই জিমেইলটি ইতিমধ্যে একটি ERP অ্যাডমিন/স্টাফ অ্যাকাউন্ট হিসেবে ব্যবহৃত হচ্ছে।',
                    'This email is already used by an ERP Admin/Staff account.',
                ),
            }

        if force_reset:
            raw_password = _generate_portal_password()
            existing_user.set_password(raw_password)
            existing_user.is_active = True
            existing_user.save(update_fields=['password', 'is_active'])
            profile, _ = UserProfile.objects.get_or_create(user=existing_user)
            profile.is_active = True
            if not profile.full_name:
                profile.full_name = party.name
            profile.save(update_fields=['is_active', 'full_name'])
            _send_portal_credentials_email_async(email, party.name, portal_label, shop_name, password=raw_password)
            return {'ok': True, 'message': msg(lang, f'{email}-এ নতুন পোর্টাল পাসওয়ার্ড পাঠানো হয়েছে।', f'A new portal password has been sent to {email}.')}

        _send_portal_credentials_email_async(email, party.name, portal_label, shop_name, password=None, is_existing_account=True)
        return {'ok': True, 'message': msg(lang, f'{email}-এ পোর্টাল নোটিফিকেশন পাঠানো হয়েছে।', f'Portal notification has been sent to {email}.')}

    # Create brand new portal user with auto-generated password
    raw_password = _generate_portal_password()
    base_username = email[:140]
    username = base_username
    suffix = 1
    while User.objects.filter(username__iexact=username).exists():
        username = f'{base_username[:130]}_{suffix}'
        suffix += 1

    new_user = User.objects.create_user(
        username=username,
        email=email,
        password=raw_password,
        first_name=(party.name or '')[:30],
    )
    profile, _ = UserProfile.objects.get_or_create(user=new_user)
    profile.role = target_role
    profile.shop = shop
    profile.full_name = party.name
    profile.phone = party.phone
    profile.is_active = True
    profile.save()

    _send_portal_credentials_email_async(email, party.name, portal_label, shop_name, password=raw_password)
    return {'ok': True, 'message': msg(lang, f'{email}-এ অটো-জেনারেটেড পাসওয়ার্ড পাঠানো হয়েছে।', f'Auto-generated portal password has been sent to {email}.')}


class PortalMeView(APIView):
    """
    Dedicated read-only Customer & Engineer Portal endpoint.
    Strictly scoped to Party records matching the authenticated user's email.
    Never exposes shop purchase costs, profit margins, bank balances, or other parties' data.
    """
    permission_classes = [permissions.IsAuthenticated]

    BN_MONTHS = {
        1: 'জানু', 2: 'ফেব্রু', 3: 'মার্চ', 4: 'এপ্রিল',
        5: 'মে', 6: 'জুন', 7: 'জুলাই', 8: 'আগস্ট',
        9: 'সেপ্টে', 10: 'অক্টো', 11: 'নভে', 12: 'ডিসে',
    }
    EN_MONTHS = {
        1: 'Jan', 2: 'Feb', 3: 'Mar', 4: 'Apr',
        5: 'May', 6: 'Jun', 7: 'Jul', 8: 'Aug',
        9: 'Sep', 10: 'Oct', 11: 'Nov', 12: 'Dec',
    }

    def _to_float(self, val):
        try:
            return round(float(val or 0), 2)
        except (TypeError, ValueError):
            return 0.0

    def _parse_json_meta(self, raw_text):
        if not raw_text:
            return {}
        import json as _json
        try:
            parsed = _json.loads(raw_text)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _safe_note(self, raw_text):
        if not raw_text:
            return ''
        trimmed = raw_text.strip()
        if trimmed.startswith('{') or trimmed.startswith('['):
            return ''
        return trimmed

    def _classify_material(self, product_name, unit, quantity):
        name_l = (product_name or '').lower()
        unit_l = (unit or '').lower()
        qty = self._to_float(quantity)
        # Cement detection
        if 'বস্তা' in unit_l or 'bag' in unit_l or 'সিমেন্ট' in name_l or 'cement' in name_l:
            return ('cement', qty)
        # Rod detection
        if (
            'কেজি' in unit_l or 'kg' in unit_l or 'টন' in unit_l or 'ton' in unit_l
            or 'রড' in name_l or 'rod' in name_l or 'bsrm' in name_l or 'aks' in name_l
            or 'ksrm' in name_l or 'gsrm' in name_l or 'steel' in name_l or 'mm' in name_l
        ):
            if 'টন' in unit_l or 'ton' in unit_l:
                return ('rod', round(qty * 1000.0, 2))
            return ('rod', qty)
        return ('other', qty)

    def _last_six_month_keys(self, lang='bn'):
        now = timezone.localtime(timezone.now())
        y, m = now.year, now.month
        keys = []
        for _ in range(6):
            keys.append((y, m))
            m -= 1
            if m == 0:
                m = 12
                y -= 1
        keys.reverse()
        month_map = self.EN_MONTHS if lang == 'en' else self.BN_MONTHS
        return [
            (f'{yr:04d}-{mo:02d}', f'{month_map.get(mo, str(mo))} {str(yr)[2:]}')
            for yr, mo in keys
        ]

    def get(self, request):
        lang = get_request_lang(request)
        user = request.user
        email = (user.email or '').strip().lower()
        if not email:
            return Response({'profiles': [], 'email': ''}, status=status.HTTP_200_OK)

        parties = (
            Party.objects.filter(email__iexact=email, party_type__in=['customer', 'both', 'engineer'])
            .select_related('shop')
            .prefetch_related('sites')
            .order_by('-created_at')
        )

        month_slots = self._last_six_month_keys(lang=lang)
        profiles_payload = []

        for party in parties:
            shop = party.shop
            if shop and not shop.is_active:
                continue

            shop_settings = ShopSettings.objects.filter(shop=shop).first() if shop else None
            # Public payment accounts only (never expose balance)
            bank_accounts = []
            if shop:
                for b in Bank.objects.filter(shop=shop).order_by('id'):
                    if b.account_number or b.bank_name or b.name:
                        bank_accounts.append({
                            'name': b.name or '',
                            'bank_name': b.bank_name or '',
                            'account_number': b.account_number or '',
                            'branch': b.branch or '',
                        })

            shop_info = {
                'id': shop.id if shop else None,
                'business_name': (shop_settings.business_name if shop_settings and shop_settings.business_name else (shop.name if shop else 'HTS GHOR')),
                'phone': (shop_settings.phone if shop_settings else ''),
                'address': (shop_settings.address if shop_settings else ''),
                'logo_url': (shop_settings.logo_url if shop_settings else None),
                'currency': (shop_settings.currency if shop_settings and shop_settings.currency else '৳'),
                'receipt_footer': (shop_settings.receipt_footer if shop_settings and shop_settings.receipt_footer else msg(lang, 'ধন্যবাদ, আবার আসবেন!', 'Thank you, please visit again!')),
                'bank_accounts': bank_accounts,
            }

            if party.party_type == 'engineer':
                # Engineer Portal Profile
                note_meta = self._parse_json_meta(party.note)
                rod_rate = self._to_float(note_meta.get('rodCommissionRate'))
                cement_rate = self._to_float(note_meta.get('cementCommissionRate'))

                sales_qs = (
                    Transaction.objects.filter(shop=shop, transaction_type='sale')
                    .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
                    .exclude(notes__contains='isHistoricalLedger')
                    .order_by('-created_at')
                )

                commission_entries = []
                total_earned = 0.0
                total_rod_kg = 0.0
                total_cement_bags = 0.0
                monthly_map = {
                    mk: {'month': mk, 'label': lbl, 'commission': 0.0, 'payout': 0.0, 'rod_kg': 0.0, 'cement_bags': 0.0}
                    for mk, lbl in month_slots
                }
                client_map = {}
                unique_clients = set()
                unique_sites = set()

                for tx in sales_qs:
                    meta = self._parse_json_meta(tx.notes)
                    eng_id = meta.get('engineerId') or meta.get('selectedEngineerId')
                    if eng_id is None or str(eng_id) != str(party.id):
                        continue
                    comm = self._to_float(meta.get('engineerTotalCommission'))
                    r_kg = self._to_float(meta.get('engineerRodKg'))
                    r_rate = self._to_float(meta.get('engineerRodRate'))
                    c_bag = self._to_float(meta.get('engineerCementBags'))
                    c_rate = self._to_float(meta.get('engineerCementRate'))
                    if comm <= 0:
                        comm = round((r_kg * r_rate) + (c_bag * c_rate), 2)

                    total_earned = round(total_earned + comm, 2)
                    total_rod_kg = round(total_rod_kg + r_kg, 2)
                    total_cement_bags = round(total_cement_bags + c_bag, 2)

                    local_dt = timezone.localtime(tx.created_at)
                    mk = local_dt.strftime('%Y-%m')
                    if mk in monthly_map:
                        monthly_map[mk]['commission'] = round(monthly_map[mk]['commission'] + comm, 2)
                        monthly_map[mk]['rod_kg'] = round(monthly_map[mk]['rod_kg'] + r_kg, 2)
                        monthly_map[mk]['cement_bags'] = round(monthly_map[mk]['cement_bags'] + c_bag, 2)

                    cust_name = (tx.party_name or (tx.party.name if tx.party else '') or msg(lang, 'সাধারণ গ্রাহক', 'Walk-in Customer')).strip()
                    s_name = (tx.site_name or '').strip()
                    unique_clients.add(cust_name)
                    if s_name:
                        unique_sites.add(f'{cust_name}::{s_name}')

                    ckey = (cust_name, s_name)
                    if ckey not in client_map:
                        client_map[ckey] = {
                            'customer_name': cust_name,
                            'site_name': s_name,
                            'sales_count': 0,
                            'rod_kg': 0.0,
                            'cement_bags': 0.0,
                            'commission': 0.0,
                        }
                    client_map[ckey]['sales_count'] += 1
                    client_map[ckey]['rod_kg'] = round(client_map[ckey]['rod_kg'] + r_kg, 2)
                    client_map[ckey]['cement_bags'] = round(client_map[ckey]['cement_bags'] + c_bag, 2)
                    client_map[ckey]['commission'] = round(client_map[ckey]['commission'] + comm, 2)

                    commission_entries.append({
                        'id': tx.id,
                        'invoice_no': tx.invoice_no,
                        'date': local_dt.strftime('%Y-%m-%d'),
                        'customer_name': cust_name,
                        'site_name': s_name,
                        'rod_kg': r_kg,
                        'rod_rate': r_rate,
                        'cement_bags': c_bag,
                        'cement_rate': c_rate,
                        'commission': comm,
                    })

                payout_qs = (
                    Transaction.objects.filter(shop=shop, party=party, transaction_type='payment_out')
                    .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
                    .order_by('-created_at')
                )
                payouts = []
                total_paid = 0.0
                for ptx in payout_qs:
                    amt = self._to_float(ptx.paid_amount or ptx.total_amount)
                    total_paid = round(total_paid + amt, 2)
                    local_dt = timezone.localtime(ptx.created_at)
                    mk = local_dt.strftime('%Y-%m')
                    if mk in monthly_map:
                        monthly_map[mk]['payout'] = round(monthly_map[mk]['payout'] + amt, 2)
                    payouts.append({
                        'id': ptx.id,
                        'invoice_no': ptx.invoice_no,
                        'date': local_dt.strftime('%Y-%m-%d'),
                        'amount': amt,
                        'payment_method': ptx.payment_method,
                        'note': self._safe_note(ptx.notes),
                    })

                client_breakdown = sorted(
                    client_map.values(),
                    key=lambda x: x['commission'],
                    reverse=True,
                )

                profiles_payload.append({
                    'portal_type': 'engineer',
                    'party_id': party.id,
                    'name': party.name,
                    'phone': party.phone,
                    'email': party.email,
                    'address': party.address or '',
                    'shop': shop_info,
                    'summary': {
                        'rod_commission_rate': rod_rate,
                        'cement_commission_rate': cement_rate,
                        'total_commission_earned': round(total_earned, 2),
                        'total_commission_paid': round(total_paid, 2),
                        'commission_due': round(total_earned - total_paid, 2),
                        'total_rod_kg': round(total_rod_kg, 2),
                        'total_cement_bags': round(total_cement_bags, 2),
                        'total_referred_sales_count': len(commission_entries),
                        'active_clients_count': len(unique_clients),
                        'active_sites_count': len(unique_sites),
                    },
                    'monthly_trend': [monthly_map[mk] for mk, _ in month_slots],
                    'client_breakdown': client_breakdown[:30],
                    'commission_entries': commission_entries[:150],
                    'payouts': payouts[:150],
                })
            else:
                # Customer Portal Profile
                site_map = {}
                sites = []
                for s in party.sites.all():
                    site_obj = {
                        'id': s.id,
                        'name': s.name,
                        'address': s.address,
                        'contact_person': s.contact_person,
                        'contact_phone': s.contact_phone,
                    }
                    sites.append(site_obj)
                    site_map[s.id] = {
                        **site_obj,
                        'total_sales': 0.0,
                        'total_paid': 0.0,
                        'total_due': 0.0,
                        'tx_count': 0,
                        'rod_kg': 0.0,
                        'cement_bags': 0.0,
                    }

                tx_qs = (
                    Transaction.objects.filter(
                        shop=shop,
                        party=party,
                        transaction_type__in=['sale', 'sale_return', 'payment_in'],
                    )
                    .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
                    .prefetch_related('items')
                    .order_by('-created_at')
                )

                transactions_list = []
                pending_cheques = []
                total_paid_sum = 0.0
                total_rod_kg = 0.0
                total_cement_bags = 0.0
                total_other_items = 0
                total_invoices = 0
                monthly_map = {
                    mk: {'month': mk, 'label': lbl, 'sales': 0.0, 'paid': 0.0}
                    for mk, lbl in month_slots
                }

                # Walk newest -> oldest so the latest row's running_balance equals party.total_due
                running_due = self._to_float(party.total_due)

                for tx in tx_qs[:150]:
                    t_total = self._to_float(tx.total_amount)
                    t_paid = self._to_float(tx.paid_amount)
                    t_due = self._to_float(tx.due_amount)

                    if tx.transaction_type in ('sale', 'payment_in'):
                        total_paid_sum = round(total_paid_sum + t_paid, 2)

                    local_dt = timezone.localtime(tx.created_at)
                    mk = local_dt.strftime('%Y-%m')
                    if mk in monthly_map:
                        if tx.transaction_type == 'sale':
                            monthly_map[mk]['sales'] = round(monthly_map[mk]['sales'] + t_total, 2)
                            monthly_map[mk]['paid'] = round(monthly_map[mk]['paid'] + t_paid, 2)
                        elif tx.transaction_type == 'payment_in':
                            monthly_map[mk]['paid'] = round(monthly_map[mk]['paid'] + t_paid, 2)

                    items_list = []
                    tx_rod_kg = 0.0
                    tx_cement_bags = 0.0
                    for it in tx.items.all():
                        q = self._to_float(it.quantity)
                        items_list.append({
                            'product_name': it.product_name,
                            'quantity': q,
                            'unit': it.unit,
                            'price': self._to_float(it.price),
                            'total': self._to_float(it.total),
                        })
                        if tx.transaction_type == 'sale':
                            kind, val = self._classify_material(it.product_name, it.unit, q)
                            if kind == 'rod':
                                tx_rod_kg = round(tx_rod_kg + val, 2)
                            elif kind == 'cement':
                                tx_cement_bags = round(tx_cement_bags + val, 2)
                            else:
                                total_other_items += 1

                    if tx.transaction_type == 'sale':
                        total_invoices += 1
                        total_rod_kg = round(total_rod_kg + tx_rod_kg, 2)
                        total_cement_bags = round(total_cement_bags + tx_cement_bags, 2)

                    # Site-wise aggregation
                    if tx.customer_site_id and tx.customer_site_id in site_map:
                        sm = site_map[tx.customer_site_id]
                        sm['tx_count'] += 1
                        if tx.transaction_type == 'sale':
                            sm['total_sales'] = round(sm['total_sales'] + t_total, 2)
                            sm['total_paid'] = round(sm['total_paid'] + t_paid, 2)
                            sm['total_due'] = round(sm['total_due'] + t_due, 2)
                            sm['rod_kg'] = round(sm['rod_kg'] + tx_rod_kg, 2)
                            sm['cement_bags'] = round(sm['cement_bags'] + tx_cement_bags, 2)
                        elif tx.transaction_type == 'payment_in':
                            sm['total_paid'] = round(sm['total_paid'] + t_paid, 2)
                            sm['total_due'] = round(max(0.0, sm['total_due'] - t_paid), 2)

                    row_running_balance = round(running_due, 2)
                    # Compute running_due before this transaction for the next (older) row
                    if tx.transaction_type == 'sale':
                        running_due = round(running_due - (t_total - t_paid), 2)
                    elif tx.transaction_type == 'payment_in':
                        running_due = round(running_due + t_paid, 2)
                    elif tx.transaction_type == 'sale_return':
                        running_due = round(running_due + (t_total - t_paid), 2)

                    tx_entry = {
                        'id': tx.id,
                        'invoice_no': tx.invoice_no,
                        'transaction_type': tx.transaction_type,
                        'date': local_dt.strftime('%Y-%m-%d'),
                        'site_id': tx.customer_site_id,
                        'site_name': tx.site_name or (tx.customer_site.name if tx.customer_site else ''),
                        'site_address': tx.site_address or (tx.customer_site.address if tx.customer_site else ''),
                        'subtotal': self._to_float(tx.subtotal),
                        'discount': self._to_float(tx.discount),
                        'total_amount': t_total,
                        'paid_amount': t_paid,
                        'due_amount': t_due,
                        'running_balance': row_running_balance,
                        'payment_method': tx.payment_method,
                        'cheque_number': tx.cheque_number,
                        'cheque_bank': tx.cheque_bank,
                        'cheque_due_date': str(tx.cheque_due_date) if tx.cheque_due_date else None,
                        'cheque_status': tx.cheque_status if tx.payment_method == 'cheque' else None,
                        'note': self._safe_note(tx.notes),
                        'items': items_list,
                    }
                    transactions_list.append(tx_entry)

                    if tx.payment_method == 'cheque' and tx.cheque_status == 'pending':
                        pending_cheques.append({
                            'invoice_no': tx.invoice_no,
                            'amount': self._to_float(tx.paid_amount or tx.total_amount),
                            'cheque_number': tx.cheque_number or '',
                            'cheque_bank': tx.cheque_bank or '',
                            'due_date': str(tx.cheque_due_date) if tx.cheque_due_date else None,
                        })

                profiles_payload.append({
                    'portal_type': 'customer',
                    'party_id': party.id,
                    'name': party.name,
                    'business_name': party.business_name or '',
                    'phone': party.phone,
                    'email': party.email,
                    'address': party.address or '',
                    'shop': shop_info,
                    'summary': {
                        'total_sales': self._to_float(party.total_sales),
                        'total_paid': round(total_paid_sum, 2),
                        'total_due': self._to_float(party.total_due),
                        'advance_balance': self._to_float(party.advance_balance),
                        'credit_limit': self._to_float(party.credit_limit),
                    },
                    'material_summary': {
                        'total_rod_kg': round(total_rod_kg, 2),
                        'total_cement_bags': round(total_cement_bags, 2),
                        'total_other_items': total_other_items,
                        'total_invoices': total_invoices,
                    },
                    'monthly_trend': [monthly_map[mk] for mk, _ in month_slots],
                    'sites': sites,
                    'site_summaries': list(site_map.values()),
                    'transactions': transactions_list,
                    'pending_cheques': pending_cheques,
                })

        return Response({
            'email': email,
            'role': get_user_role(user),
            'profiles': profiles_payload,
        }, status=status.HTTP_200_OK)

