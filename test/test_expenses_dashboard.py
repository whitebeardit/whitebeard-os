"""Painel do add-on expenses (ED1–ED5): o arquivo e a imagem. Todos os dados são inventados."""
from __future__ import annotations

import os
import re
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "addons" / "expenses"), str(ROOT / "test")]

import dashboard  # noqa: E402
import goals  # noqa: E402
from store import Store  # noqa: E402
from test_expenses_ofx import file, fitid, row  # noqa: E402

CARD = [row("20260205", "-1234.50", "Bistro Ficticio", fitid("20260204", 1)),
        row("20260206", "-65.50", "Loja &lt;script&gt;alert(1)&lt;/script&gt;", fitid("20260205", 2))]
BANK = [row("20260210", "7777.00", "Transferência recebida pelo Pix - Empresa Ficticia - 00.000.000/0001-00 - BANCO", fitid("20260210", 3)),
        row("20260211", "-40.00", "Pagamento de boleto efetuado - CLUBE FICTICIO", fitid("20260211", 4))]


class ExpensesDashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = Store(self.tmp / "data")
        self.addCleanup(self.store.db.close)
        for name, source, rows, balance, start, end in (("c.ofx", "card", CARD, "-1300.00", "20260126", "20260226"),
                                                        ("b.ofx", "bank", BANK, "1.00", "20260201", "20260228")):
            (self.tmp / name).write_text(file(source, rows, balance, start, end), encoding="utf-8")
            self.store.import_file(self.tmp / name)
        self.store.add_rule("bistro", "food.restaurants", member="ana_maria")
        self.store.add_rule("empresa ficticia", "income.salary", direction="in")
        goals.set_goal(self.store, "food", 100000)

    def test_ed1_totals_goal_and_people(self) -> None:
        page = dashboard.build(self.store, "2026-02")
        for text in ("Fevereiro de 2026", "R$ 1.340,00", "123%", "R$ 234,50 acima", "Ana Maria", "Titular", "Restaurantes e bares"):
            self.assertIn(text, page)
        with mock.patch.dict(os.environ, {"EXPENSES_OWNER_NAME": "Beltrano"}):
            self.assertIn("Beltrano", dashboard.build(self.store, "2026-02"))

    def test_ed1_accounts_block_says_until_when_there_is_data(self) -> None:
        for still in (False, True):
            page = dashboard.build(self.store, "2026-02", still)
            for text in ("Contas", "Cartão de Titular", "Conta de Titular", "sem arquivo novo há"):
                self.assertIn(text, page)
        fresh = goals.accounts(self.store, date(2026, 3, 5))
        self.assertEqual([(a["source"], a["state"], a["days_behind"]) for a in fresh], [("card", "ok", 7), ("bank", "ok", 5)])
        late = goals.accounts(self.store, date(2026, 3, 20))
        self.assertEqual([a["state"] for a in late], ["ok", "late"])  # a conta atrasa em 10 dias; o cartão, só depois de 40

    def test_ed2_income_never_appears(self) -> None:
        for still in (False, True):
            page = dashboard.build(self.store, "2026-02", still)
            self.assertNotIn("Empresa Ficticia", page)
            self.assertNotIn("7.777,00", page)

    def test_ed3_names_are_text_and_the_file_needs_nothing_from_outside(self) -> None:
        page = dashboard.build(self.store, "2026-02")
        self.assertNotIn("<script", page)
        self.assertIn("&lt;script&gt;alert(1)", page)
        self.assertIsNone(re.search(r"https?://|src=|url\(", page))
        self.assertIn("default-src 'none'", page)

    def test_ed4_without_a_browser_only_the_file_is_made(self) -> None:
        old = self.store.folder / "reports" / "gastos-2025-01.html"
        old.parent.mkdir()
        old.write_text("x", encoding="utf-8")
        os.utime(old, (time.time() - 30 * 86400,) * 2)
        with mock.patch.dict(os.environ, {"EXPENSES_BROWSER": ""}):
            made = dashboard.create(self.store, "2026-02")
        self.assertIsNone(made["image"])
        self.assertEqual(Path(made["file"]).stat().st_mode & 0o077, 0)
        self.assertFalse(old.exists())

    def test_ed5_month_without_data_and_picture(self) -> None:
        self.assertIn("R$ 0,00", dashboard.build(self.store, "2026-07"))
        if dashboard.browser():  # nem toda máquina tem navegador
            made = dashboard.create(self.store, "2026-02")
            if made["image"]:
                self.assertTrue(Path(made["image"]).read_bytes().startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
