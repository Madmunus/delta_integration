"""Простое нагрузочное тестирование HTTP-эндпоинтов Delta.

Запуск (из корня проекта):
    .\\.venv\\Scripts\\python.exe scripts/load_test.py

Скрипт:
- копирует рабочую delta.db во временный файл;
- поднимает отдельный экземпляр приложения на 127.0.0.1:5099;
- выполняет сценарии с несколькими параллельными "пользователями";
- печатает сводку по задержкам/ошибкам;
- останавливает сервер и удаляет временную БД.
"""
from __future__ import annotations

import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from http.cookiejar import CookieJar
from typing import Any


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST = "127.0.0.1"
PORT = 5099
BASE = f"http://{HOST}:{PORT}"
PYTHON = sys.executable

# Нагрузка: количество параллельных пользователей и повторов сценария.
USERS = 10
ROUNDS_PER_USER = 5
WARMUP_ROUNDS = 2
TIMEOUT = 15

# Read-only сценарий после входа.
PAGES = [
    "/dashboard",
    "/clients",
    "/tasks",
    "/contracts",
    "/documents",
    "/reports/clients",
    "/reports/tasks",
    "/deadlines/calendar",
    "/deadlines/notifications",
]

ADMIN_EMAIL = "admin@delta.local"
ADMIN_PASSWORD = "Zvezda#Kod2026!"


@dataclass
class Sample:
    name: str
    ok: bool
    status: int
    ms: float
    bytes: int = 0
    error: str = ""


@dataclass
class Stats:
    samples: list[Sample] = field(default_factory=list)

    def add(self, sample: Sample) -> None:
        self.samples.append(sample)

    def summary(self) -> dict[str, Any]:
        by_name: dict[str, list[Sample]] = {}
        for s in self.samples:
            by_name.setdefault(s.name, []).append(s)

        rows: list[dict[str, Any]] = []
        for name, items in by_name.items():
            times = [i.ms for i in items]
            ok = [i for i in items if i.ok]
            errors = [i for i in items if not i.ok]
            rows.append({
                "name": name,
                "count": len(items),
                "ok": len(ok),
                "errors": len(errors),
                "avg_ms": statistics.mean(times) if times else 0,
                "p50_ms": statistics.median(times) if times else 0,
                "p95_ms": percentile(times, 95),
                "max_ms": max(times) if times else 0,
                "min_ms": min(times) if times else 0,
                "rps": 0.0,
            })
        rows.sort(key=lambda r: (r["errors"] * -1, r["p95_ms"] * -1), reverse=False)
        return {"rows": rows, "total": len(self.samples),
                "errors": sum(1 for s in self.samples if not s.ok)}


def percentile(values: list[float], p: int) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100)
    f = int(k)
    c = min(f + 1, len(ordered) - 1)
    if f == c:
        return ordered[f]
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def wait_port(host: str, port: int, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last_error = None
    while time.time() < deadline:
        try:
            req = urllib.request.Request(f"http://{host}:{port}/login")
            with urllib.request.urlopen(req, timeout=2) as resp:
                resp.read(256)
                return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(0.3)
    raise RuntimeError(f"Сервер не поднялся за {timeout} с: {last_error}")


def start_server(tmp_db: str) -> subprocess.Popen:
    code = r"""
import os
from engine.config import DevelopmentConfig
DevelopmentConfig.SQLALCHEMY_DATABASE_URI = os.environ['DELTA_DATABASE_URL']
DevelopmentConfig.WTF_CSRF_ENABLED = False
DevelopmentConfig.LOGIN_FAILURE_THRESHOLD = 999999
DevelopmentConfig.LOGIN_FAILURE_WINDOW_SECONDS = 1
DevelopmentConfig.LOGIN_LOCKOUT_SECONDS = 1
DevelopmentConfig.SCHEDULER_ENABLED = False
from app import create_app
app = create_app('development')
app.config['WTF_CSRF_ENABLED'] = False
app.config['SCHEDULER_ENABLED'] = False
app.config['LOGIN_FAILURE_THRESHOLD'] = 999999
app.run(host=os.environ['HOST'], port=int(os.environ['PORT']), threaded=True, use_reloader=False)
"""
    env = os.environ.copy()
    env["DELTA_DATABASE_URL"] = "sqlite:///" + tmp_db.replace("\\", "/")
    env["DELTA_ENV"] = "development"
    env["HOST"] = HOST
    env["PORT"] = str(PORT)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.Popen(
        [PYTHON, "-c", code],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def make_opener() -> urllib.request.OpenerDirector:
    jar = CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def fetch(opener: urllib.request.OpenerDirector, name: str, path: str,
          data: dict | None = None) -> Sample:
    url = BASE + path
    body = None
    headers = {}
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if data else "GET")
    started = time.perf_counter()
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            payload = resp.read()
            ms = (time.perf_counter() - started) * 1000
            return Sample(name=name, ok=200 <= resp.status < 400,
                          status=resp.status, ms=ms, bytes=len(payload))
    except urllib.error.HTTPError as exc:
        payload = exc.read() if exc.fp else b""
        ms = (time.perf_counter() - started) * 1000
        return Sample(name=name, ok=False, status=exc.code, ms=ms,
                      bytes=len(payload), error=f"HTTP {exc.code}")
    except Exception as exc:  # noqa: BLE001
        ms = (time.perf_counter() - started) * 1000
        return Sample(name=name, ok=False, status=0, ms=ms, error=str(exc))


def login(opener: urllib.request.OpenerDirector) -> Sample:
    # GET login page first (sets any cookies), then POST.
    first = fetch(opener, "GET /login", "/login")
    if not first.ok:
        return first
    return fetch(opener, "POST /login", "/login", {
        "email": ADMIN_EMAIL,
        "password": ADMIN_PASSWORD,
    })


def user_scenario(user_id: int, rounds: int) -> list[Sample]:
    samples: list[Sample] = []
    opener = make_opener()
    login_sample = login(opener)
    samples.append(login_sample)
    if not login_sample.ok:
        return samples
    for _ in range(rounds):
        for path in PAGES:
            samples.append(fetch(opener, f"GET {path}", path))
    return samples


def run_load(users: int, rounds: int, label: str) -> dict:
    stats = Stats()
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=users) as pool:
        futures = [pool.submit(user_scenario, i, rounds) for i in range(users)]
        for future in as_completed(futures):
            for sample in future.result():
                stats.add(sample)
    elapsed = time.perf_counter() - started
    summary = stats.summary()
    for row in summary["rows"]:
        row["rps"] = row["count"] / elapsed if elapsed else 0
    summary["label"] = label
    summary["elapsed_s"] = elapsed
    summary["users"] = users
    summary["rounds_per_user"] = rounds
    summary["total_rps"] = summary["total"] / elapsed if elapsed else 0
    return summary


