"""Lightweight bilingual (Bangla / English) helper for Django REST API responses.

Reads the ``Accept-Language`` header (sent automatically by the HTS GHOR frontend
based on the active UI language) and falls back to ``'bn'`` so all existing
clients and Bangla-default behavior remain 100% backwards-compatible.
"""

from __future__ import annotations

from typing import Optional

SUPPORTED_LANGS = ('bn', 'en')


def get_request_lang(request=None, default: str = 'bn') -> str:
    """Return ``'en'`` if the request asks for English, otherwise ``'bn'``."""
    if request is None:
        return default

    # Explicit query param override (handy for links / testing)
    query_params = getattr(request, 'query_params', None) or getattr(request, 'GET', None)
    if query_params:
        q_lang = (query_params.get('lang') or '').strip().lower()
        if q_lang.startswith('en'):
            return 'en'
        if q_lang.startswith('bn'):
            return 'bn'

    # Standard Accept-Language header (e.g. "en", "en-US", "bn-BD,bn;q=0.9")
    headers = getattr(request, 'headers', None)
    header_val = ''
    if headers is not None:
        header_val = headers.get('Accept-Language') or headers.get('accept-language') or ''
    if not header_val:
        meta = getattr(request, 'META', None) or {}
        header_val = meta.get('HTTP_ACCEPT_LANGUAGE', '') or ''

    primary = header_val.split(',')[0].strip().lower()
    if primary.startswith('en'):
        return 'en'
    if primary.startswith('bn'):
        return 'bn'

    # Optional fallback to authenticated user's saved preferred_language
    user = getattr(request, 'user', None)
    if user is not None and getattr(user, 'is_authenticated', False):
        profile = getattr(user, 'profile', None)
        pref = (getattr(profile, 'preferred_language', '') or '').strip().lower()
        if pref in SUPPORTED_LANGS:
            return pref

    return default


def msg(lang: Optional[str], bn_text: str, en_text: str) -> str:
    """Pick the English or Bangla text for the resolved language."""
    return en_text if (lang or '').lower().startswith('en') else bn_text


def rmsg(request, bn_text: str, en_text: str) -> str:
    """Convenience wrapper: resolve language from ``request`` and return text."""
    return msg(get_request_lang(request), bn_text, en_text)
