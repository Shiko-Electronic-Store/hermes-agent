"""A provider case lives longer than a socket, execution epoch, or native session."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from gateway.session_contract import SessionRef
from gateway.session_provider_verification import VerificationGrant, admission_payload
from persistence.core.errors import AuthorityRefusal
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def test_case_binding_and_post_reservation_survive_new_owner(tmp_path):
    store = storage_handle(tmp_path / 'isolated')
    sid = 'fixture-session'
    seed_session(store, sid, source='gui')
    epoch = store.runtime.begin_epoch(instance_id='one')
    ref = SessionRef('fixture', sid)
    grant = VerificationGrant('fixture/case', 'fixture', 'test-operator', sid, 'fixture-provider', 'lab/model')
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
