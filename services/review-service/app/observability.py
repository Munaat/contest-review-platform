"""Наблюдаемость сервиса (ПР10): метрики Prometheus и трассировка OpenTelemetry.

Метрики по модели RED отдаются на GET /metrics в текстовом формате Prometheus:
  http_requests_total               счётчик запросов (метод, маршрут, код ответа)  — Rate, Errors
  http_request_duration_seconds     гистограмма времени обработки                — Duration
  http_requests_in_progress         шкала: запросы, которые обрабатываются сейчас

Трассировка включается переменной OTEL_EXPORTER_OTLP_ENDPOINT (например, http://jaeger:4318).
Спаны входящих HTTP-запросов создаёт сам FastAPI (встроенная телеметрия, нужен только
глобальный TracerProvider), спаны запросов к БД, исходящих HTTP-вызовов и сообщений RabbitMQ —
инструментирование OpenTelemetry для SQLAlchemy, httpx и aio-pika. Спаны уходят в Jaeger по
OTLP/HTTP, контекст трассы передаётся между сервисами в заголовке traceparent (W3C Trace
Context), а в каждую строку журнала добавляются trace_id и span_id. Без переменной трассировка
выключена: тесты и CI работают как раньше.
"""
import logging
import os
import time

from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

log = logging.getLogger("observability")

REQUESTS = Counter("http_requests_total", "HTTP-запросы", ["method", "route", "status"])
DURATION = Histogram("http_request_duration_seconds", "Время обработки HTTP-запроса",
                     ["method", "route"],
                     buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0))
IN_PROGRESS = Gauge("http_requests_in_progress", "HTTP-запросы в обработке")

# служебные адреса не считаем: иначе опрос Prometheus раз в 5 с исказит RED-метрики
EXCLUDED = {"/metrics", "/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc"}
LOG_FORMAT = ("%(asctime)s %(levelname)s %(name)s "
              "[trace_id=%(otelTraceID)s span_id=%(otelSpanID)s]: %(message)s")

_provider = None  # TracerProvider, если трассировка включена


def setup_metrics(app: FastAPI) -> None:
    """Middleware с RED-метриками и эндпоинт /metrics."""

    @app.middleware("http")
    async def measure(request: Request, call_next):
        if request.url.path in EXCLUDED:
            return await call_next(request)
        IN_PROGRESS.inc()
        start = time.perf_counter()
        status = 500  # если обработчик упал необработанным исключением
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            IN_PROGRESS.dec()
            # шаблон маршрута (/api/works/{work_id}), а не сам путь: иначе метки размножатся
            route = getattr(request.scope.get("route"), "path", None) or "unmatched"
            REQUESTS.labels(request.method, route, str(status)).inc()
            DURATION.labels(request.method, route).observe(time.perf_counter() - start)

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


def skip_telemetry(scope) -> bool:
    """Служебные адреса не трассируем: FastAPI(telemetry={"exclude": skip_telemetry})."""
    return scope.get("path") in EXCLUDED


def setup_tracing(service_name: str, exporter=None):
    """Включает трассировку; возвращает TracerProvider или None, если она выключена.

    exporter передают тесты (InMemorySpanExporter); в работе адрес коллектора берётся
    из OTEL_EXPORTER_OTLP_ENDPOINT.
    """
    global _provider
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if _provider is not None or (exporter is None and not endpoint):
        return _provider

    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    _provider = TracerProvider(resource=Resource.create({
        "service.name": service_name,
        "service.namespace": "contest-platform",
    }))
    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        _provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    else:
        _provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(_provider)  # FastAPI берёт глобальный провайдер
    _instrument_libraries(_provider)
    log.info("tracing enabled for %s, exporter: %s", service_name, endpoint or exporter)
    return _provider


def instrument_engine(engine) -> None:
    """Спаны для запросов к PostgreSQL через SQLAlchemy (если трассировка включена)."""
    if _provider is None or engine is None:
        return
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, tracer_provider=_provider)


def _instrument_libraries(provider) -> None:
    """Автоинструментирование клиентов, которые есть в зависимостях сервиса."""
    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    except ImportError:
        pass
    try:
        from opentelemetry.instrumentation.aio_pika import AioPikaInstrumentor
        AioPikaInstrumentor().instrument(tracer_provider=provider)
    except ImportError:
        pass

    _add_trace_ids_to_logs()


def _add_trace_ids_to_logs() -> None:
    """Каждая запись журнала получает trace_id и span_id текущего спана: по trace_id
    из строки журнала находят всю трассу запроса в Jaeger."""
    from opentelemetry import trace

    make_record = logging.getLogRecordFactory()

    def record_with_trace(*args, **kwargs):
        record = make_record(*args, **kwargs)
        ctx = trace.get_current_span().get_span_context()
        record.otelTraceID = format(ctx.trace_id, "032x") if ctx.is_valid else "0"
        record.otelSpanID = format(ctx.span_id, "016x") if ctx.is_valid else "0"
        return record

    logging.setLogRecordFactory(record_with_trace)
    formatter = logging.Formatter(LOG_FORMAT, defaults={"otelTraceID": "0", "otelSpanID": "0"})
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
