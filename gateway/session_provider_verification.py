"""One deployment-authorized provider check through the native session FIFO."""
import asyncio
import math
import re
import secrets
from dataclasses import asdict, dataclass

from openai import APIConnectionError, APIStatusError

from agent.strict_chat_transport import fetch_pinned_models, pin_chat_base, strict_chat_base, strict_openai_client
from gateway.session_authorities import owner_scope
from gateway.session_persistence import authority_persistence
from hermes_cli.managed_scope import load_managed_provider_policy, provider_policy_lock
from hermes_constants import profile_name_for_home
from persistence.core.errors import AuthorityRefusal
from session_rules.provider_verification import VERIFICATION_MARKER, VERIFICATION_SUBMISSION_ID, verification_evidence


@dataclass(frozen=True)
class VerificationGrant:
    case_id: str
    profile: str
    subject: str
    session_id: str
    provider: str
    model: str
    gateway_instance_id: str


def managed_grant() -> VerificationGrant | None:
    row = load_managed_provider_policy().get('provider_verification')
    names = set(VerificationGrant.__dataclass_fields__)
    if (not isinstance(row, dict) or set(row) != names
            or any(not isinstance(row[key], str) or not row[key] for key in names)
            or not re.fullmatch(r'[a-zA-Z0-9_/-]{1,128}', row['case_id'])
            or not re.fullmatch(r'[a-f0-9]{32}', row['gateway_instance_id'])):
        return None
    return VerificationGrant(**row)


async def submit(connection, ref, params):
    if set(params) - {'profile'} != {'session_id', 'purpose', 'submission_id', 'model_override'}:
        raise AuthorityRefusal('invalid_params')
    if params.get('profile') is not None:
        raise AuthorityRefusal('invalid_params')  # matching names were consumed by native routing
    request_id = params['submission_id']
    if not isinstance(request_id, str) or not re.fullmatch(VERIFICATION_SUBMISSION_ID, request_id):
        raise AuthorityRefusal('invalid_params')
    authority, actor = connection.authority, connection.actor
    if (ref.session_id not in connection.subscriptions or 'session:operator' not in actor.capabilities
            or connection._identity.get('verification_web_home') != ref.profile_id):
        raise AuthorityRefusal('permission_denied')
    authority.authorize(actor, ref, 'session:submit')
    from gateway.session_identity import authenticated_subject
    grant = await asyncio.to_thread(managed_grant)
    if (grant is None or grant.profile != profile_name_for_home(ref.profile_id)
            or grant.session_id != ref.session_id
            or grant.subject != authenticated_subject(connection._identity)
            or params['model_override'] != {'provider': grant.provider, 'model': grant.model}):
        raise AuthorityRefusal('permission_denied')
    if grant.gateway_instance_id != authority.instance_id:
        raise AuthorityRefusal('gateway_changed')
    from agent.estop import is_engaged
    if is_engaged() or not await asyncio.to_thread(_settings_writable, grant.provider):
        raise AuthorityRefusal('permission_denied')
    from gateway.session_contract import Submission
    receipt = await authority.submit(actor, Submission(request_id, ref, {'text': ''}, 'queue'),
                                     verification=grant)
    return asdict(receipt)


def control_grant(connection, ref):
    from gateway.session_identity import authenticated_subject

    authority, actor = connection.authority, connection.actor
    if (ref.session_id not in connection.subscriptions or 'session:operator' not in actor.capabilities
            or connection._identity.get('verification_web_home') != ref.profile_id
            or profile_name_for_home(ref.profile_id) != 'orchestrator'):
        raise AuthorityRefusal('permission_denied')
    for capability in ('session:read', 'session:submit', 'session:control'):
        authority.authorize(actor, ref, capability, attached_only=True)
    grant = managed_grant()
    if (grant is None or grant.profile != 'orchestrator' or grant.provider != 'requesty'
            or grant.model != 'google/gemma-4-31b-it' or grant.session_id != ref.session_id
            or grant.subject != authenticated_subject(connection._identity)
            or not _settings_writable(grant.provider)):
        raise AuthorityRefusal('permission_denied')
    if grant.gateway_instance_id != authority.instance_id:
        raise AuthorityRefusal('gateway_changed')
    return grant


async def control(connection, ref, params):
    grant = control_grant(connection, ref)
    if grant.case_id != params['case_id']:
        raise AuthorityRefusal('permission_denied')
    authority = connection.authority

    def transact():
        with owner_scope(authority):
            if managed_grant() != grant or not _settings_writable(grant.provider):
                raise AuthorityRefusal('permission_denied')
            return authority_persistence(authority).admissions.provider_verification_control(
                epoch=authority.epoch, grant=asdict(grant), action=params['action'])

    return await asyncio.to_thread(transact)


def _settings_writable(provider: str) -> bool:
    """The ticket passes the dashboard login gate; apply Settings' credential write policy too."""
    from hermes_cli.config import require_env_writable
    from providers import get_provider_profile

    profile = get_provider_profile(provider)
    if profile is None or not profile.env_vars:
        return False
    try:
        require_env_writable(profile.env_vars[0], 'set')
    except ValueError:
        return False
    return True


