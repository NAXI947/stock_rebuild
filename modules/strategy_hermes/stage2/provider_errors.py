"""Typed provider diagnostics: persist only bounded, explicitly safe facts."""
from datetime import date
import math
import re


KINDS = frozenset({
    'SOURCE_FAILURE', 'NOT_PUBLISHED', 'CONNECTION_FAILED', 'HTTP_STATUS',
    'PROVIDER_STATUS', 'INVALID_JSON', 'FIELD_MISMATCH', 'DATE_MISMATCH',
    'DATE_NOT_COMPLETED', 'PAGE_MISMATCH', 'INVALID_IDENTITY', 'INVALID_TIMESTAMP',
    'RESPONSE_TOO_LARGE', 'INCOMPLETE_RESPONSE', 'CONFIG_UNAVAILABLE',
    'REQUEST_BUDGET_EXHAUSTED', 'LOCAL_RATE_LIMIT', 'QUOTA_UNAVAILABLE',
})
_DIAG_PHASES = frozenset({'lock_wait', 'connect', 'send', 'ttfb', 'read', 'decode', 'ok'})
_DIAG_MS_FIELDS = (
    'reused_idle_ms', 'lock_wait_ms', 'connect_ms', 'send_ms',
    'ttfb_ms', 'read_ms', 'decode_ms', 'elapsed_ms',
)
_DIAG_INT_FIELDS = ('wire_bytes', 'stale_discarded')
_DIAG_CLASS_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')


def _safe_diagnostics(raw):
    """Allow only bounded numeric/enum HTTP phase timings; never free-form strings."""
    if not isinstance(raw, dict):
        return None
    out = {}
    phase = raw.get('phase')
    if isinstance(phase, str) and phase in _DIAG_PHASES:
        out['phase'] = phase
    fresh = raw.get('fresh_connection')
    if isinstance(fresh, bool) or fresh is None:
        if 'fresh_connection' in raw:
            out['fresh_connection'] = fresh
    err_cls = raw.get('error_class')
    if isinstance(err_cls, str) and _DIAG_CLASS_RE.fullmatch(err_cls):
        out['error_class'] = err_cls
    for field in _DIAG_MS_FIELDS:
        if field in raw:
            val = raw[field]
            if val is None:
                out[field] = None
            elif type(val) in (int, float) and math.isfinite(val) and 0 <= val <= 86400000:
                out[field] = round(float(val), 1)
    for field in _DIAG_INT_FIELDS:
        if field in raw:
            val = raw[field]
            if type(val) is int and 0 <= val <= 10**9:
                out[field] = val
    return out or None
_LEGACY_KINDS = {
    'source data not published yet': 'NOT_PUBLISHED',
    'empty provider result': 'NOT_PUBLISHED',
    'endpoint budget already consumed': 'REQUEST_BUDGET_EXHAUSTED',
}


def safe_details(details):
    """No source text, URLs, headers, credentials or arbitrary string values."""
    if not isinstance(details, dict):
        return {}
    result = {}
    for key, value in details.items():
        if key == 'http_status' and type(value) is int and 100 <= value <= 599:
            result[key] = value
        elif key == 'diagnostics':
            cleaned = _safe_diagnostics(value)
            if cleaned is not None:
                result[key] = cleaned
        elif key == 'provider_code':
            if isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,12}', value):
                value = int(value)
            if type(value) is int and abs(value) < 10**12:
                result[key] = value
        elif key == 'retry_after_seconds' and type(value) is int and 0 <= value <= 86400:
            result[key] = value
        elif key in ('offset', 'row_count', 'page_size', 'reported_total'):
            if type(value) is int and 0 <= value <= 10**9:
                result[key] = value
        elif key in ('expected_date', 'returned_dates'):
            values = value if key == 'returned_dates' and isinstance(value, list) else [value]
            if len(values) > 8:
                continue
            try:
                if all(isinstance(item, str) and len(item) == 10
                       and date.fromisoformat(item).isoformat() == item for item in values):
                    result[key] = values if key == 'returned_dates' else values[0]
            except ValueError:
                pass
    return result


class ProviderFailure(RuntimeError):
    def __init__(self, message, *, kind=None, details=None):
        super().__init__(message)
        kind = kind or (_LEGACY_KINDS.get(message, 'SOURCE_FAILURE') if isinstance(message, str) else 'SOURCE_FAILURE')
        self.kind = kind if isinstance(kind, str) and kind in KINDS else 'SOURCE_FAILURE'
        self.details = safe_details(details)

    @classmethod
    def from_receipt(cls, receipt):
        receipt = receipt if isinstance(receipt, dict) else {}
        return cls('provider request failed', kind=receipt.get('error_kind'),
                   details=receipt.get('error_details'))


def error_diagnostic(exc):
    """Preserve the old exception-type contract and add safe typed diagnostics."""
    result = {'error_code': type(exc).__name__}
    if isinstance(exc, ProviderFailure):
        result['error_kind'] = exc.kind if isinstance(exc.kind, str) and exc.kind in KINDS else 'SOURCE_FAILURE'
        details = safe_details(exc.details)
        if details:
            result['error_details'] = details
    return result
