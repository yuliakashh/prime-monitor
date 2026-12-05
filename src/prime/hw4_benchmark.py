import argparse
import json
import os
import subprocess
import sys
import logging

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from time import perf_counter

from dotenv import load_dotenv


PG_SQL = """
SELECT
    (paid_at AT TIME ZONE 'UTC')::date AS day,
    COUNT(*) AS attempts,
    COUNT(*) FILTER (WHERE status = 'success') AS successful,
    ROUND(
        COALESCE(SUM(amount) FILTER (WHERE status = 'success'), 0)
        * 100
    )::bigint AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= :start
  AND paid_at < :end
GROUP BY 1
ORDER BY 1
"""


CH_SQL = """
SELECT
    toDate(paid_at, 'UTC') AS day,
    count() AS attempts,
    countIf(status = 'success') AS successful,
    toInt64(round(sumIf(amount, status = 'success') * 100))
        AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= toDateTime({start:String}, 'UTC')
  AND paid_at < toDateTime({end:String}, 'UTC')
GROUP BY day
ORDER BY day
"""


def peak_mib():
    if sys.platform == "win32":
        import psutil
        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def prepare_rows(rows, start, end):
    by_day = {
        str(row[0]): [int(row[1]), int(row[2]), int(row[3])]
        for row in rows
    }

    result = []
    day = start

    while day < end:
        key = day.isoformat()
        result.append([key] + by_day.get(key, [0, 0, 0]))
        day += timedelta(days=1)

    return result


def measure(fetch, start, end, repeats):
    # Прогрев: первый запрос не учитываем во времени
    expected = prepare_rows(fetch(), start, end)

    timings = []

    for _ in range(repeats):
        t0 = perf_counter()
        rows = fetch()
        elapsed = (perf_counter() - t0) * 1000

        timings.append(elapsed)

        current = prepare_rows(rows, start, end)

        if current != expected:
            raise ValueError("Результаты повторов различаются")

    return {
        "rows": expected,
        "times_ms": timings,
        "median_ms": median(timings),
        "peak_mib": peak_mib(),
        "pid": os.getpid()
    }


def run_worker(backend, start, end, repeats):
    root = Path(__file__).resolve().parents[2]
    load_dotenv(root / ".env")

    if backend == "pg":
        from sqlalchemy import create_engine, text

        engine = create_engine(os.environ["PRIME_DSN"])

        params = {
            "start": datetime.combine(
                start, datetime.min.time(), tzinfo=timezone.utc
            ),
            "end": datetime.combine(
                end, datetime.min.time(), tzinfo=timezone.utc
            )
        }

        query = text(PG_SQL)

        try:
            with engine.connect() as conn:

                def fetch():
                    return conn.execute(query, params).fetchall()

                return measure(fetch, start, end, repeats)
        finally:
            engine.dispose()

    else:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host=os.environ["CH_HOST"],
            port=int(os.environ["CH_PORT"]),
            database=os.environ["CH_DATABASE"],
            username=os.environ["CH_USER"],
            password=os.environ["CH_PASSWORD"],
            secure=os.environ["CH_SECURE"].lower()
            in ("1", "true", "yes")
        )

        params = {
            "start": f"{start} 00:00:00",
            "end": f"{end} 00:00:00"
        }

        try:
            def fetch():
                return client.query(
                    CH_SQL, parameters=params
                ).result_rows

            return measure(fetch, start, end, repeats)
        finally:
            client.close()


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--variant", type=int, required=True)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--worker", choices=["pg", "ch"])

    args = parser.parse_args()

    if args.variant < 1 or args.days < 1 or args.repeats < 3:
        parser.error("Нужны положительные вариант и период, минимум 3 повтора")

    start = date(2025, 4, 7) + timedelta(days=args.variant - 1)
    end = start + timedelta(days=args.days)

    if args.worker:
        result = run_worker(
            args.worker, start, end, args.repeats
        )
        print(json.dumps(result))
        return

    results = {}

    for backend in ["pg", "ch"]:
        command = [
            sys.executable,
            "-m", "prime.hw4_benchmark",
            "--variant", str(args.variant),
            "--days", str(args.days),
            "--repeats", str(args.repeats),
            "--worker", backend
        ]

        process = subprocess.run(
            command,
            capture_output=True,
            text=True
        )

        if process.returncode != 0:
            raise RuntimeError(f"Ошибка процесса {backend}")

        results[backend] = json.loads(process.stdout)

    pg = results["pg"]
    ch = results["ch"]

    for pg_row, ch_row in zip(pg["rows"], ch["rows"]):
        if pg_row != ch_row:
            print("Расхождение за дату:", pg_row[0])
            print("PostgreSQL:", pg_row)
            print("ClickHouse:", ch_row)
            raise ValueError("Результаты баз не совпадают")

    print("Результаты двух баз совпадают")
    print("Период:", start, "—", end - timedelta(days=1))
    print("Количество дней:", args.days)
    print("Попыток оплаты:", sum(row[1] for row in pg["rows"]))
    print("Дней с платежами:",
      sum(row[1] > 0 for row in pg["rows"]),
      "из", args.days)


    for backend, name in [
        ("pg", "PostgreSQL"),
        ("ch", "ClickHouse")
    ]:
        result = results[backend]

        print(f"\n{name}")
        print("PID процесса:", result["pid"])
        print("Повторы, мс:",
              [round(x, 2) for x in result["times_ms"]])
        print("Медиана, мс:",
              round(result["median_ms"], 2))
        print("Пик памяти, МиБ:",
              round(result["peak_mib"], 2))


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.ERROR,
        format="%(asctime)s %(levelname)s %(message)s"
    )

    try:
        main()
    except Exception as exc:
        logging.error("Ошибка выполнения: %s", type(exc).__name__)
        sys.exit(1)