def print_summary(summary: dict) -> None:
    print(f"\n=== {summary['label']} ===")
    print(f"Пользователей: {summary['users']}, повторов на пользователя: {summary['rounds_per_user']}")
    print(f"Всего запросов: {summary['total']}, ошибок: {summary['errors']}, "
          f"время: {summary['elapsed_s']:.2f} с, общий RPS: {summary['total_rps']:.2f}")
    header = f"{'Эндпоинт':<28} {'Кол-во':>7} {'OK':>6} {'Err':>5} {'Avg':>9} {'P50':>9} {'P95':>9} {'Max':>9}"
    print(header)
    print("-" * len(header))
    for row in summary["rows"]:
        print(f"{row['name']:<28} {row['count']:>7} {row['ok']:>6} {row['errors']:>5} "
              f"{row['avg_ms']:>8.1f}мс {row['p50_ms']:>8.1f}мс {row['p95_ms']:>8.1f}мс {row['max_ms']:>8.1f}мс")


def main() -> int:
    src_db = os.path.join(ROOT, "delta.db")
    if not os.path.exists(src_db):
        print(f"Не найдена БД: {src_db}")
        return 2

    tmp_dir = tempfile.mkdtemp(prefix="delta-load-")
    tmp_db = os.path.join(tmp_dir, "delta.db")
    shutil.copy2(src_db, tmp_db)

    server = start_server(tmp_db)
    log_lines: list[str] = []

    def drain_output() -> None:
        assert server.stdout is not None
        for line in server.stdout:
            log_lines.append(line.rstrip())
            if len(log_lines) > 200:
                del log_lines[:100]

    reader = threading.Thread(target=drain_output, daemon=True)
    reader.start()

    try:
        wait_port(HOST, PORT, timeout=40)
        # Прогрев (не учитываем в итоговой сводке).
        warmup = run_load(users=2, rounds=WARMUP_ROUNDS, label="Прогрев")
        print_summary(warmup)

        main_run = run_load(users=USERS, rounds=ROUNDS_PER_USER, label="Основной прогон")
        print_summary(main_run)

        peak = run_load(users=20, rounds=3, label="Пиковый прогон")
        print_summary(peak)

        # Сводка для человека.
        print("\n=== Итог ===")
        total = main_run["total"] + peak["total"]
        errors = main_run["errors"] + peak["errors"]
        print(f"Суммарно запросов (без прогрева): {total}")
        print(f"Суммарно ошибок: {errors}")
        if errors == 0:
            print("Ошибок HTTP/таймаутов не зафиксировано.")
        else:
            print("Есть ошибки — см. строки Err в таблицах выше.")
        print("Примечание: тест выполнялся против локального Flask dev-сервера (threaded=True)")
        print("на копии delta.db; это проверка прикладной производительности/стабильности,")
        print("а не эталон production-нагрузки за reverse proxy/WSGI.")
        return 0 if errors == 0 else 1
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)
        # Если были ошибки запуска, покажем хвост лога.
        if log_lines:
            tail = [line for line in log_lines[-20:] if line.strip()]
            if tail:
                print("\n[Лог сервера, хвост]")
                for line in tail:
                    print(line)


if __name__ == "__main__":
    raise SystemExit(main())
