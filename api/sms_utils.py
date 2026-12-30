import json
import threading
import urllib.parse
import urllib.request
from .models import ShopSettings
from .i18n import msg

BN_TO_EN = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')

DEFAULT_BN_SMS_TEMPLATE = (
    'প্রিয় {customer_name}, {shop_name}-এ আপনার ইনভয়েস #{invoice_no} তৈরি হয়েছে। '
    'পণ্য: {items}। বিল: {total} টাকা, জমা: {paid} টাকা, বাকি: {due} টাকা, '
    'মোট বাকি: {total_due} টাকা। ধন্যবাদ!'
)
DEFAULT_EN_SMS_TEMPLATE = (
    'Dear {customer_name}, Invoice #{invoice_no} has been created at {shop_name}. '
    'Items: {items}. Bill: BDT {total}, Paid: BDT {paid}, Due: BDT {due}, '
    'Total Due: BDT {total_due}. Thank you!'
)


def normalize_bd_phone(raw_phone: str | None) -> str:
    """Normalize Bangladesh mobile numbers to 8801XXXXXXXXX format."""
    if not raw_phone:
        return ''
    digits = ''.join(ch for ch in str(raw_phone).translate(BN_TO_EN) if ch.isdigit())
    if not digits:
        return ''
    if digits.startswith('880') and len(digits) == 13:
        return digits
    if digits.startswith('01') and len(digits) == 11:
        return f'88{digits}'
    if digits.startswith('1') and len(digits) == 10:
        return f'880{digits}'
    return digits


