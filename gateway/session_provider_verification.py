"""One deployment-authorized provider check through the native session FIFO."""
import asyncio
import re
import secrets
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from openai import APIConnectionError, APIStatusError

from agent.strict_chat_transport import REQUESTY_CHAT_BASE, fetch_pinned_models, pin_chat_base, strict_openai_client
from gateway.session_authorities import owner_scope
from gateway.session_persistence import authority_persistence
from hermes_cli.managed_scope import load_managed_provider_policy
from hermes_constants import profile_name_for_home
from persistence.core.errors import AuthorityRefusal
from session_rules.provider_verification import (
    VERIFICATION_MARKER, VERIFICATION_SUBMISSION_ID, reported_cost, requesty_success_id, verification_evidence,
)

if TYPE_CHECKING:
    from gateway.session_controls import AuthorityConnection

_APPROVED_SCOPE = ('orchestrator', 'requesty', 'google/gemma-4-31b-it')


@dataclass(frozen=True)
class VerificationGrant:
    case_id: str
    profile: str
    subject: str
    session_id: str
    provider: str
    model: str
    gateway_instance_id: str


@dataclass(frozen=True)
class VerificationBinding:
    grant: VerificationGrant
    connection: 'AuthorityConnection'
    browser_generation: str


def _grant_policy() -> tuple[VerificationGrant | None, bool]:
    policy = load_managed_provider_policy()
    row = policy.get('provider_verification')
    names = set(VerificationGrant.__dataclass_fields__)
    if (not isinstance(row, dict) or set(row) != names
            or any(not isinstance(row[key], str) or not row[key] for key in names)
            or (row['profile'], row['provider'], row['model']) != _APPROVED_SCOPE
            or not re.fullmatch(r'[a-zA-Z0-9_/-]{1,128}', row['case_id'])
            or not re.fullmatch(r'[a-f0-9]{32}', row['gateway_instance_id'])):
        return None, False
    return VerificationGrant(**row), policy.get('strict_chat_bases', {}).get('requesty') == REQUESTY_CHAT_BASE


def managed_grant() -> VerificationGrant | None:
    grant, pinned = _grant_policy()
    return grant if pinned else None


def _matches_target(grant: VerificationGrant, ref) -> bool:
    return grant.session_id == ref.session_id and grant.profile == profile_name_for_home(ref.profile_id)


def require_current_admission(authority, grant):
    from agent.estop import is_engaged

    if (managed_grant() != grant or is_engaged() or not _settings_writable(grant.provider)):
        raise AuthorityRefusal('permission_denied')
    if grant.gateway_instance_id != authority.instance_id:
        raise AuthorityRefusal('gateway_changed')


def _local_target(authority, ref):
    from gateway.config import Platform
    from gateway.session_authorities import require_serving

    require_serving(authority)
    live = authority.sessions.get(ref.session_id)
    if (ref.profile_id != authority.profile_id or live is None
            or live.source is None or live.source.platform != Platform.LOCAL):
        raise AuthorityRefusal('permission_denied')
    return live


def _require_web_actor(connection, ref, *, generation):
    from hermes_cli.browser_credential import is_current

    authority, actor = connection.authority, connection.actor
    live = _local_target(authority, ref)
    member = live.subscribers.get(connection.subscriptions.get(ref.session_id))
    if (member != actor or 'session:operator' not in actor.capabilities
            or connection._identity.get('verification_web_home') != ref.profile_id
            or not is_current(generation)):
        raise AuthorityRefusal('permission_denied')


def require_current_binding(authority, actor, ref, binding):
    from gateway.session_identity import authenticated_subject

    connection, grant = binding.connection, binding.grant
    require_current_admission(authority, grant)
    if (connection.authority is not authority or connection.actor != actor
            or not _matches_target(grant, ref) or grant.subject != authenticated_subject(connection._identity)):
        raise AuthorityRefusal('permission_denied')
    _require_web_actor(connection, ref, generation=binding.browser_generation)
    authority.authorize(actor, ref, 'session:submit', attached_only=True)


def _require_current_reservation(authority, ref, grant, row):
    from gateway.session_operator import check_local_principal
    from hermes_cli.browser_credential import is_current

    require_current_admission(authority, grant)
    live = _local_target(authority, ref)
    stamp = row['payload'][VERIFICATION_MARKER]
    # A disconnect does not revoke the signed-in grant. Check the generation and the
    # exact durable principal/target from admission, never a new or original socket.
    if (row['target_session_id'] != ref.session_id or not _matches_target(grant, ref)
            or not is_current(stamp.get('browser_generation'))):
        raise AuthorityRefusal('permission_denied')
    check_local_principal(authority, ref, row, source=live.source)


