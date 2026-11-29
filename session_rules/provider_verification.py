"""Durable admission vocabulary for the deployment-authorized provider check."""

VERIFICATION_MARKER = 'provider_verification_v1'
VERIFICATION_SUBMISSION_ID = r'^[A-Za-z0-9_-]{1,128}$'


def interruption_notice(*, reserved: bool) -> str:
    if reserved:
        return 'Provider verification was interrupted. The request may have been sent; it was not retried.'
    return 'Provider verification was interrupted before the request was sent.'


def verification_evidence(session_id: str, submission_id: str, *, reserved: bool = False) -> dict:
    """Only the correlation data survives when no upstream response was observed."""
    return dict(session_id=session_id, submission_id=submission_id, trace=session_id,
                http_status=None, request_id=None, completion_id=None, served_model=None,
                nonce_match=False, cost_present=False, cost_usd=None,
                outcome='ambiguous' if reserved else 'not_sent')