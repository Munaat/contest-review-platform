"""Компонентные тесты наблюдаемости review-service (ПР10).

Проверяются RED-метрики и доменные метрики на /metrics, спаны входящих запросов,
передача контекста трассы в problem-service и trace_id в журнале. Вместо Jaeger спаны
пишутся в InMemorySpanExporter, вместо problem-service поднимается заглушка на uvicorn.
"""
import asyncio
import logging
import socket
import threading
import time
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from prometheus_client import REGISTRY

from app.clients import JuryInfo, ProblemClient
from app.main import create_app
from app.messaging import NullBroker
from app.observability import setup_tracing
from app.repositories import InMemoryAppealRepository, InMemoryWorkRepository
from app.service import ReviewService

EXPORTER = InMemorySpanExporter()
C1, C2 = uuid.uuid4(), uuid.uuid4()


# ------------------------------------------------------------ заглушка problem-service
class ProblemStub:
    """HTTP-сервер, отвечающий как problem-service и запоминающий заголовок traceparent."""

    def __init__(self) -> None:
        self.traceparents: list[str | None] = []
        stub = FastAPI()

        @stub.get("/api/problems/{problem_id}")
        async def get_problem(problem_id: str, request: Request):
            self.traceparents.append(request.headers.get("traceparent"))
            return {"id": problem_id, "max_score": 10, "criteria": [
                {"id": str(C1), "max_points": 6}, {"id": str(C2), "max_points": 4}]}

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(stub, port=self.port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        while not self.server.started:
            time.sleep(0.01)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(5)


class FakeContests:
    def __init__(self):
        self.jury = JuryInfo([uuid.uuid4() for _ in range(3)], uuid.uuid4())

    async def get_jury(self, contest_id):
        return self.jury


@pytest.fixture(scope="module")
def problem_stub():
    with ProblemStub() as stub:
        yield stub


@pytest.fixture()
def service(problem_stub):
    return ReviewService(InMemoryWorkRepository(), InMemoryAppealRepository(),
                         ProblemClient(f"http://127.0.0.1:{problem_stub.port}"), FakeContests(),
                         NullBroker("review"), deadline_seconds=60)


@pytest.fixture()
async def client(service):
    app = create_app()
    app.state.service = service
    setup_tracing("review-service", exporter=EXPORTER)
    EXPORTER.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def sample(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


async def start_work(service):
    return await service.on_solution_accepted({"payload": {
        "submission_id": str(uuid.uuid4()), "contest_id": str(uuid.uuid4()),
        "problem_id": str(uuid.uuid4()), "participant_id": str(uuid.uuid4())}})


def judges_of(work):
    return [a.reviewer_id for a in work.assignments if a.status.value == "active"]


async def grade(client, work, judge, a=5, b=3):
    return await client.post(f"/api/works/{work.id}:grade", json={
        "reviewer_id": str(judge), "comment": "ok",
        "scores": [{"criterion_id": str(C1), "points": a}, {"criterion_id": str(C2), "points": b}]})


# ------------------------------------------------------------ метрики
async def test_domain_metrics_follow_review_process(client, service):
    started = sample("review_works_started_total")
    judges_assigned = sample("review_assignments_total", role="judge")
    grades = sample("review_grades_total")
    approved = sample("review_works_approved_total", approved_by="judge")

    work = await start_work(service)
    j1, j2 = judges_of(work)
    assert (await grade(client, work, j1)).status_code == 200
    assert (await grade(client, work, j2)).status_code == 200

    assert sample("review_works_started_total") == started + 1
    assert sample("review_assignments_total", role="judge") == judges_assigned + 2
    assert sample("review_grades_total") == grades + 2
    assert sample("review_works_approved_total", approved_by="judge") == approved + 1


async def test_errors_are_counted_by_status(client):
    route = "/api/works/{work_id}:grade"
    before = sample("http_requests_total", method="POST", route=route, status="404")
    r = await client.post(f"/api/works/{uuid.uuid4()}:grade", json={
        "reviewer_id": str(uuid.uuid4()),
        "scores": [{"criterion_id": str(C1), "points": 1}, {"criterion_id": str(C2), "points": 1}]})
    assert r.status_code == 404
    assert sample("http_requests_total", method="POST", route=route, status="404") == before + 1

    text = (await client.get("/metrics")).text
    assert "review_works_started_total" in text and "http_request_duration_seconds_bucket" in text


async def test_unavailable_dependency_is_counted(client):
    before = sample("review_dependency_errors_total", dependency="problem-service")
    with pytest.raises(Exception):
        await ProblemClient("http://127.0.0.1:9").get_problem(uuid.uuid4())  # порт закрыт
    assert sample("review_dependency_errors_total", dependency="problem-service") == before + 1


# ------------------------------------------------------------ трассировка
async def test_grade_trace_continues_in_problem_service(client, service, problem_stub):
    """Оценка судьи — одна трасса: входящий запрос review-service -> обработчик ->
    вызов problem-service (httpx) -> запрос в problem-service, получивший traceparent."""
    work = await start_work(service)
    problem_stub.traceparents.clear()
    EXPORTER.clear()

    assert (await grade(client, work, judges_of(work)[0])).status_code == 200

    spans = {s.context.span_id: s for s in EXPORTER.get_finished_spans()}
    by_route = {s.attributes.get("http.route"): s for s in spans.values() if s.kind is SpanKind.SERVER}
    root = by_route["/api/works/{work_id}:grade"]
    (outgoing,) = [s for s in spans.values() if s.kind is SpanKind.CLIENT]
    callee = by_route["/api/problems/{problem_id}"]  # спан заглушки problem-service

    assert {s.context.trace_id for s in spans.values()} == {root.context.trace_id}
    assert callee.parent.span_id == outgoing.context.span_id

    def ancestors(span):
        while span.parent is not None:
            span = spans[span.parent.span_id]
            yield span
    assert root in ancestors(outgoing)
    assert any(s.attributes.get("review.work_id") == str(work.id) for s in spans.values())

    (traceparent,) = problem_stub.traceparents
    _, trace_id, parent_id, _ = traceparent.split("-")
    assert trace_id == format(root.context.trace_id, "032x")
    assert parent_id == format(outgoing.context.span_id, "016x")


async def test_log_records_carry_trace_id(client, service, caplog):
    """Строка журнала, написанная при обработке запроса, содержит trace_id его трассы:
    по нему из журнала переходят к трассе в Jaeger."""
    work = await start_work(service)
    EXPORTER.clear()
    with caplog.at_level(logging.INFO, logger="review"):
        await grade(client, work, judges_of(work)[0])

    (server,) = [s for s in EXPORTER.get_finished_spans()
                 if s.attributes.get("http.route") == "/api/works/{work_id}:grade"]
    (record,) = [r for r in caplog.records if "graded by" in r.getMessage()]
    assert record.otelTraceID == format(server.context.trace_id, "032x")
