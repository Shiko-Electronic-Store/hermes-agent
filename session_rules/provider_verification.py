"""Durable admission vocabulary for the deployment-authorized provider check."""

import re
from sys import float_info
from typing import Literal, TypedDict

VERIFICATION_MARKER = 'provider_verification_v1'
VERIFICATION_SUBMISSION_ID = r'^[A-Za-z0-9_-]{1,128}$'


class VerificationReceipt(TypedDict):
    session_id: str
    submission_id: str
    trace: str
    http_status: int | None
    request_id: str | None
    completion_id: None
    served_model: str | None
    nonce_match: bool
    cost_present: bool
    cost_usd: int | float | None
    outcome: Literal['not_sent', 'paused_not_sent', 'ambiguous', 'upstream_error', 'unattributed', 'verified']


def requesty_success_id(value: object) -> str | None:
    # Requesty's Quickstart (https://docs.requesty.ai/) gives a req_ example, not a
    # promise about all formats. Unvetted IDs are reconciled by the native trace.
    return value if isinstance(value, str) and re.fullmatch(r'req_[A-Za-z0-9]{1,252}', value) else None


def reported_cost(value: object) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= float_info.max else None


def interruption_notice(*, reserved: bool) -> str:
    if reserved:
        return 'Provider verification was interrupted. The request may have been sent; it was not retried.'
    return 'Provider verification was interrupted before the request was sent.'


def verification_evidence(session_id: str, submission_id: str, *, reserved: bool = False) -> VerificationReceipt:
    """Only the correlation data survives when no upstream response was observed."""
    return {'session_id': session_id, 'submission_id': submission_id, 'trace': session_id,
            'http_status': None, 'request_id': None, 'completion_id': None, 'served_model': None,
            'nonce_match': False, 'cost_present': False, 'cost_usd': None,
            'outcome': 'ambiguous' if reserved else 'not_sent'}


def durable_verification_receipt(session_id: str, submission_id: str, *, spent: bool, paused: bool,
                                 model: str, nonce: str, body: dict, reply: object,
                                 completed: bool) -> VerificationReceipt:
    """Only row identity and the native latch are authoritative; project safe observations field by field."""
    receipt = verification_evidence(session_id, submission_id, reserved=spent)
    if not spent:
        if paused:
            receipt['outcome'] = 'paused_not_sent'
        return receipt
    raw = body.get('verification')
    if (not isinstance(raw, dict) or raw.get('session_id') != session_id or raw.get('trace') != session_id
            or raw.get('submission_id') != submission_id):
        return receipt
    outcome = raw.get('outcome')
    status = raw.get('http_status')
    if type(status) is not int:
        return receipt
    if outcome == 'upstream_error' and 300 <= status <= 599:
        receipt.update(outcome='upstream_error', http_status=status)
        return receipt
    if outcome not in ('verified', 'unattributed') or status != 200:
        return receipt
    cost_present = raw.get('cost_present')
    if type(cost_present) is not bool or type(raw.get('nonce_match')) is not bool:
        return receipt
    cost = reported_cost(raw.get('cost_usd')) if cost_present else None
    request_id = requesty_success_id(raw.get('request_id'))
    served_model = model if model and raw.get('served_model') == model else None
    nonce_match = raw['nonce_match'] and (outcome != 'verified' or bool(nonce) and reply == nonce)
    if outcome == 'verified' and (served_model is None or request_id is None or cost is None):
        return receipt
    receipt.update(outcome='unattributed', http_status=200, request_id=request_id, served_model=served_model,
                   nonce_match=nonce_match, cost_present=cost_present, cost_usd=cost)
    if (outcome == 'verified' and completed and body.get('verification_cleanup_complete') is True
            and nonce_match and body.get('final_response') == reply):
        receipt['outcome'] = 'verified'
    return receipt