def send_sms_via_gateway(
    settings: ShopSettings,
    phone: str,
    message: str,
    lang: str | None = None,
) -> tuple[bool, str]:
    """Send an SMS synchronously using the configured Bangladesh SMS gateway."""
    resolved_lang = lang or getattr(settings, 'default_language', 'bn') or 'bn'
    normalized = normalize_bd_phone(phone)
    if not normalized or len(normalized) < 11:
        return False, msg(resolved_lang, 'সঠিক মোবাইল নম্বর পাওয়া যায়নি।', 'Valid mobile number not found.')

    provider = (settings.sms_provider or 'bulksmsbd').strip().lower()
    api_key = (settings.sms_api_key or '').strip()
    sender_id = (settings.sms_sender_id or '').strip()
    custom_url = (settings.sms_custom_url or '').strip()

    if provider != 'custom_webhook' and not api_key:
        return False, msg(resolved_lang, 'SMS API Key সেট করা নেই।', 'SMS API Key is not configured.')

    try:
        if provider == 'bulksmsbd':
            params = urllib.parse.urlencode({
                'api_key': api_key,
                'type': 'text',
                'number': normalized,
                'senderid': sender_id,
                'message': message,
            })
            url = f'https://bulksmsbd.net/api/smsapi?{params}'
            req = urllib.request.Request(url, method='GET', headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
                try:
                    data = json.loads(body)
                    if str(data.get('response_code')) == '202':
                        return True, data.get('success_message') or body[:200]
                    return False, data.get('error_message') or body[:200]
                except Exception:
                    return True, body[:200]

        elif provider == 'greenweb':
            params = urllib.parse.urlencode({
                'token': api_key,
                'to': normalized,
                'message': message,
            })
            url = f'http://api.greenweb.com.bd/api.php?{params}'
            req = urllib.request.Request(url, method='GET')
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
                return True, body[:200]

        elif provider == 'alphasms':
            payload = urllib.parse.urlencode({
                'api_key': api_key,
                'msg': message,
                'to': normalized,
                **({'sender_id': sender_id} if sender_id else {}),
            }).encode('utf-8')
            req = urllib.request.Request('https://api.sms.net.bd/sendsms', data=payload, method='POST')
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
                return True, body[:200]

        elif provider == 'custom_webhook':
            if not custom_url:
                return False, msg(
                    resolved_lang,
                    'Custom SMS Webhook URL সেট করা নেই।',
                    'Custom SMS Webhook URL is not configured.',
                )
            url = (
                custom_url
                .replace('{phone}', urllib.parse.quote(normalized))
                .replace('{message}', urllib.parse.quote(message))
                .replace('{api_key}', urllib.parse.quote(api_key))
                .replace('{sender_id}', urllib.parse.quote(sender_id))
            )
            req = urllib.request.Request(url, method='GET')
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
                return True, body[:200]

        return False, msg(
            resolved_lang,
            f'অজানা SMS প্রোভাইডার: {provider}',
            f'Unknown SMS provider: {provider}',
        )
    except Exception as exc:
        return False, str(exc)


def format_invoice_items(transaction, lang: str = 'bn') -> str:
    """Build a concise comma-separated summary of purchased items."""
    fallback_item = msg(lang, 'পণ্য', 'Product')
    parts = []
    for item in transaction.items.all():
        name = (item.product_name or (item.product.name if item.product else '') or fallback_item).strip()
        qty_num = float(item.quantity or 0)
        qty_str = f'{int(qty_num)}' if qty_num.is_integer() else f'{qty_num:g}'
        unit = (item.unit or '').strip()
        if unit:
            parts.append(f'{name} ({qty_str} {unit})')
        else:
            parts.append(f'{name} ({qty_str})')
    return ', '.join(parts) if parts else fallback_item


def get_party_total_due(transaction) -> float:
    """Return the party's up-to-date total due balance after the transaction."""
    if transaction.party_id:
        try:
            transaction.party.refresh_from_db(fields=['total_due', 'advance_balance'])
            return max(0.0, float(transaction.party.total_due or 0))
        except Exception:
            pass
    return max(0.0, float(transaction.due_amount or 0))


def format_invoice_sms(settings: ShopSettings, transaction, lang: str | None = None) -> str:
    """Format the SMS body for sale invoices or payment_in receipts."""
    resolved_lang = lang or getattr(settings, 'default_language', 'bn') or 'bn'
    customer_name = (
        (transaction.party.name if transaction.party else None)
        or transaction.party_name
        or msg(resolved_lang, 'সম্মানিত গ্রাহক', 'Valued Customer')
    )
    shop_name = settings.business_name or 'HTS GHOR'
    invoice_no = str(transaction.invoice_no or transaction.id)
    total_due_val = get_party_total_due(transaction)
    total_due = f'{total_due_val:,.0f}'

    if transaction.transaction_type == 'payment_in':
        received_val = float(transaction.paid_amount or transaction.total_amount or 0)
        received_str = f'{received_val:,.0f}'
        return msg(
            resolved_lang,
            f'প্রিয় {customer_name}, {shop_name}-এ আপনার {received_str} টাকা পেমেন্ট গ্রহণ করা হয়েছে '
            f'(রসিদ #{invoice_no})। আপনার বর্তমান মোট বাকি: {total_due} টাকা। ধন্যবাদ!',
            f'Dear {customer_name}, we received your payment of BDT {received_str} at {shop_name} '
            f'(Receipt #{invoice_no}). Your current total due: BDT {total_due}. Thank you!',
        )

    custom_tpl = (settings.sms_template or '').strip()
    if resolved_lang == 'en' and (not custom_tpl or custom_tpl == DEFAULT_BN_SMS_TEMPLATE):
        template = DEFAULT_EN_SMS_TEMPLATE
    else:
        template = custom_tpl or DEFAULT_BN_SMS_TEMPLATE

    total = f'{float(transaction.total_amount or 0):,.0f}'
    paid = f'{float(transaction.paid_amount or 0):,.0f}'
    due = f'{float(transaction.due_amount or 0):,.0f}'
    items_summary = format_invoice_items(transaction, lang=resolved_lang)

    return (
        template
        .replace('{customer_name}', str(customer_name))
        .replace('{shop_name}', str(shop_name))
        .replace('{invoice_no}', invoice_no)
        .replace('{items}', items_summary)
        .replace('{total}', total)
        .replace('{paid}', paid)
        .replace('{due}', due)
        .replace('{total_due}', total_due)
    )


def send_invoice_sms_async(transaction) -> None:
    """Send SMS in a background thread when a sale invoice or payment_in is created."""
    try:
        # Send for active sales invoices and customer payment_in receipts
        if transaction.transaction_type not in ('sale', 'payment_in'):
            return
        if transaction.status in ('draft', 'cancelled', 'rejected'):
            return
        if transaction.notes and 'isHistoricalLedger' in transaction.notes:
            return

        settings = (
            ShopSettings.objects.filter(shop=transaction.shop).first()
            if getattr(transaction, 'shop_id', None)
            else None
        )
        if not settings or not settings.sms_enabled:
            return

        raw_phone = (
            (transaction.party.phone if transaction.party else None)
            or transaction.party_phone
        )
        normalized = normalize_bd_phone(raw_phone)
        if not normalized or len(normalized) < 11:
            return

        lang = getattr(settings, 'default_language', 'bn') or 'bn'
        message = format_invoice_sms(settings, transaction, lang=lang)

        def _worker():
            ok, info = send_sms_via_gateway(settings, normalized, message, lang=lang)
            if not ok:
                print(f'[SMS ERROR] invoice={transaction.invoice_no} phone={normalized} detail={info}')

        threading.Thread(target=_worker, daemon=True).start()
    except Exception as exc:
        print(f'[SMS EXCEPTION] {exc}')
