from cielink.workflow import build_workflow


def test_order_without_receipt_and_phone_needs_follow_up():
    result = build_workflow(
        {'outcome': 'order', 'receipt': None, 'phone': None},
        [{'type': 'playback_ended', 'offset_ms': 40, 'text': 'Заявка оформлена.'}],
    )
    assert result['status'] == 'ready'
    assert {task['id'] for task in result['tasks']} == {'crm-verification', 'missing-contact'}
    assert result['priority'] == 'high'


def test_coverage_task_contains_address():
    result = build_workflow(
        {'outcome': 'coverage_request', 'coverage_status': 'unknown', 'address': 'улица Тестовая, дом 4'},
        [{'type': 'final', 'offset_ms': 12, 'text': 'Проверьте адрес'}],
    )
    assert [task['id'] for task in result['tasks']] == ['coverage-check']
    assert 'улица Тестовая' in result['tasks'][0]['detail']
    assert result['tasks'][0]['source_event']['offset_ms'] == 12


def test_quality_tasks_are_deduplicated_and_clear_is_explicit():
    result = build_workflow(
        {'outcome': 'disconnected', 'receipt': None},
        [
            {'type': 'playback_interrupted', 'offset_ms': 4},
            {'type': 'offer_verified', 'offset_ms': 3},
        ],
        [{'code': 'price_mismatch'}],
        {'status': 'missing'},
    )
    assert result['status'] == 'ready'
    assert [task['id'] for task in result['tasks']] == ['offer-review', 'interrupted-call', 'delivery-review', 'analysis-review']

    assert build_workflow({'outcome': 'no_action'}, [], [], {'status': 'complete'}) == {
        'status': 'clear', 'open': 0, 'priority': None, 'tasks': []
    }


def test_farewell_after_address_creates_follow_up_task():
    result = build_workflow(
        {'outcome': 'no_action', 'address': 'улица Тестовая, дом 4', 'offer': {'offer_id': 'demo'}},
        [{'type': 'final', 'offset_ms': 12, 'text': 'Пока'}],
        [],
        {'status': 'complete'},
    )

    assert [task['id'] for task in result['tasks']] == ['follow-up-lead']
    assert result['tasks'][0]['kind'] == 'follow_up'

def test_post_call_checks_latest_address_and_contact_without_editing_receipt(tmp_path):
    from cielink.review import ReviewStore

    store = ReviewStore(tmp_path / 'review.sqlite3')
    sid = store.start_session('application-review-test')
    for offset, kind, text in (
        (400, 'final', 'Улица Пушкина, дом 1, корпус 3.'),
        (700, 'final', 'Нет, корпус 5.'),
        (900, 'playback_ended', 'На какой номер специалист может вам позвонить?'),
        (1050, 'final', '8 900 000 12 34'),
        (1300, 'playback_ended', 'Номер заканчивается на 1, 2, 3, 4. Всё верно?'),
        (1450, 'final', 'Ой, точнее, 72 15.'),
    ):
        store.append_event(sid, kind, offset, text)
    receipt = {'receipt_id': 'training-receipt', 'session_id': sid, 'operation_type': 'order',
               'confirmed_terms': {'phone': '79000001234'}}
    store.finish_session(sid, 'order', address='Улица Пушкина, дом 1, корпус 3',
                         phone='+7 ••• ••• 12 34', receipt=receipt)
    detail = ReviewStore(store.db).detail(sid)
    fields = {field['field']: field for field in detail['application_review']['fields']}
    assert detail['receipt'] == receipt
    assert fields['address']['status'] == 'mismatch' and fields['address']['offset_ms'] == 700
    assert fields['address']['heard'].endswith('корпус 5')
    assert fields['phone']['status'] == 'mismatch' and fields['phone']['heard'] == '•• 7215'
    assert detail['workflow']['tasks'][0]['id'] == 'application-review'


def test_verified_contact_and_address_do_not_create_follow_up(tmp_path):
    from cielink.review import ReviewStore

    store = ReviewStore(tmp_path / 'review.sqlite3')
    sid = store.start_session('application-checked')
    store.append_event(sid, 'final', 1, 'Улица Пушкина, дом 3.')
    store.append_event(sid, 'text_displayed', 2, 'Назовите номер телефона.')
    store.append_event(sid, 'final', 3, '8 900 000 12 34')
    store.finish_session(sid, 'order', address='Улица Пушкина, дом 3', phone='+7 ••• ••• 12 34',
                         receipt={'receipt_id': 'receipt', 'session_id': sid, 'operation_type': 'order',
                                  'confirmed_terms': {'phone': '79000001234'}})
    detail = store.detail(sid)
    assert detail['application_review']['status'] == 'checked'
    assert detail['workflow']['tasks'] == []
