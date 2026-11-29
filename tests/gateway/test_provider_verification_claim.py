"""A provider case lives longer than a socket, execution epoch, or native session."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from threading import Barrier

import pytest

from gateway.session_contract import SessionRef
from gateway.session_provider_verification import VerificationGrant, admission_payload
from persistence.authority.admissions import CapturedResult, QueuedReplacement, VerificationExchange
from persistence.core.errors import AuthorityRefusal
from session_rules.provider_verification import VERIFICATION_MARKER, interruption_notice, verification_evidence
from tests.fixtures.storage_seed import seed_session
from tests.fixtures.storage_holder import reclaim_tombstones
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


@pytest.mark.parametrize('reserved', [False, True])
def test_case_binding_and_post_reservation_survive_new_owner(tmp_path, reserved):
    store = storage_handle(tmp_path / 'isolated')
    sid = 'fixture-session'
    seed_session(store, sid, source='gui')
    epoch = store.runtime.begin_epoch(instance_id='one')
    ref = SessionRef('fixture', sid)
    grant = VerificationGrant('fixture/case', 'fixture', 'test-operator', sid, 'fixture-provider', 'lab/model', 'a' * 32)
    payload = admission_payload(grant, ref, None)
    barrier = Barrier(2)

    def admit(request_id):
        barrier.wait(timeout=5)
        try:
            return store.admissions.admit(epoch=epoch, principal_id='test-operator', session_id=sid,
                                          request_id=request_id, payload=payload)
        except AuthorityRefusal as exc:
            return exc.reason

    with ThreadPoolExecutor(max_workers=2) as writers:
        results = list(writers.map(admit, ['first', 'second']))
    assert results.count('admission_conflict') == 1
    admitted, created = next(item for item in results if isinstance(item, tuple))
    assert created
    claim = store.admissions.claim(epoch=epoch, session_id=sid)
    if reserved:
        store.admissions.reserve_provider_verification(epoch=epoch, admission_id=claim.admission_id,
                                                      generation=claim.generation)
        with pytest.raises(AuthorityRefusal, match='admission_conflict'):
            store.admissions.reserve_provider_verification(epoch=epoch, admission_id=claim.admission_id,
                                                          generation=claim.generation)

    replacement = storage_handle(tmp_path / 'isolated')
    new_epoch = replacement.runtime.begin_epoch(instance_id='two')
    assert replacement.admissions.recover(epoch=new_epoch) == 1
    replayed, created = replacement.admissions.admit(
        epoch=new_epoch, principal_id='test-operator', session_id=sid,
        request_id=admitted.request_id, payload=payload)
    assert not created and replayed.admission_id == admitted.admission_id and replayed.status == 'unknown'
    with pytest.raises(AuthorityRefusal, match='admission_conflict'):
        replacement.admissions.admit(epoch=new_epoch, principal_id='test-operator', session_id=sid,
                                     request_id='third', payload=payload)
    with pytest.raises(AuthorityRefusal, match='unknown_execution'):
        replacement.admissions.claim(epoch=new_epoch, session_id=sid)
    for _ in range(2):
        resolved = replacement.admissions.resolve_unknown(epoch=new_epoch, admission_id=claim.admission_id,
                                                         generation=claim.generation)
        assert (resolved.status, resolved.outcome) == ('terminal', 'interrupted')
        receipt = replacement.admissions.settled_result(admission_id=claim.admission_id).result['result']['verification']
        assert receipt == {'session_id': sid, 'submission_id': admitted.request_id, 'trace': sid,
                           'http_status': None, 'request_id': None, 'completion_id': None, 'served_model': None,
                           'nonce_match': False, 'cost_present': False, 'cost_usd': None,
                           'outcome': 'ambiguous' if reserved else 'not_sent'}
    rows = replacement.messages.read_transcript(sid)
    assert [row.as_wire_row()['content'] for row in rows] == [interruption_notice(reserved=reserved)]


@pytest.mark.parametrize('path', ['cancel-paused', 'cancel-first', 'fifo', 'unknown'])
def test_unspent_terminal_paths_preserve_case_and_notice_after_retirement(tmp_path, path):
    store = storage_handle(tmp_path / 'case')
    other = storage_handle(tmp_path / 'case')
    sid = 'fixture-session'
    seed_session(store, sid, source='gui')
    epoch = store.runtime.begin_epoch(instance_id='a' * 32)
    grant = VerificationGrant('fixture/case', 'fixture', 'operator', sid, 'requesty', 'lab/model', 'a' * 32)
    payload = admission_payload(grant, SessionRef('fixture', sid), None)

    def control(action):
        return store.admissions.provider_verification_control(epoch=epoch, grant=asdict(grant), action=action)

    def admit(request_id, **kwargs):
        return store.admissions.admit(epoch=epoch, principal_id=grant.subject, session_id=sid,
                                      request_id=request_id, payload=payload, **kwargs)

    admitted, created = admit('original')
    assert created
    aid = admitted.admission_id
    if path != 'cancel-first':
        assert control('pause')['phase'] == 'bound_unsent'

    if path.startswith('cancel'):
        for _ in range(2):
            cancelled = other.admissions.cancel(epoch=epoch, admission_id=aid)
            assert (cancelled.status, cancelled.outcome) == ('terminal', 'cancelled')
    else:
        claim = store.admissions.claim(epoch=epoch, session_id=sid)
        with pytest.raises(AuthorityRefusal, match='provider_verification_paused'):
            store.admissions.reserve_provider_verification(epoch=epoch, admission_id=aid, generation=claim.generation)
        if path == 'unknown':
            epoch = store.runtime.begin_epoch(instance_id='b' * 32)
            assert store.admissions.recover(epoch=epoch) == 1
            store.admissions.resolve_unknown(epoch=epoch, admission_id=aid, generation=claim.generation)
        else:
            store.admissions.settle(epoch=epoch, admission_id=aid, generation=claim.generation, outcome='failed',
                                     boundary=VerificationExchange(reply=None),
                                     result={'result': {'verification': verification_evidence(sid, 'original')}})

    outcome = 'not_sent' if path == 'cancel-first' else 'paused_not_sent'
    expected = {'case_id': grant.case_id, 'session_id': sid, 'paused': path != 'cancel-first', 'phase': 'settled',
                'outcome': outcome, 'receipt': {'admission_id': aid, 'submission_id': 'original', 'status': 'terminal'}}
    assert control('status') == expected
    receipt = store.admissions.settled_result(admission_id=aid).result['result']['verification']
    assert receipt == {**verification_evidence(sid, 'original'), 'outcome': outcome}
    notices = [row.as_wire_row()['content'] for row in store.messages.read_transcript(sid)]
    assert notices == [interruption_notice(reserved=False)]
    replayed, created = admit('original')
    assert not created and replayed.admission_id == aid and replayed.status == 'terminal'
    with pytest.raises(AuthorityRefusal, match='admission_conflict|provider_verification_paused'):
        admit('second')
    assert store.sessions.delete(sid, media_root=str(tmp_path / 'media'))
    assert control('status') == expected
    reclaim_tombstones(other)
    with pytest.raises(AuthorityRefusal, match='^not_found$'):
        other.admissions.settled_result(admission_id=aid)
    assert control('status') == expected
    assert control('pause') == {**expected, 'paused': True}


@pytest.mark.parametrize('operation', ['replace', 'supersede'])
def test_generic_queue_retirement_cannot_repurpose_verification(tmp_path, operation):
    store = storage_handle(tmp_path / 'case')
    sid = 'fixture-session'
    seed_session(store, sid, source='gui')
    epoch = store.runtime.begin_epoch(instance_id='a' * 32)
    grant = VerificationGrant('fixture/case', 'fixture', 'operator', sid, 'requesty', 'lab/model', 'a' * 32)
    row, _ = store.admissions.admit(epoch=epoch, principal_id=grant.subject, session_id=sid, request_id='verify',
                                    payload=admission_payload(grant, SessionRef('fixture', sid), None))
    args = {'replaces': QueuedReplacement(row.admission_id)} if operation == 'replace' else {'supersedes': row.admission_id}
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        store.admissions.admit(epoch=epoch, principal_id=grant.subject, session_id=sid,
                               request_id='other', payload={'text': 'synthetic replacement'}, **args)
    assert store.admissions.get(admission_id=row.admission_id).status == 'queued'


def test_verification_replace_cannot_win_against_explicit_cancel(tmp_path):
    home = tmp_path / 'case'
    store, replacement = storage_handle(home), storage_handle(home)
    sid = 'fixture-session'
    seed_session(store, sid, source='gui')
    epoch = store.runtime.begin_epoch(instance_id='a' * 32)
    grant = VerificationGrant('fixture/case', 'fixture', 'operator', sid, 'requesty', 'lab/model', 'a' * 32)
    row, _ = store.admissions.admit(epoch=epoch, principal_id=grant.subject, session_id=sid, request_id='verify',
                                    payload=admission_payload(grant, SessionRef('fixture', sid), None))
    fence = Barrier(2, timeout=5)

    def replace():
        fence.wait()
        for _ in range(2):
            with pytest.raises(AuthorityRefusal, match='^(invalid_params|admission_started)$'):
                replacement.admissions.admit(epoch=epoch, principal_id=grant.subject, session_id=sid,
                                             request_id='other', payload={'text': 'synthetic successor'},
                                             replaces=QueuedReplacement(row.admission_id))

    with ThreadPoolExecutor(max_workers=1) as worker:
        attempt = worker.submit(replace)
        fence.wait()
        result = store.admissions.cancel(epoch=epoch, admission_id=row.admission_id)
        attempt.result(timeout=10)
    assert (result.status, result.outcome) == ('terminal', 'cancelled')
    assert store.admissions.claim(epoch=epoch, session_id=sid) is None
    status = store.admissions.provider_verification_control(epoch=epoch, grant=asdict(grant), action='status')
    assert status['outcome'] == 'not_sent' and not status['paused']
    assert status['receipt']['admission_id'] == row.admission_id


@pytest.mark.parametrize('case', ['ordinary', 'ordinary-capture', 'unpaused', 'paused', 'reserved',
                                  'reserved-unsent', 'unattributed-with-echo', 'verified-with-mismatch', 'verified'])
def test_same_owner_unknown_resolution_preserves_exact_settlement(tmp_path, case):
    store = storage_handle(tmp_path / 'case')
    sid, submission_id = 'fixture-session', 'original'
    seed_session(store, sid, source='gui')
    epoch = store.runtime.begin_epoch(instance_id='a' * 32)
    grant = VerificationGrant('fixture/case', 'fixture', 'operator', sid, 'requesty', 'lab/model', 'a' * 32)
    verification = not case.startswith('ordinary')
    payload = admission_payload(grant, SessionRef('fixture', sid), None) if verification else {'text': 'ordinary chat'}
    row, created = store.admissions.admit(epoch=epoch, principal_id=grant.subject, session_id=sid,
                                          request_id=submission_id, payload=payload)
    assert created
    aid = row.admission_id
    claim = store.admissions.claim(epoch=epoch, session_id=sid)
    assert claim.admission_id == aid
    identity = dict(epoch=epoch, admission_id=aid, generation=claim.generation)
    attributed = case in {'verified-with-mismatch', 'verified'}
    sent = case in {'reserved', 'reserved-unsent', 'unattributed-with-echo'} or attributed
    if sent:
        store.admissions.reserve_provider_verification(**identity)
    if case in {'paused', 'reserved'}:
        store.admissions.provider_verification_control(epoch=epoch, grant=asdict(grant), action='pause')
    notice = 'Ordinary interruption notice.'
    captured = None
    reply = ''
    if verification:
        evidence = verification_evidence(sid, submission_id, reserved=sent and case != 'reserved-unsent')
        if attributed or case == 'unattributed-with-echo':
            stamp = payload[VERIFICATION_MARKER]
            assert isinstance(stamp, dict)
            nonce = stamp['nonce']
            reply = 'wrong-captured-text' if case == 'verified-with-mismatch' else nonce
            evidence.update(outcome='verified' if attributed else 'unattributed', http_status=200,
                            served_model=grant.model, nonce_match=True, request_id='req_fixture',
                            cost_present=attributed, cost_usd=0 if attributed else None)
        captured = CapturedResult('completed' if attributed else 'failed', {'result': {
            'verification': evidence, 'final_response': reply, 'verification_cleanup_complete': attributed,
        }})
    elif case == 'ordinary-capture':
        captured = CapturedResult('completed', {'result': {'final_response': 'Ordinary captured answer.'}})
    assert store.admissions.mark_unknown(**identity) == 'unknown'
    with pytest.raises(AuthorityRefusal, match='^stale_generation$'):
        store.admissions.resolve_unknown(**{**identity, 'generation': claim.generation + 1}, captured=captured, notice=notice)
    settled = store.admissions.resolve_unknown(**identity, captured=captured, notice=notice)
    assert store.admissions.resolve_unknown(**identity, captured=captured, notice=notice) == settled
    assert (settled.status, settled.generation) == ('terminal', claim.generation)
    assert store.admissions.claim(epoch=epoch, session_id=sid) is None
    transcript = [m.as_wire_row() for m in store.messages.read_transcript(sid)]
    saved = store.admissions.settled_result(admission_id=aid)
    if case == 'ordinary':
        assert settled.outcome == 'interrupted' and saved is None
        assert [m['content'] for m in transcript] == [notice]
    elif case == 'ordinary-capture':
        assert captured is not None and saved is not None
        assert settled.outcome == 'completed' and saved.result == captured.result
        assert transcript == []
    else:
        expected = {'paused': 'paused_not_sent', 'reserved': 'ambiguous', 'reserved-unsent': 'ambiguous', 'unpaused': 'not_sent',
                    'unattributed-with-echo': 'unattributed', 'verified-with-mismatch': 'unattributed',
                    'verified': 'verified'}[case]
        status = store.admissions.provider_verification_control(epoch=epoch, grant=asdict(grant), action='status')
        assert status['phase'] == 'settled' and status['outcome'] == expected
        assert ('trace' in status) == sent
        assert saved.result['result']['verification']['outcome'] == expected
        assert settled.outcome == ('completed' if case == 'verified' else 'failed')
        if case == 'paused':
            assert [m['content'] for m in transcript] == [interruption_notice(reserved=False)]
            assert captured is not None
            assert captured.result['result']['verification']['outcome'] == 'not_sent'
        else:
            assert [m['role'] for m in transcript] == ['user', 'assistant']
            if case == 'verified':
                assert transcript[-1]['content'] == saved.result['result']['final_response'] == reply
            else:
                assert transcript[-1].get('display_kind') == 'failed_turn'
                assert not saved.result['result'].get('final_response')


@pytest.mark.parametrize('broken', [
    'outcome', 'http_status', 'served_model', 'request_id', 'nonce_match', 'cost_present', 'cost_usd',
    'session_id', 'submission_id', 'trace', 'cleanup', 'negative-cost', 'boolean-cost', 'infinite-cost',
    'malformed-body', 'missing-boundary', 'unspent', 'paused', 'valid',
])
def test_marker_terminalizes_allowlisted_evidence_and_releases_fifo(tmp_path, broken):
    store = storage_handle(tmp_path / 'case')
    sid, submission_id = 'fixture-session', 'verification-input'
    seed_session(store, sid, source='gui')
    epoch = store.runtime.begin_epoch(instance_id='a' * 32)
    grant = VerificationGrant('fixture/case', 'fixture', 'operator', sid, 'requesty', 'lab/model', 'a' * 32)
    payload = admission_payload(grant, SessionRef('fixture', sid), None)
    stamp = payload[VERIFICATION_MARKER]
    assert isinstance(stamp, dict)
    nonce = stamp['nonce']
    admitted, _ = store.admissions.admit(epoch=epoch, principal_id=grant.subject, session_id=sid,
                                         request_id=submission_id, payload=payload)
    claim = store.admissions.claim(epoch=epoch, session_id=sid)
    assert claim.admission_id == admitted.admission_id
    identity = dict(epoch=epoch, admission_id=admitted.admission_id, generation=claim.generation)
    spent = broken not in {'unspent', 'paused'}
    if spent:
        store.admissions.reserve_provider_verification(**identity)
    if broken == 'paused':
        store.admissions.provider_verification_control(epoch=epoch, grant=asdict(grant), action='pause')
    following, _ = store.admissions.admit(epoch=epoch, principal_id=grant.subject, session_id=sid,
                                           request_id='next', payload={'text': 'ordinary queued input'})
    expected = verification_evidence(sid, submission_id, reserved=spent)
    observation = {**expected, 'outcome': 'verified', 'http_status': 200, 'served_model': grant.model,
                   'request_id': 'req_Synthetic', 'nonce_match': True, 'cost_present': True, 'cost_usd': 0}
    invalid = {'http_status': '200', 'served_model': 'wrong-model', 'request_id': 'unsafe/credential',
               'nonce_match': 'true', 'cost_present': False, 'cost_usd': None, 'session_id': 'wrong-session',
               'submission_id': 'wrong-request', 'trace': 'wrong-trace'}
    raw = {'verification': {**observation, 'completion_id': 'unvetted', 'extra': 'do-not-store'},
           'final_response': nonce, 'verification_cleanup_complete': broken != 'cleanup',
           'messages': [{'content': 'do-not-store'}], 'warning': 'do-not-store'}
    if broken in invalid:
        raw['verification'][broken] = invalid[broken]
    elif broken == 'outcome':
        raw['verification'].pop('outcome')
    elif broken.endswith('-cost'):
        raw['verification']['cost_usd'] = {'negative-cost': -1, 'boolean-cost': True, 'infinite-cost': float('inf')}[broken]
    if broken == 'missing-boundary':
        settled = store.admissions.settle(**identity, outcome='completed', result={'result': {'final_response': nonce}})
    else:
        store.admissions.mark_unknown(**identity)
        captured = CapturedResult('completed', {'result': [] if broken == 'malformed-body' else raw})
        settled = store.admissions.resolve_unknown(**identity, captured=captured)
        assert store.admissions.resolve_unknown(**identity, captured=captured) == settled
    saved = store.admissions.settled_result(admission_id=admitted.admission_id)
    assert saved is not None
    receipt = saved.result['result']['verification']
    if broken in {'valid', 'cleanup'}:
        expected = {**observation, 'outcome': 'verified' if broken == 'valid' else 'unattributed'}
    elif broken == 'paused':
        expected['outcome'] = 'paused_not_sent'
    assert receipt == expected
    assert saved.result['result']['final_response'] == (nonce if broken == 'valid' else '')
    assert not {'messages', 'warning', 'verification_cleanup_complete'} & saved.result['result'].keys()
    assert (settled.status, settled.outcome) == ('terminal', 'completed' if broken == 'valid' else 'failed')
    assert store.admissions.provider_verification_control(epoch=epoch, grant=asdict(grant), action='status')[
        'outcome'] == receipt['outcome']
    transcript = [item.as_wire_row() for item in store.messages.read_transcript(sid)]
    assert (transcript[-1]['content'] == nonce) == (broken == 'valid')
    assert (transcript[-1].get('display_kind') == 'failed_turn') == (broken != 'valid')
    assert store.admissions.claim(epoch=epoch, session_id=sid).admission_id == following.admission_id
