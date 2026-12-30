import base64
import html
import json
import logging
import re
import threading
import urllib.error
import urllib.request

from django.conf import settings as django_settings
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from .i18n import msg
from .models import ShopSettings
from .sms_utils import get_party_total_due

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def _is_valid_email(value: str | None) -> bool:
    if not value:
        return False
    return bool(EMAIL_REGEX.match(str(value).strip()))


def _parse_transaction_meta(notes: str | None) -> dict:
    if not notes:
        return {}
    raw = str(notes).strip()
    if raw.startswith('{'):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def _fmt_money(amount: float, currency: str = '৳') -> str:
    try:
        val = float(amount or 0)
    except Exception:
        val = 0.0
    if val == int(val):
        return f'{currency}{int(val):,}'
    return f'{currency}{val:,.2f}'


def _fmt_qty(qty: float) -> str:
    try:
        val = float(qty or 0)
    except Exception:
        val = 0.0
    if val == int(val):
        return f'{int(val):,}'
    return f'{val:,.2f}'


def _payment_method_label(method: str | None, lang: str) -> str:
    m = (method or 'cash').strip().lower()
    mapping = {
        'cash': msg(lang, 'নগদ (Cash)', 'Cash'),
        'bank': msg(lang, 'ব্যাংক (Bank)', 'Bank Transfer'),
        'cheque': msg(lang, 'চেক (Cheque)', 'Cheque'),
        'mobile_banking': msg(lang, 'মোবাইল ব্যাংকিং', 'Mobile Banking'),
        'split': msg(lang, 'আংশিক / স্প্লিট', 'Split Payment'),
    }
    return mapping.get(m, m.title())