async def submit(connection, ref, params):
    if set(params) - {'profile'} != {'session_id', 'purpose', 'submission_id', 'model_override'}:
        raise AuthorityRefusal('invalid_params')
    if params.get('profile') is not None:
        raise AuthorityRefusal('invalid_params')  # matching names were consumed by native routing
    request_id = params['submission_id']
    if not isinstance(request_id, str) or not re.fullmatch(VERIFICATION_SUBMISSION_ID, request_id):
        raise AuthorityRefusal('invalid_params')
    authority, actor = connection.authority, connection.actor
    generation = connection._identity.get('verification_browser_generation')
    if generation is None:
        raise AuthorityRefusal('permission_denied')
    _require_web_actor(connection, ref, generation=generation)
    authority.authorize(actor, ref, 'session:submit', attached_only=True)
    from gateway.session_identity import authenticated_subject
    grant = await asyncio.to_thread(managed_grant)
    if (grant is None or not _matches_target(grant, ref)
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
                                     verification=VerificationBinding(grant, connection, generation))
    return asdict(receipt)


def _control_grant(connection, ref):
    from gateway.session_identity import authenticated_subject

    authority, actor = connection.authority, connection.actor
    _require_web_actor(connection, ref, generation=connection._identity.get('verification_browser_generation'))
    for capability in ('session:read', 'session:submit', 'session:control'):
        authority.authorize(actor, ref, capability, attached_only=True)
    grant, pinned = _grant_policy()
    if (grant is None or not _matches_target(grant, ref)
            or grant.subject != authenticated_subject(connection._identity)
            or not _settings_writable(grant.provider)):
        raise AuthorityRefusal('permission_denied')
    if grant.gateway_instance_id != authority.instance_id:
        raise AuthorityRefusal('gateway_changed')
    return grant, pinned


def _control_transaction(connection, ref, action, case_id=None):
    authority = connection.authority
    with owner_scope(authority):
        grant, _ = _control_grant(connection, ref)
        if case_id is not None and grant.case_id != case_id:
            raise AuthorityRefusal('permission_denied')

        def refresh_bound_only():
            current, pinned = _control_grant(connection, ref)
            if current != grant:
                raise AuthorityRefusal('permission_denied')
            return not pinned

        return authority_persistence(authority).admissions.provider_verification_control(
            epoch=authority.epoch, grant=asdict(grant), action=action, bound_only=refresh_bound_only)


async def control(connection, ref, params):
    return await asyncio.to_thread(_control_transaction, connection, ref, params['action'], params['case_id'])


async def discover_case(connection, ref):
    status = await asyncio.to_thread(_control_transaction, connection, ref, 'status')
    return status['case_id']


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


def admission_payload(grant: VerificationGrant, ref, old, *, browser_generation=None) -> dict:
    stamp = {'grant': asdict(grant), 'session_id': ref.session_id}
    existing = (old or {}).get('payload', {}).get(VERIFICATION_MARKER)
    if isinstance(existing, dict) and all(existing.get(key) == value for key, value in stamp.items()):
        nonce = existing['nonce']
        # An authorized retry reads the same receipt; it cannot reauthorize its send.
        browser_generation = existing.get('browser_generation')
    else:
        nonce = 'verify-' + secrets.token_hex(8)
    stamp['nonce'] = nonce
    if browser_generation is not None:
        stamp['browser_generation'] = browser_generation
    return {'text': f'Reply with exactly this string and nothing else: {nonce}', VERIFICATION_MARKER: stamp}


def _completion(raw, model: str, nonce: str, evidence) -> str | None:
    evidence['http_status'] = raw.status_code
    try:
        body = raw.http_response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    if body.get('error') is not None or ('object' in body and body['object'] != 'chat.completion'):
        return None
    if raw.status_code == 200 and body.get('model') == model:
        evidence['served_model'] = model
    usage = body.get('usage')
    evidence['cost_present'] = isinstance(usage, dict) and 'cost' in usage
    cost = usage.get('cost') if isinstance(usage, dict) else None
    evidence['cost_usd'] = reported_cost(cost)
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
        evidence['request_id'] = requesty_success_id(raw.headers.get('x-requesty-request-id'))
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
                or not _matches_target(grant, ref)):
            return None
        base = REQUESTY_CHAT_BASE
        profile = get_provider_profile(grant.provider)
        if profile is None or profile.name != grant.provider:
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
            authority_persistence(authority).admissions.reserve_provider_verification(
                epoch=authority.epoch, admission_id=row['admission_id'], generation=row['generation'],
                gate=lambda: _require_current_reservation(authority, ref, grant, row))
            evidence['outcome'] = 'ambiguous'
            try:
                raw = client.chat.completions.with_raw_response.create(
                    model=grant.model, messages=[{'role': 'user', 'content': row['payload']['text']}],
                    max_tokens=64, stream=False, extra_body=trace,
                )
            except APIStatusError as exc:
                evidence.update(outcome='upstream_error', http_status=exc.status_code)
                return None
            except APIConnectionError:
                return None
            evidence['outcome'] = 'unattributed'
            reply = _completion(raw, grant.model, stamp['nonce'], evidence)
            if reply and evidence['cost_usd'] is not None and evidence['request_id']:
                return reply
            # Keep the nonce match in the receipt, not as an ordinary assistant reply.
            return None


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
    ok = reply is not None
    if ok:
        evidence['outcome'] = 'verified'
    elif evidence['outcome'] == 'verified':
        evidence['outcome'] = 'unattributed'
    authority.pending_results[row['admission_id']] = {
        'result': {'verification': evidence, 'final_response': reply or '', 'failed': not ok,
                   'verification_cleanup_complete': ok},
    }
    return reply, 'completed' if ok else 'failed'
