"""Доменные метрики контекста проверки (ПР10).

Технические RED-метрики HTTP собирает app.observability; здесь — показатели самого
процесса проверки, по которым видно, справляется ли жюри: сколько работ пришло,
сколько назначений просрочено, как часто судьи расходятся в оценках.
"""
from prometheus_client import Counter

WORKS_STARTED = Counter("review_works_started_total", "Работы, поставленные на проверку")
ASSIGNMENTS = Counter("review_assignments_total", "Назначения проверяющих", ["role"])
ASSIGNMENTS_EXPIRED = Counter("review_assignments_expired_total",
                              "Назначения, просроченные судьёй (переназначение)")
GRADES = Counter("review_grades_total", "Выставленные оценки")
DISCREPANCIES = Counter("review_discrepancies_total",
                        "Расхождения оценок судей, переданные арбитру")
APPROVED = Counter("review_works_approved_total", "Утверждённые итоговые оценки",
                   ["approved_by"])
APPEALS = Counter("review_appeals_total", "Апелляции", ["action"])  # filed | resolved
DEPENDENCY_ERRORS = Counter("review_dependency_errors_total",
                            "Недоступность сервисов-зависимостей", ["dependency"])
