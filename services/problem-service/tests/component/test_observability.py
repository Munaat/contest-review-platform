"""Компонентные тесты наблюдаемости problem-service (ПР10): метрики /metrics и спаны трассировки.

Приложение вызывается в памяти через ASGITransport, спаны пишутся в InMemorySpanExporter
вместо Jaeger.
"""
import uuid

import httpx
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from prometheus_client import REGISTRY

from app.main import create_app
from app.observability import setup_tracing
from app.repositories import InMemoryProblemRepository
from app.service import ProblemService

EXPORTER = InMemorySpanExporter()


@pytest.fixture()
async def client():
    app = create_app()
    app.state.service = ProblemService(InMemoryProblemRepository())
    setup_tracing("problem-service", exporter=EXPORTER)
    EXPORTER.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def sample(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def server_spans():
    return [s for s in EXPORTER.get_finished_spans() if s.kind is SpanKind.SERVER]


async def create_problem(client) -> dict:
    r = await client.post("/api/problems", json={
        "title": "Сумма", "statement": "Сложите два числа", "author_id": str(uuid.uuid4())})
    assert r.status_code == 201
    return r.json()


async def test_red_metrics_use_route_template_and_status(client):
    route = "/api/problems/{problem_id}"
    ok_before = sample("http_requests_total", method="GET", route=route, status="200")
    missing_before = sample("http_requests_total", method="GET", route=route, status="404")

    problem = await create_problem(client)
    assert (await client.get(f"/api/problems/{problem['id']}")).status_code == 200
    assert (await client.get(f"/api/problems/{uuid.uuid4()}")).status_code == 404

    # оба запроса — под одним шаблоном маршрута, а не под двумя разными путями
    assert sample("http_requests_total", method="GET", route=route, status="200") == ok_before + 1
    assert sample("http_requests_total", method="GET", route=route, status="404") == missing_before + 1
    assert sample("http_request_duration_seconds_count", method="GET", route=route) >= 2


async def test_metrics_endpoint_exposes_red_and_domain_metrics(client):
    created_before = sample("problem_problems_total", action="created")
    await create_problem(client)

    r = await client.get("/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    for name in ("http_requests_total", "http_request_duration_seconds_bucket",
                 "http_requests_in_progress", "problem_problems_total"):
        assert name in r.text
    assert sample("problem_problems_total", action="created") == created_before + 1
    # сам опрос /metrics в RED-метрики не попадает
    assert 'route="/metrics"' not in r.text


async def test_request_creates_server_span_with_route(client):
    problem = await create_problem(client)
    await client.get(f"/api/problems/{problem['id']}")

    spans = server_spans()
    assert [s.attributes["http.route"] for s in spans] == ["/api/problems", "/api/problems/{problem_id}"]
    assert spans[0].resource.attributes["service.name"] == "problem-service"


async def test_trace_context_from_caller_is_continued(client):
    """review-service передаёт контекст в заголовке traceparent: спан problem-service
    должен попасть в ту же трассу и стать дочерним для спана вызывающего сервиса."""
    trace_id, parent_id = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    problem = await create_problem(client)
    EXPORTER.clear()

    await client.get(f"/api/problems/{problem['id']}",
                     headers={"traceparent": f"00-{trace_id}-{parent_id}-01"})

    (span,) = server_spans()
    assert format(span.context.trace_id, "032x") == trace_id
    assert format(span.parent.span_id, "016x") == parent_id