def _deliver_email(
    to_email: str,
    subject: str,
    plain_msg: str,
    html_msg: str,
    sender_display_name: str | None = None,
    pdf_bytes: bytes | None = None,
    pdf_filename: str | None = None,
) -> tuple[bool, str]:
    """
    Deliver transactional invoice email (with optional PDF attachment) using:
    1) Brevo HTTPS API (BREVO_API_KEY)
    2) Resend HTTPS API (RESEND_API_KEY)
    3) Django SMTP / Gmail SMTP (EMAIL_HOST_USER + EMAIL_HOST_PASSWORD)
    """
    brevo_api_key = getattr(django_settings, 'BREVO_API_KEY', '').strip()
    resend_api_key = getattr(django_settings, 'RESEND_API_KEY', '').strip()
    smtp_configured = bool(
        getattr(django_settings, 'EMAIL_HOST_USER', '')
        and getattr(django_settings, 'EMAIL_HOST_PASSWORD', '')
    )
    safe_pdf_name = (pdf_filename or 'invoice.pdf').strip()
    if not safe_pdf_name.lower().endswith('.pdf'):
        safe_pdf_name = f'{safe_pdf_name}.pdf'
    pdf_b64 = base64.b64encode(pdf_bytes).decode('ascii') if pdf_bytes else None

    if brevo_api_key:
        sender_email = (
            getattr(django_settings, 'BREVO_SENDER_EMAIL', '').strip()
            or getattr(django_settings, 'EMAIL_HOST_USER', '').strip()
            or 'musabbinsharif321@gmail.com'
        )
        sender_name = (
            (sender_display_name or '').strip()
            or getattr(django_settings, 'BREVO_SENDER_NAME', '').strip()
            or 'HTS GHOR'
        )
        body_dict: dict = {
            'sender': {'name': sender_name, 'email': sender_email},
            'to': [{'email': to_email}],
            'subject': subject,
            'htmlContent': html_msg,
            'textContent': plain_msg,
        }
        if pdf_b64:
            body_dict['attachment'] = [{'name': safe_pdf_name, 'content': pdf_b64}]
        payload = json.dumps(body_dict).encode('utf-8')
        req = urllib.request.Request(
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
            with urllib.request.urlopen(req, timeout=25) as resp:
                resp.read()
            return True, 'brevo'
        except urllib.error.HTTPError as http_err:
            err_body = http_err.read().decode('utf-8', errors='ignore')
            return False, f'Brevo API HTTP {http_err.code}: {err_body}'
        except Exception as exc:
            return False, str(exc)

    if resend_api_key:
        from_addr = (
            getattr(django_settings, 'RESEND_FROM_EMAIL', '').strip()
            or 'HTS GHOR <onboarding@resend.dev>'
        )
        body_dict = {
            'from': from_addr,
            'to': [to_email],
            'subject': subject,
            'html': html_msg,
            'text': plain_msg,
        }
        if pdf_b64:
            body_dict['attachments'] = [{'filename': safe_pdf_name, 'content': pdf_b64}]
        payload = json.dumps(body_dict).encode('utf-8')
        req = urllib.request.Request(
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
            with urllib.request.urlopen(req, timeout=25) as resp:
                resp.read()
            return True, 'resend'
        except urllib.error.HTTPError as http_err:
            err_body = http_err.read().decode('utf-8', errors='ignore')
            return False, f'Resend API HTTP {http_err.code}: {err_body}'
        except Exception as exc:
            return False, str(exc)

    try:
        email_msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_msg,
            from_email=getattr(django_settings, 'DEFAULT_FROM_EMAIL', 'HTS GHOR <noreply@htsghor.com>'),
            to=[to_email],
        )
        email_msg.attach_alternative(html_msg, 'text/html')
        if pdf_bytes:
            email_msg.attach(safe_pdf_name, pdf_bytes, 'application/pdf')
        email_msg.send(fail_silently=False)
        return True, 'smtp' if smtp_configured else 'console'
    except Exception as exc:
        return False, str(exc)


def build_invoice_email_content(
    shop_settings: ShopSettings,
    transaction,
    lang: str | None = None,
) -> tuple[str, str, str]:
    """
    Build a short, clean (subject, plain_text, simple_html) email body without a separate
    HTML invoice layout — the exact printable InvoiceMemo PDF is attached to the email.
    """
    resolved_lang = lang or getattr(shop_settings, 'default_language', 'bn') or 'bn'
    shop_name = (shop_settings.business_name or 'HTS GHOR').strip()
    shop_phone = (shop_settings.phone or '').strip()
    currency = (shop_settings.currency or '৳').strip() or '৳'

    customer_name = (
        (transaction.party.name if transaction.party else None)
        or transaction.party_name
        or msg(resolved_lang, 'সম্মানিত গ্রাহক', 'Valued Customer')
    )
    invoice_no = str(transaction.invoice_no or transaction.id)
    total_due_val = get_party_total_due(transaction)
    is_payment_in = transaction.transaction_type == 'payment_in'
    phone_line = f' ({shop_phone})' if shop_phone else ''

    if is_payment_in:
        received_val = float(transaction.paid_amount or transaction.total_amount or 0)
        subject = msg(
            resolved_lang,
            f'পেমেন্ট রসিদ #{invoice_no} — {shop_name}',
            f'Payment Receipt #{invoice_no} — {shop_name}',
        )
        plain_text = msg(
            resolved_lang,
            f'প্রিয় {customer_name},\n\n'
            f'{shop_name}-এ আপনার {_fmt_money(received_val, currency)} পেমেন্ট গ্রহণ করা হয়েছে (রসিদ #{invoice_no})।\n'
            f'বর্তমান মোট বাকি: {_fmt_money(total_due_val, currency)}\n\n'
            f'ধন্যবাদ,\n{shop_name}{phone_line}',
            f'Dear {customer_name},\n\n'
            f'We received your payment of {_fmt_money(received_val, currency)} at {shop_name} (Receipt #{invoice_no}).\n'
            f'Current Total Due: {_fmt_money(total_due_val, currency)}\n\n'
            f'Thank you,\n{shop_name}{phone_line}',
        )
    else:
        total_amount = float(transaction.total_amount or 0)
        paid_amount = float(transaction.paid_amount or 0)
        due_amount = float(transaction.due_amount or 0)
        subject = msg(
            resolved_lang,
            f'ইনভয়েস #{invoice_no} — {shop_name}',
            f'Invoice #{invoice_no} — {shop_name}',
        )
        plain_text = msg(
            resolved_lang,
            f'প্রিয় {customer_name},\n\n'
            f'{shop_name}-এ আপনার ইনভয়েস #{invoice_no} তৈরি হয়েছে। অনুগ্রহ করে এই ইমেইলের সাথে সংযুক্ত (Attached) PDF ইনভয়েসটি দেখে নিন।\n\n'
            f'মোট বিল: {_fmt_money(total_amount, currency)} | জমা: {_fmt_money(paid_amount, currency)} | বাকি: {_fmt_money(due_amount, currency)}\n'
            f'বর্তমান মোট বাকি: {_fmt_money(total_due_val, currency)}\n\n'
            f'ধন্যবাদ,\n{shop_name}{phone_line}',
            f'Dear {customer_name},\n\n'
            f'Your invoice #{invoice_no} has been created at {shop_name}. Please find your printable invoice PDF attached to this email.\n\n'
            f'Total: {_fmt_money(total_amount, currency)} | Paid: {_fmt_money(paid_amount, currency)} | Due: {_fmt_money(due_amount, currency)}\n'
            f'Current Total Due: {_fmt_money(total_due_val, currency)}\n\n'
            f'Thank you,\n{shop_name}{phone_line}',
        )

    # Simple plain-paragraph HTML mirror (no separate HTML invoice table/template)
    safe_html_lines = '<br/>'.join(html.escape(line) for line in plain_text.split('\n'))
    simple_html = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Arial,sans-serif;'
        'font-size:14px;line-height:1.7;color:#1e293b;">'
        f'{safe_html_lines}'
        '</div>'
    )
    return subject, plain_text, simple_html


