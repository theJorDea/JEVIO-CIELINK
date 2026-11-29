"""Deterministic post-call actions for the local operator dashboard."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
import re


_PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_FAREWELL = re.compile(
    r'\b(?:до свидания|до встречи|всего доброго|пока|мне пора|заканчиваем)\b', re.IGNORECASE
)


def _event(type_: str, offset_ms: int | None, text: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"type": type_}
    if isinstance(offset_ms, int) and offset_ms >= 0:
        result["offset_ms"] = offset_ms
    if isinstance(text, str) and text:
        result["text"] = text[:180]
    return result


def _task(
    tasks: list[dict[str, Any]],
    *,
    id: str,
    kind: str,
    priority: str,
    title: str,
    detail: str,
    action: str,
    source: dict[str, Any] | None = None,
) -> None:
    if any(item["id"] == id for item in tasks):
        return
    item: dict[str, Any] = {
        "id": id,
        "kind": kind,
        "priority": priority,
        "status": "open",
        "title": title,
        "detail": detail,
        "action": action,
    }
    if source:
        item["source_event"] = source
    tasks.append(item)


def _source(events: Sequence[Mapping[str, Any]], *types: str) -> dict[str, Any] | None:
    wanted = set(types)
    for event in events:
        if event.get("type") in wanted:
            return _event(str(event["type"]), event.get("offset_ms"))
    return None


def _has_event(events: Sequence[Mapping[str, Any]], type_: str) -> bool:
    return any(event.get("type") == type_ for event in events)


def _has_finding(findings: Sequence[Mapping[str, Any]], *codes: str) -> bool:
    wanted = set(codes)
    return any(finding.get("code") in wanted for finding in findings)


def build_workflow(
    session: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]] = (),
    findings: Sequence[Mapping[str, Any]] = (),
    analysis: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build actionable follow-up tasks from immutable call evidence.

    This intentionally uses rules instead of an LLM. A task must be explainable
    from a stored call result or event, and the function is safe to run again.
    """
    events = list(events)
    findings = list(findings)
    analysis = analysis or {}
    outcome = session.get("outcome")
    coverage = session.get("coverage_status")
    receipt = session.get("receipt")
    receipt_ok = session.get('receipt_linked', isinstance(receipt, Mapping) and bool(receipt.get("receipt_id") or receipt.get("id")))
    address = session.get("address")
    tasks: list[dict[str, Any]] = []

    if outcome == "order":
        if not receipt_ok:
            _task(
                tasks,
                id="crm-verification",
                kind="crm_verification",
                priority="high",
                title="Проверить создание заявки",
                detail="Ассистент сообщил об оформлении, но подтверждающая квитанция CRM не сохранена.",
                action="Проверить журнал CRM",
                source=_source(events, "playback_ended", "text_displayed"),
            )
        if not session.get("phone"):
            _task(
                tasks,
                id="missing-contact",
                kind="follow_up",
                priority="high",
                title="Уточнить контакт клиента",
                detail="Для оформленной заявки не сохранён номер телефона.",
                action="Запросить номер телефона",
            )

    application = session.get('application_review')
    if isinstance(application, Mapping) and application['status'] == 'review':
        fields = [field for field in application['fields'] if field['status'] != 'match']
        source = next((field['offset_ms'] for field in fields if field['offset_ms'] is not None), None)
        _task(tasks, id='application-review', kind='quality_review', priority='high',
              title='Сверить данные заявки',
              detail='Проверьте поля по записи: ' + ', '.join(field['label'].lower() for field in fields) + '.',
              action='Сверить с записью', source=_event('final', source) if source is not None else None)

    if outcome == "coverage_request" or coverage == "unknown":
        address_detail = f" по адресу {address}" if address else ""
        _task(
            tasks,
            id="coverage-check",
            kind="coverage_check",
            priority="high",
            title="Проверить покрытие по адресу",
            detail=f"Нужно завершить проверку подключения{address_detail}.",
            action="Открыть проверку покрытия",
            source=_source(events, "final"),
        )

    if outcome == "handoff":
        _task(
            tasks,
            id="operator-review",
            kind="operator_review",
            priority="high",
            title="Проверить передачу специалисту",
            detail="Сохранена учебная передача вопроса оператору. Проверьте собранные данные и результат контакта.",
            action="Открыть передачу оператору",
            source=_source(events, "playback_ended", "text_displayed"),
        )

    if outcome == "no_action" and (address or isinstance(session.get("offer"), Mapping)):
        farewell = next(
            (event for event in events
             if isinstance(event.get("text"), str) and _FAREWELL.search(event["text"])),
            None,
        )
        if farewell is not None:
            _task(
                tasks,
                id="follow-up-lead",
                kind="follow_up",
                priority="medium",
                title="Вернуться к незавершённому подключению",
                detail="Клиент завершил разговор без заявки. Проверьте, нужен ли повторный контакт по собранным условиям.",
                action="Открыть разговор",
                source=_event("final", farewell.get("offset_ms")),
            )

    if outcome == "disconnected" and not receipt_ok:
        _task(
            tasks,
            id="interrupted-call",
            kind="quality_review",
            priority="medium",
            title="Проверить оборванный разговор",
            detail="Звонок завершился без подтверждённой операции. Проверьте, нужно ли перезвонить клиенту.",
            action="Открыть разговор",
            source=_source(events, "final", "playback_interrupted"),
        )

    if _has_finding(findings, "operation_unverified", "receipt_unverified", "operation_mismatch", "receipt_mismatch"):
        _task(
            tasks,
            id="crm-evidence",
            kind="crm_verification",
            priority="high",
            title="Сверить операцию с CRM",
            detail="Сверьте озвученную операцию и номер с квитанцией CRM этого звонка.",
            action="Открыть проверку CRM",
        )
    if _has_finding(findings, "price_mismatch", "price_unverified"):
        _task(
            tasks,
            id="offer-review",
            kind="quality_review",
            priority="high",
            title="Проверить озвученные условия",
            detail="Цена или условия предложения не подтверждены сохранённым предложением.",
            action="Сверить предложение",
        )

    interrupted = _has_event(events, "playback_interrupted")
    verified = _has_event(events, "offer_verified")
    if interrupted and verified:
        _task(
            tasks,
            id="delivery-review",
            kind="quality_review",
            priority="medium",
            title="Проверить перебивание ответа",
            detail="Ответ ассистента перебивали. Убедитесь, что клиент услышал актуальные условия предложения.",
            action="Перейти к перебиванию",
            source=_source(events, "playback_interrupted"),
        )

    analysis_status = analysis.get("status")
    if analysis_status in {"missing", "error"}:
        _task(
            tasks,
            id="analysis-review",
            kind="quality_review",
            priority="low",
            title="Проверить качество разговора вручную",
            detail="Автоматический разбор разговора не дал результата.",
            action="Открыть расшифровку",
        )

    tasks.sort(key=lambda item: (_PRIORITY_ORDER[item["priority"]], item["title"]))
    priority = tasks[0]["priority"] if tasks else None
    return {
        "status": "ready" if tasks else "clear",
        "open": len(tasks),
        "priority": priority,
        "tasks": tasks,
    }

