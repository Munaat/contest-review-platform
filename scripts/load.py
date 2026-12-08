"""Нагрузка для дашборда и трасс (ПР10).

Запуск после docker compose up: python scripts/load.py [число прогонов demo.py]
Ждёт готовности сервисов, несколько раз прогоняет сквозной сценарий demo.py
(трассы review-service -> problem-service, сообщения RabbitMQ), затем минуту шлёт
смешанные запросы, в том числе ошибочные (404, 422), чтобы на панели Errors
было что показать. Нужен только httpx: pip install httpx
"""
import os
import random
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx

RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 3
PROBLEM, REVIEW = "http://localhost:8003", "http://localhost:8006"
http = httpx.Client(timeout=10)


def wait_ready(timeout: float = 180) -> None:
    deadline = time.time() + timeout
    for url in (PROBLEM, REVIEW, "http://localhost:8004", "http://localhost:8005"):
        while True:
            try:
                if http.get(url + "/openapi.json").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.time() > deadline:
                sys.exit(f"{url} не отвечает")
            time.sleep(2)
    print("сервисы готовы")


wait_ready()
demo = Path(__file__).with_name("demo.py")
for i in range(1, RUNS + 1):
    print(f"== прогон demo.py {i}/{RUNS}")
    subprocess.run([sys.executable, str(demo)], check=True, stdout=subprocess.DEVNULL,
                   env={**os.environ, "PYTHONIOENCODING": "utf-8"})

print("== смешанные запросы в течение 60 с")
problems = [p["id"] for p in http.get(PROBLEM + "/api/problems", params={"count": 50}).json()["items"]]
end, sent = time.time() + 60, 0
while time.time() < end:
    roll = random.random()
    if roll < 0.45 and problems:
        http.get(f"{PROBLEM}/api/problems/{random.choice(problems)}")
    elif roll < 0.6:
        http.get(f"{PROBLEM}/api/problems/{uuid.uuid4()}")                     # 404
    elif roll < 0.85:
        http.get(f"{REVIEW}/api/works", params={"count": 20})
    elif roll < 0.95:
        http.post(f"{REVIEW}/api/works/{uuid.uuid4()}:grade", json={           # 404
            "reviewer_id": str(uuid.uuid4()), "scores": [{"criterion_id": str(uuid.uuid4()), "points": 1}]})
    else:
        http.post(f"{PROBLEM}/api/problems", json={"title": ""})               # 422
    sent += 1
    time.sleep(random.uniform(0.05, 0.25))
print(f"отправлено {sent} запросов; Grafana: http://localhost:3000, Jaeger: http://localhost:16686")