def send_invoice_email_sync(
    shop_settings: ShopSettings,
    transaction,
    to_email: str,
    lang: str | None = None,
    pdf_bytes: bytes | None = None,
    pdf_filename: str | None = None,
) -> tuple[bool, str]:
    """Send an invoice or payment receipt email synchronously (with optional PDF attachment)."""
    resolved_lang = lang or getattr(shop_settings, 'default_language', 'bn') or 'bn'
    cleaned_email = (to_email or '').strip()
    if not _is_valid_email(cleaned_email):
        return False, msg(
            resolved_lang,
            'সঠিক ইমেইল ঠিকানা পাওয়া যায়নি।',
            'Valid customer email address not found.',
        )

    subject, plain_msg, html_msg = build_invoice_email_content(
        shop_settings, transaction, lang=resolved_lang
    )
    return _deliver_email(
        to_email=cleaned_email,
        subject=subject,
        plain_msg=plain_msg,
        html_msg=html_msg,
        sender_display_name=(shop_settings.business_name or 'HTS GHOR'),
        pdf_bytes=pdf_bytes,
        pdf_filename=pdf_filename or f'Invoice_{transaction.invoice_no or transaction.id}.pdf',
    )


def send_test_invoice_email(
    shop_settings: ShopSettings,
    to_email: str,
    lang: str | None = None,
) -> tuple[bool, str]:
    """Send a test invoice email to verify Brevo/Resend/Gmail SMTP delivery."""
    resolved_lang = lang or getattr(shop_settings, 'default_language', 'bn') or 'bn'
    cleaned_email = (to_email or '').strip()
    if not _is_valid_email(cleaned_email):
        return False, msg(
            resolved_lang,
            'সঠিক ইমেইল ঠিকানা দিন।',
            'Please provide a valid email address.',
        )

    shop_name = (shop_settings.business_name or 'HTS GHOR').strip()
    subject = msg(
        resolved_lang,
        f'টেস্ট ইনভয়েস ইমেইল — {shop_name}',
        f'Test Invoice Email — {shop_name}',
    )
    plain_msg = msg(
        resolved_lang,
        f'HTS GHOR ERP ({shop_name}) থেকে টেস্ট ইনভয়েস ইমেইল সফলভাবে পাঠানো হয়েছে। এখন থেকে ইনভয়েস তৈরি হলে গ্রাহকের ইমেইলে অটোমেটিক ইনভয়েস চলে যাবে।',
        f'Test invoice email sent successfully from HTS GHOR ERP ({shop_name}). Automatic invoice emails will now be delivered to customers with an email address.',
    )
    html_msg = f"""<!DOCTYPE html>
<html><body style="margin:0;padding:24px;background:#faf8f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#1e293b;">
  <div style="max-width:540px;margin:0 auto;background:#ffffff;border-radius:16px;border:1px solid #e8dfd0;overflow:hidden;">
    <div style="background:linear-gradient(135deg,#0f293a,#1a3f57);padding:20px 24px;color:#fff;">
      <div style="font-size:11px;font-weight:700;color:#f5c33b;text-transform:uppercase;">HTS GHOR ERP</div>
      <div style="font-size:20px;font-weight:800;margin-top:4px;">{html.escape(shop_name)}</div>
    </div>
    <div style="padding:24px;font-size:14px;line-height:1.6;">
      <p style="margin:0 0 12px;font-weight:700;color:#15803d;">
        ✓ {html.escape(msg(resolved_lang, 'অটো-ইমেইল ইনভয়েস সিস্টেম সঠিকভাবে কাজ করছে!', 'Auto-Email Invoice System is working properly!'))}
      </p>
      <p style="margin:0;color:#475569;">{html.escape(plain_msg)}</p>
    </div>
  </div>
</body></html>"""
    return _deliver_email(
        to_email=cleaned_email,
        subject=subject,
        plain_msg=plain_msg,
        html_msg=html_msg,
        sender_display_name=shop_name,
    )


def send_invoice_email_async(transaction) -> None:
    """Send invoice/payment receipt email in a background thread when created."""
    try:
        if transaction.transaction_type not in ('sale', 'payment_in'):
            return
        if transaction.status in ('draft', 'cancelled', 'rejected'):
            return
        if transaction.notes and 'isHistoricalLedger' in transaction.notes:
            return

        shop_settings = (
            ShopSettings.objects.filter(shop=transaction.shop).first()
            if getattr(transaction, 'shop_id', None)
            else ShopSettings.objects.first()
        )
        if not shop_settings or not getattr(shop_settings, 'email_invoice_enabled', True):
            return

        customer_email = (transaction.party.email if transaction.party else None) or ''
        customer_email = str(customer_email).strip()
        if not _is_valid_email(customer_email):
            return

        lang = getattr(shop_settings, 'default_language', 'bn') or 'bn'
        # Pre-build content on the main thread while ORM relations/items are warm
        subject, plain_msg, html_msg = build_invoice_email_content(
            shop_settings, transaction, lang=lang
        )
        sender_name = shop_settings.business_name or 'HTS GHOR'

        def _worker():
            ok, info = _deliver_email(
                to_email=customer_email,
                subject=subject,
                plain_msg=plain_msg,
                html_msg=html_msg,
                sender_display_name=sender_name,
            )
            if not ok:
                logger.warning('Auto invoice email failed for %s (%s): %s', transaction.invoice_no, customer_email, info)

        threading.Thread(target=_worker, daemon=True).start()
    except Exception as exc:
        logger.warning('Auto invoice email scheduling error: %s', exc)
