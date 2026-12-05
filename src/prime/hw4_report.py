import argparse
import logging
import os
import sqlite3
import time
import xml.etree.ElementTree as ET

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd
import requests

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

from prime.hw4_benchmark import PG_SQL, prepare_rows


ROOT = Path(__file__).resolve().parents[2]
CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"


def read_payments(first_day, end_day):
    engine = create_engine(os.environ["PRIME_DSN"])

    params = {
        "start": datetime.combine(
            first_day, datetime.min.time(),
            tzinfo=timezone.utc
        ),
        "end": datetime.combine(
            end_day, datetime.min.time(),
            tzinfo=timezone.utc
        )
    }

    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(PG_SQL), params
            ).fetchall()

        rows = prepare_rows(rows, first_day, end_day)

        df = pd.DataFrame(
            rows,
            columns=[
                "day", "attempts",
                "successful", "revenue_kopecks"
            ]
        )

        df["day"] = pd.to_datetime(df["day"])
        return df

    finally:
        engine.dispose()


def parse_rate(content, day, currency):
    root = ET.fromstring(content)

    rate_day = root.attrib["Date"]
    datetime.strptime(rate_day, "%d.%m.%Y")

    for item in root.findall("Valute"):
        if item.findtext("CharCode") == currency:

            unit_rate = item.findtext("VunitRate")

            if unit_rate:
                rate = Decimal(
                    unit_rate.replace(",", ".")
                )
            else:
                value = Decimal(
                    item.findtext("Value").replace(",", ".")
                )
                nominal = Decimal(item.findtext("Nominal"))
                rate = value / nominal

            if not rate.is_finite() or rate <= 0:
                raise ValueError("Некорректный курс")

            return {
                "request_day": day.strftime("%Y-%m-%d"),
                "rate_day": rate_day,
                "currency": currency,
                "rate": rate
            }

    raise ValueError("Валюта не найдена")


def fetch_rate(day, currency):
    date_req = day.strftime("%d/%m/%Y")

    for attempt in range(1, 4):
        try:
            response = requests.get(
                CBR_URL,
                params={"date_req": date_req},
                timeout=5
            )

            status = response.status_code

            if status == 429 or 500 <= status <= 599:
                reason = f"HTTP {status}"

            elif status != 200:
                reason = f"HTTP {status}"

                logging.warning(
                    "%s: попытка %s, %s",
                    date_req, attempt, reason
                )

                return None, reason

            else:
                try:
                    return parse_rate(
                        response.content, day, currency
                    ), None

                except (
                    ET.ParseError,
                    ValueError,
                    KeyError,
                    AttributeError,
                    TypeError,
                    ArithmeticError
                ):
                    reason = "Некорректный XML или курс"
                    logging.warning("%s: %s", date_req, reason)
                    return None, reason

        except (requests.Timeout, requests.ConnectionError) as exc:
            reason = type(exc).__name__

        except requests.RequestException as exc:
            reason = type(exc).__name__
            logging.warning("%s: %s", date_req, reason)
            return None, reason

        logging.warning(
            "%s: попытка %s, %s",
            date_req, attempt, reason
        )

        if attempt < 3:
            time.sleep(1)

    return None, reason


def init_db(db_path):
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS rates (
                    request_day TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    rate_day TEXT NOT NULL,
                    rate TEXT NOT NULL,
                    PRIMARY KEY (request_day, currency)
                )
            """)


def save_rate(db_path, rate):
    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            conn.execute("""
                INSERT INTO rates
                    (request_day, currency, rate_day, rate)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(request_day, currency)
                DO UPDATE SET
                    rate_day = excluded.rate_day,
                    rate = excluded.rate
            """, (
                rate["request_day"],
                rate["currency"],
                rate["rate_day"],
                str(rate["rate"])
            ))


def get_saved_rate(db_path, day, currency):
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row

        row = conn.execute("""
            SELECT *
            FROM rates
            WHERE request_day = ?
              AND currency = ?
        """, (
            day.strftime("%Y-%m-%d"),
            currency
        )).fetchone()

    return dict(row) if row is not None else None


def get_week_rates(db_path, first_day, last_day, currency):
    init_db(db_path)

    rows = []

    for day in pd.date_range(first_day, last_day):

        saved = get_saved_rate(db_path, day, currency)
        error = None

        if saved is not None:
            print(day.date(), "— из SQLite")

        else:
            print(day.date(), "— запрос к ЦБ")
            saved, error = fetch_rate(day, currency)

            if saved is not None:
                save_rate(db_path, saved)

        rows.append({
            "day": day,
            "currency": currency,
            "rate_day": saved["rate_day"] if saved else None,
            "rate": Decimal(saved["rate"]) if saved else None,
            "error": error
        })

    return pd.DataFrame(rows)


def build_report(payments, db_path, first_day, last_day, currency):

    rates = get_week_rates(
        db_path, first_day, last_day, currency
    )

    report = payments.merge(
        rates, on="day", how="left"
    )

    report["revenue_rub"] = report["revenue_kopecks"].apply(
        lambda x: Decimal(int(x)) / Decimal(100)
    )

    report["revenue_currency"] = report.apply(
        lambda row: (
            row["revenue_rub"] / row["rate"]
        ).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP
        )
        if pd.notna(row["rate"]) else None,
        axis=1
    )

    return report


def refresh_rate(db_path, day, currency):
    init_db(db_path)

    rate, error = fetch_rate(day, currency)

    if rate is None:
        raise ValueError(error)

    save_rate(db_path, rate)

    return rate


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--variant", type=int, required=True
    )

    parser.add_argument(
        "--cache",
        type=Path,
        default=ROOT / "data/hw4/rates.sqlite"
    )

    parser.add_argument("--output", type=Path)

    parser.add_argument(
        "--refresh-day",
        type=date.fromisoformat
    )

    args = parser.parse_args()

    if args.variant < 1:
        parser.error("Номер варианта должен быть положительным")

    load_dotenv(ROOT / ".env")

    first_day = date(2025, 4, 7) + timedelta(
        days=args.variant - 1
    )

    last_day = first_day + timedelta(days=6)
    end_day = last_day + timedelta(days=1)

    currency = ["USD", "CNY", "JPY"][
        (args.variant - 1) % 3
    ]

    print("Вариант:", args.variant)
    print("Период:", first_day, "—", last_day)
    print("Валюта:", currency)

    payments = read_payments(first_day, end_day)

    if args.refresh_day:

        if not first_day <= args.refresh_day <= last_day:
            parser.error("Дата обновления вне выбранной недели")

        updated = refresh_rate(
            args.cache, args.refresh_day, currency
        )

        print("Курс обновлён:", updated["rate"])

    report = build_report(
        payments, args.cache,
        first_day, last_day, currency
    )

    print(report.to_string(index=False))

    if args.output:
        args.output.parent.mkdir(
            parents=True, exist_ok=True
        )

        report.to_csv(args.output, index=False)

        print("Отчёт сохранён:", args.output)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s"
    )

    try:
        main()
    except Exception as exc:
        logging.error(
            "Ошибка выполнения: %s", type(exc).__name__
        )
        raise SystemExit(1)