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