def admission_payload(grant: VerificationGrant, ref, old) -> dict:
    stamp = {'grant': asdict(grant), 'session_id': ref.session_id}
    existing = (old or {}).get('payload', {}).get(VERIFICATION_MARKER)
    if isinstance(existing, dict) and all(existing.get(key) == value for key, value in stamp.items()):
        nonce = existing['nonce']
    else:
        nonce = 'verify-' + secrets.token_hex(8)
    stamp['nonce'] = nonce
    return {'text': f'Reply with exactly this string and nothing else: {nonce}', VERIFICATION_MARKER: stamp}


def _upstream_identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_.:/-]{1,256}', value) else None


def _completion(raw, model: str, nonce: str, evidence: dict) -> str | None:
    evidence['http_status'] = raw.status_code
    evidence['request_id'] = _upstream_identifier(raw.headers.get('x-request-id'))
    try:
        body = raw.http_response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    if body.get('error') is not None or ('object' in body and body['object'] != 'chat.completion'):
        return None
    evidence['completion_id'] = _upstream_identifier(body.get('id'))
    evidence['served_model'] = _upstream_identifier(body.get('model'))
    usage = body.get('usage')
    evidence['cost_present'] = isinstance(usage, dict) and 'cost' in usage
    cost = usage.get('cost') if isinstance(usage, dict) else None
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < math.inf:
        evidence['cost_usd'] = cost
    choices = body.get('choices')
    choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
    message = choice.get('message') if isinstance(choice, dict) else None
    content = message.get('content') if isinstance(message, dict) else None
    evidence['nonce_match'] = content == nonce
    if (isinstance(message, dict) and isinstance(choice, dict)
            and raw.status_code == 200 and evidence['served_model'] == model and evidence['nonce_match']
            and message.get('role') == 'assistant' and not message.get('refusal')
            and 'tool_calls' not in message and 'function_call' not in message
            and choice.get('finish_reason') == 'stop'):
        return content
    return None



def _check(authority, ref, row, evidence):
    from agent.estop import is_engaged
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from providers import get_provider_profile

    stamp = row['payload'][VERIFICATION_MARKER]
    with owner_scope(authority):
        grant = managed_grant()
        if (grant is None or grant.gateway_instance_id != authority.instance_id or is_engaged()
                or asdict(grant) != stamp['grant'] or stamp['session_id'] != ref.session_id
                or grant.profile != profile_name_for_home(ref.profile_id)):
            return None
        base = strict_chat_base(grant.provider)
        profile = get_provider_profile(grant.provider)
        if not base or profile is None or profile.name != grant.provider:
            return None
        pin_chat_base(base, profile.base_url)
        runtime = resolve_runtime_provider(requested=grant.provider, target_model=grant.model)
        if runtime.get('provider') != grant.provider or runtime.get('api_mode') != 'chat_completions':
            return None
        pin_chat_base(base, runtime.get('base_url'))
        trace = profile.build_extra_body(session_id=ref.session_id)
        # The pinned provider owns its trace hook. No other request extensions may ride it.
        if trace != {grant.provider: {'trace_id': ref.session_id}}:
            return None
        if not any(row.get('id') == grant.model for row in fetch_pinned_models(base) or ()):
            return None
        with strict_openai_client(base, api_key=runtime.get('api_key'), raw_response=True) as client:
            with provider_policy_lock:
                if (managed_grant() != grant or strict_chat_base(grant.provider) != base
                        or not _settings_writable(grant.provider) or is_engaged()):
                    return None
                authority_persistence(authority).admissions.reserve_provider_verification(
                    epoch=authority.epoch, admission_id=row['admission_id'], generation=row['generation'])
            evidence['outcome'] = 'ambiguous'
            try:
                raw = client.chat.completions.with_raw_response.create(
                    model=grant.model, messages=[{'role': 'user', 'content': row['payload']['text']}],
                    max_tokens=64, stream=False, extra_body=trace,
                )
            except APIStatusError as exc:
                evidence.update(outcome='upstream_error', http_status=exc.status_code,
                                request_id=_upstream_identifier(exc.request_id))
                return None
            except APIConnectionError:
                return None
            evidence['outcome'] = 'unattributed'
            reply = _completion(raw, grant.model, stamp['nonce'], evidence)
            if reply and evidence['cost_usd'] is not None and (evidence['request_id'] or evidence['completion_id']):
                evidence['outcome'] = 'verified'
            return reply


async def execute(authority, ref, row):
    evidence = verification_evidence(ref.session_id, row['request_id'])
    try:
        reply = await asyncio.to_thread(_check, authority, ref, row, evidence)
    except AuthorityRefusal as exc:
        if exc.reason == 'provider_verification_paused':
            evidence['outcome'] = 'paused_not_sent'
        reply = None
    except Exception:
        # SDK/provider errors can contain secrets or response bodies. Publish only the safe ledger.
        reply = None
    ok = evidence['outcome'] == 'verified'
    authority.pending_results[row['admission_id']] = {
        'result': {'verification': evidence, 'final_response': reply or '', 'failed': not ok},
    }
    return reply, 'completed' if ok else 'failed'
