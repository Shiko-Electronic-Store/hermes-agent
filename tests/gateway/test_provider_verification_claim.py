"""A provider case lives longer than a socket, execution epoch, or native session."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from threading import Barrier

import pytest

from gateway.session_contract import SessionRef
from gateway.session_provider_verification import VerificationGrant, admission_payload
from persistence.authority.admissions import QueuedReplacement, VerificationExchange
from persistence.core.errors import AuthorityRefusal
from session_rules.provider_verification import interruption_notice, verification_evidence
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
