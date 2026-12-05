import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import requests_mock

from dotenv import load_dotenv

from prime.hw4_report import (
    ROOT,
    CBR_URL,
    read_payments,
    build_report,
    refresh_rate,
    get_saved_rate
)


FIRST_DAY = date(2025, 5, 16)
LAST_DAY = date(2025, 5, 22)
CURRENCY = "USD"
FAILED_DAY = "19/05/2025"


def count_rates(db_path):
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM rates"
        ).fetchone()[0]


class TestHW4(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        load_dotenv(ROOT / ".env")

        cls.payments = read_payments(
            FIRST_DAY,
            LAST_DAY + timedelta(days=1)
        )

    def test_01_repeat_and_recovery(self):

        with tempfile.TemporaryDirectory() as folder:

            db = Path(folder) / "rates.sqlite"

            # Тест 1: ошибка 503

            with requests_mock.Mocker(real_http=True) as api:

                failed = api.get(
                    f"{CBR_URL}?date_req={FAILED_DAY}",
                    status_code=503
                )

                report_503 = build_report(
                    self.payments, db,
                    FIRST_DAY, LAST_DAY, CURRENCY
                )

                self.assertEqual(failed.call_count, 3)
                self.assertEqual(api.call_count, 9)
                self.assertEqual(len(report_503), 7)
                self.assertEqual(count_rates(db), 6)

                self.assertEqual(
                    report_503["rate"].isna().sum(), 1
                )

                self.assertEqual(
                    report_503["revenue_currency"].isna().sum(), 1
                )

                self.assertTrue(
                    report_503["revenue_kopecks"].equals(
                        self.payments["revenue_kopecks"]
                    )
                )

                print("\nТест 1: HTTP 503 — пройден")

            # Тест 2: восстановление API

            with requests_mock.Mocker(real_http=True) as api:

                recovered = build_report(
                    self.payments, db,
                    FIRST_DAY, LAST_DAY, CURRENCY
                )

                self.assertEqual(api.call_count, 1)
                self.assertEqual(len(recovered), 7)
                self.assertEqual(count_rates(db), 7)

                self.assertTrue(
                    recovered["rate"].notna().all()
                )

                self.assertIn(
                    FAILED_DAY,
                    api.request_history[0].qs["date_req"]
                )

                print("\nТест 2: восстановление — пройден")

            # Тест 3: повторный запуск

            with requests_mock.Mocker(real_http=False) as api:

                cached = build_report(
                    self.payments, db,
                    FIRST_DAY, LAST_DAY, CURRENCY
                )

                self.assertEqual(api.call_count, 0)
                self.assertEqual(count_rates(db), 7)
                self.assertEqual(len(cached), 7)

                pd.testing.assert_frame_equal(
                    recovered, cached
                )

                print("\nТест 3: повторный запуск — пройден")

    def test_02_forbidden(self):

        # Тест 4: ошибка 403

        with tempfile.TemporaryDirectory() as folder:

            db = Path(folder) / "rates.sqlite"

            with requests_mock.Mocker(real_http=True) as api:

                failed = api.get(
                    f"{CBR_URL}?date_req={FAILED_DAY}",
                    status_code=403
                )

                report = build_report(
                    self.payments, db,
                    FIRST_DAY, LAST_DAY, CURRENCY
                )

                self.assertEqual(failed.call_count, 1)
                self.assertEqual(api.call_count, 7)
                self.assertEqual(len(report), 7)
                self.assertEqual(count_rates(db), 6)

                self.assertEqual(
                    report["rate"].isna().sum(), 1
                )

                self.assertEqual(
                    report["revenue_currency"].isna().sum(), 1
                )

                self.assertTrue(
                    report["revenue_kopecks"].equals(
                        self.payments["revenue_kopecks"]
                    )
                )

                print("\nТест 4: HTTP 403 — пройден")

    def test_03_corrected_rate(self):

        # Дополнительное исследование: исправление курса

        with tempfile.TemporaryDirectory() as folder:

            db = Path(folder) / "rates.sqlite"

            before = build_report(
                self.payments, db,
                FIRST_DAY, LAST_DAY, CURRENCY
            )

            day = date(2025, 5, 20)

            old = get_saved_rate(db, day, CURRENCY)
            old_rate = Decimal(old["rate"])
            new_rate = old_rate + Decimal("1")

            import requests

            response = requests.get(
                CBR_URL,
                params={"date_req": "20/05/2025"},
                timeout=5
            )

            response.raise_for_status()

            root = ET.fromstring(response.content)

            for item in root.findall("Valute"):

                if item.findtext("CharCode") == CURRENCY:

                    nominal = Decimal(
                        item.findtext("Nominal")
                    )

                    item.find("Value").text = str(
                        new_rate * nominal
                    ).replace(".", ",")

                    item.find("VunitRate").text = str(
                        new_rate
                    ).replace(".", ",")

                    break

            corrected_xml = ET.tostring(
                root, encoding="utf-8"
            )

            with requests_mock.Mocker(real_http=False) as api:

                api.get(
                    f"{CBR_URL}?date_req=20/05/2025",
                    content=corrected_xml,
                    status_code=200
                )

                refresh_rate(db, day, CURRENCY)

                self.assertEqual(api.call_count, 1)

                after = build_report(
                    self.payments, db,
                    FIRST_DAY, LAST_DAY, CURRENCY
                )

                self.assertEqual(api.call_count, 1)

            self.assertEqual(count_rates(db), 7)

            mask = before["day"] == pd.Timestamp(day)

            pd.testing.assert_frame_equal(
                before.loc[~mask],
                after.loc[~mask]
            )

            self.assertTrue(
                before["revenue_kopecks"].equals(
                    after["revenue_kopecks"]
                )
            )

            self.assertEqual(
                after.loc[mask, "rate"].iloc[0],
                new_rate
            )

            self.assertNotEqual(
                before.loc[mask, "revenue_currency"].iloc[0],
                after.loc[mask, "revenue_currency"].iloc[0]
            )

            print("\nИсправление курса — проверка пройдена")

            print("Курс до:", old_rate)
            print("Курс после:", new_rate)

            print(
                "Выручка до:",
                before.loc[mask, "revenue_currency"].iloc[0]
            )

            print(
                "Выручка после:",
                after.loc[mask, "revenue_currency"].iloc[0]
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)