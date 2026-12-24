"""Banco, classificação e totais do add-on expenses (ES1–ES26). Todos os dados são inventados."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "addons" / "expenses"), str(ROOT / "test")]

import goals  # noqa: E402
from report import Report  # noqa: E402
from store import Store, StoreError, matches, normalize, split_bank_text  # noqa: E402
from test_expenses_ofx import file, fitid, row  # noqa: E402

PAID_FEB, PAID_MAR, SOFA, ABROAD = fitid("20260304", 1), fitid("20260403", 2), fitid("20260210", 3), fitid("20260212", 4)
PIX = "Transferência enviada pelo Pix - {} - •••.111.222-•• - BANCO FICTICIO (0999) Agência: 1 Conta: 1-1"
# fatura de fevereiro (fecha 26/02), a de março (fecha 26/03, paga em 03/04) e o extrato de março
FEB = [row("20260205", "-100.00", "Posto Exemplo", fitid("20260204", 5)),
       row("20260210", "-300.00", "Sofas Ficticios - Parcela 1/3", SOFA),
       row("20260213", "-50.00", "Spotify", ABROAD), row("20260213", "-1.75", 'IOF de "Spotify"', ABROAD)]
MAR = [row("20260226", "-300.00", "Sofas Ficticios - Parcela 2/3", SOFA),
       row("20260304", "451.75", "Pagamento recebido", PAID_FEB),
       row("20260310", "-80.00", "Quadra Ficticia", fitid("20260309", 6)),
       row("20260312", "80.00", 'Estorno de "Quadra Ficticia" (Quadra Ficticia)', fitid("20260309", 6))]
BANK = [row("20260304", "-451.75", "Pagamento de fatura", PAID_FEB),
        row("20260305", "-40.00", PIX.format("Fulana Exemplo"), fitid("20260305", 7)),
        row("20260306", "900.00", "Transferência recebida pelo Pix - Empresa Ficticia - 00.000.000/0001-00 - BANCO", fitid("20260306", 8)),
        row("20260307", "500.00", "Resgate RDB", fitid("20260307", 9))]


class ExpensesStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = Store(self.tmp / "data")
        self.addCleanup(self.store.db.close)

    def add(self, name: str, source: str, rows: list[str], balance: str, start: str, end: str, **kw) -> dict:
        path = self.tmp / name
        path.write_text(file(source, rows, balance, start, end), encoding="utf-8")
        return self.store.import_file(path, **kw)

    def feb(self, **kw) -> dict:
        return self.add("Nubank_2026-03-05.ofx", "card", FEB, "-451.75", "20260126", "20260226", **kw)

    def mar(self) -> dict:
        return self.add("Nubank_2026-04-05.ofx", "card", MAR, "-300.00", "20260226", "20260326")

    def bank(self) -> dict:
        return self.add("bank.ofx", "bank", BANK, "1.00", "20260301", "20260331")

    def entry(self, text: str) -> dict:
        return dict(self.store.db.execute("SELECT * FROM entries WHERE description LIKE ?", (f"%{text}%",)).fetchone())

    def total(self, basis: str, month: str | None = None, path: str | None = None) -> tuple[int, int]:
        s = Report(self.store).summary(basis, month, path)
        self.assertEqual(s["total"], sum(r["total"] for r in s["rows"]))
        return s["total"], s["forecast"]

    def test_es1_same_file_twice_changes_nothing(self) -> None:
        self.assertEqual(self.feb()["added"], 4)
        again = self.feb()
        self.assertEqual((again["status"], again["added"]), ("already_imported", 0))

    def test_es2_file_with_problems_is_refused_and_leaves_nothing(self) -> None:
        with self.assertRaises(StoreError):
            self.add("x.ofx", "card", FEB, "-1.00", "20260126", "20260226")
        self.assertEqual(list(self.store.documents.iterdir()), [])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 0)

    def test_es3_newer_copy_of_an_open_bill_replaces_it_and_undo_brings_it_back(self) -> None:
        self.add("open.ofx", "card", FEB[:1], "-100.00", "20260126", "20260226")
        self.store.classify_entry(self.entry("Posto")["id"], "travel.travel_transport")
        done = self.feb()
        self.assertEqual((done["added"], done["removed"]), (3, 0))
        self.assertEqual(self.entry("Posto")["category"], "travel.travel_transport")
        self.store.undo_import(done["document"])
        self.assertEqual([r["description"] for r in self.store.db.execute("SELECT description FROM entries")], ["Posto Exemplo"])
        self.assertEqual(self.entry("Posto")["category"], "travel.travel_transport")
        self.assertEqual(self.feb()["status"], "imported")

    def test_es4_overlapping_statements_do_not_duplicate(self) -> None:
        self.bank()
        more = BANK[2:] + [row("20260402", "-10.00", PIX.format("Beltrano"), fitid("20260402", 10))]
        self.assertEqual(self.add("b2.ofx", "bank", more, "1.00", "20260306", "20260405")["added"], 1)
        changed = [BANK[2].replace("900.00", "901.00")]
        with self.assertRaises(StoreError):
            self.add("b3.ofx", "bank", changed, "1.00", "20260306", "20260331")
        with self.assertRaises(StoreError):
            self.feb() and self.add("cross.ofx", "card", [], "0.00", "20260210", "20260310")

    def test_es5_bank_text_becomes_name_and_method(self) -> None:
        self.assertEqual(split_bank_text(PIX.format("Fulana - Exemplo")), ("Fulana - Exemplo", "pix"))
        self.assertEqual(split_bank_text("Transferência enviada pelo Pix - Fulana (Transferência enviada)"), ("Fulana", "pix"))
        self.assertEqual(split_bank_text("Transferência Recebida - Fulana - •••.111.222-•• - B"), ("Fulana", "transfer"))
        self.assertEqual(split_bank_text("Pagamento de boleto efetuado - ESCOLA SA"), ("ESCOLA SA", "boleto"))
        self.assertEqual(split_bank_text("Compra no débito via NuPay - iFood"), ("iFood", "debit_card"))

    def test_es6_words_match_whole_unless_starred(self) -> None:
        self.assertEqual(normalize("Mp *Açaí  do Zé"), "mp acai do ze")
        self.assertTrue(matches("bar", "bar do ze"))
        self.assertFalse(matches("bar", "barbearia do ze"))
        self.assertTrue(matches("barbear*", "a barbearia"))

    def test_es7_taxonomy_and_keywords_agree(self) -> None:
        t = self.store.taxonomy
        for pattern, category in t.keywords:
            self.assertEqual(t.require(category), category)
            self.assertEqual(normalize(pattern.rstrip("*")), pattern.rstrip("*"))
        self.assertEqual(len(t.keywords), len({p for p, _ in t.keywords}))
        with self.assertRaises(StoreError):
            self.store.add_rule("padaria", "food.nope")
        with self.assertRaises(StoreError):
            self.store.add_rule("padaria", "food")

    def test_es8_order_of_decision(self) -> None:
        self.feb()
        self.assertEqual((self.entry("Posto")["category"], self.entry("Posto")["decided_by"]), ("transport.fuel", "keyword:posto"))
        self.assertEqual(self.entry("IOF")["category"], "financial.iof")
        self.store.add_rule("exemplo", "leisure.hobbies")
        longer = self.store.add_rule("Posto Exemplo", "food.snacks", member="child")
        e = self.entry("Posto")
        self.assertEqual((e["category"], e["member"], e["decided_by"]), ("food.snacks", "child", f"rule:{longer['rule']}"))
        self.store.classify_entry(e["id"], "travel.travel_other")
        self.assertEqual((self.entry("Posto")["category"], self.entry("Posto")["member"]), ("travel.travel_other", "owner"))
        self.assertEqual(self.store.add_rule("Posto Exemplo", "food.alcohol")["entries"], 0)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM rules").fetchone()[0], 2)

    def test_es9_refund_follows_its_purchase(self) -> None:
        self.mar()
        self.store.classify_entry(self.store.db.execute("SELECT id FROM entries WHERE kind = 'purchase'").fetchone()[0], "health.gym_sports")
        self.assertEqual({r[0] for r in self.store.db.execute("SELECT category FROM entries WHERE kind IN ('purchase', 'refund')")},
                         {"health.gym_sports"})
        self.assertEqual(self.total("accrual", "2026-03", "health")[0], 0)

    def test_es10_money_coming_in_is_asked_and_is_not_spending(self) -> None:
        self.bank()
        self.assertEqual({(p["merchant"], p["direction"]) for p in self.store.pending()}, {("Fulana Exemplo", "out"), ("Empresa Ficticia", "in")})
        self.assertEqual(self.entry("Resgate")["category"], "non_spending.investment_out")
        self.assertEqual(self.total("cash", "2026-03"), (4000, 0))
        self.store.add_rule("empresa ficticia", "income.salary", direction="in")
        self.assertEqual(len(self.store.pending()), 1)

    def test_es11_cash_counts_in_the_month_the_bill_was_paid(self) -> None:
        self.feb()
        # sem a fatura seguinte nem o extrato: previsão no vencimento, mais as duas parcelas que faltam
        self.assertEqual(self.total("cash", "2026-03"), (45175, 45175))
        self.assertEqual(self.total("cash", "2026-04"), (30000, 30000))
        self.bank()
        self.assertEqual(self.total("cash", "2026-03"), (45175 + 4000, 0))
        self.assertEqual(Report(self.store).undetailed("2026-03")["card_bills"], 0)
        self.mar()
        self.assertEqual(self.total("cash", "2026-03"), (45175 + 4000, 0))
        self.assertEqual(self.total("cash", "2026-04"), (30000, 30000))
        self.assertEqual(self.total("cash", "2026-05"), (30000, 30000))
        self.assertEqual(self.total("cash", "2026-06"), (0, 0))

    def test_es12_accrual_counts_the_whole_purchase_on_its_date(self) -> None:
        self.feb()
        self.assertEqual(self.total("accrual", "2026-02")[0], 10000 + 90000 + 5175)
        self.mar()
        self.assertEqual(self.total("accrual", "2026-02")[0], 10000 + 90000 + 5175)
        self.assertEqual(self.total("accrual", "2026-03")[0], 0)

    def test_es13_bill_paid_in_two_parts_adds_up_to_the_money_out(self) -> None:
        early = row("20260215", "120.00", "Pagamento recebido", fitid("20260215", 11))
        self.add("early.ofx", "card", FEB + [early], "-331.75", "20260126", "20260226")
        self.add("m.ofx", "card", [row("20260304", "331.75", "Pagamento recebido", PAID_FEB)], "0.00", "20260226", "20260326")
        self.assertEqual(self.total("cash", "2026-02"), (12000, 0))
        self.assertEqual(self.total("cash", "2026-03"), (33175, 0))
        # a compra mais antiga foi paga primeiro; a parcela ficou dividida entre os dois pagamentos
        items = Report(self.store).items("cash", "2026-02")
        self.assertEqual([(i.merchant, i.amount) for i in items], [("Posto Exemplo", 10000), ("Sofas Ficticios", 2000)])

    def test_es14_partial_payment_leaves_the_rest_as_forecast(self) -> None:
        self.feb()
        self.add("m.ofx", "card", [row("20260304", "400.00", "Pagamento recebido", PAID_FEB)], "0.00", "20260226", "20260326")
        self.assertEqual(self.total("cash", "2026-03"), (45175, 5175))

    def test_es15_refund_in_a_paid_bill_reduces_the_money_out(self) -> None:
        self.feb(), self.mar()
        self.add("a.ofx", "card", [row("20260403", "300.00", "Pagamento recebido", PAID_MAR)], "0.00", "20260326", "20260426")
        self.assertEqual(self.total("cash", "2026-04"), (30000, 0))

    def test_es16_money_to_family_waits_for_the_detail(self) -> None:
        self.bank()
        self.store.add_rule("fulana exemplo", "non_spending.family_transfer", member="spouse")
        s = Report(self.store).summary("cash", "2026-03")
        self.assertEqual((s["total"], s["undetailed"]), (0, {"card_bills": 45175, "family": {"spouse": 4000}}))
        self.feb()
        self.assertEqual(Report(self.store).undetailed("2026-03")["card_bills"], 0)
        # a fatura dela, paga em março, explica parte do dinheiro
        hers = file("card", [row("20260205", "-30.00", "Padaria", "h1")], "-30.00", "20260126", "20260226").replace("card-one", "card-two")
        paid = file("card", [row("20260304", "30.00", "Pagamento recebido", "h2")], "0.00", "20260226", "20260326").replace("card-one", "card-two")
        for name, text in (("h1.ofx", hers), ("h2.ofx", paid)):
            (self.tmp / name).write_text(text, encoding="utf-8")
            self.store.import_file(self.tmp / name, member="spouse")
        self.assertEqual(Report(self.store).undetailed("2026-03")["family"], {"spouse": 1000})
        self.assertEqual(sum(i.amount for i in Report(self.store).items("cash", "2026-03", member="spouse")), 3000)

    # fatura de fevereiro: 451,75. Pagou 400,00 em 04/03, e os 51,75 que ficaram entram na de março
    def left_over(self, balance: str, *extra: str) -> dict:
        rows = [row("20260304", "400.00", "Pagamento recebido", PAID_FEB), row("20260310", "-80.00", "Quadra Ficticia", fitid("20260309", 6))]
        return self.add("m.ofx", "card", rows + list(extra), balance, "20260226", "20260326")

    def paid_in_april(self, amount: str) -> None:
        self.add("a.ofx", "card", [row("20260403", amount, "Pagamento recebido", PAID_MAR)], "0.00", "20260326", "20260426")

    def test_es18_total_with_what_was_left_from_the_previous_bill(self) -> None:
        with self.assertRaisesRegex(StoreError, "importe primeiro a fatura deste cartão que fechou em 26/02/2026"):
            self.left_over("-131.75")
        self.feb()
        for wrong in ("-131.80", "-28.25", "-100.00"):
            with self.assertRaisesRegex(StoreError, "total_mismatch"):
                self.left_over(wrong)
        self.assertEqual(self.left_over("-131.76")["added"], 2)  # o banco arredonda

    def test_es19_payment_of_the_next_bill_settles_what_was_left(self) -> None:
        self.feb(), self.left_over("-131.75")
        self.assertEqual(self.total("cash", "2026-03"), (45175, 5175))
        self.paid_in_april("131.75")
        self.assertEqual(self.total("cash", "2026-03"), (40000, 0))
        self.assertEqual(self.total("cash", "2026-04"), (5175 + 8000, 0))

    def test_es20_what_was_left_listed_as_an_entry_is_not_spent_twice(self) -> None:
        self.feb(), self.left_over("-131.75", row("20260304", "-51.75", "Valor pendente do mês anterior (rotativo)", "left"))
        self.assertNotIn("Valor pendente do mês anterior (rotativo)", {p["merchant"] for p in self.store.pending()})
        self.paid_in_april("131.75")
        self.assertEqual(self.total("cash", "2026-03"), (40000, 0))
        self.assertEqual(self.total("cash", "2026-04"), (5175 + 8000, 0))

    def test_es21_rounding_does_not_leave_a_forecast(self) -> None:
        self.add("r.ofx", "card", FEB, "-451.73", "20260126", "20260226")
        with self.assertRaises(StoreError):
            self.add("r2.ofx", "card", FEB, "-451.72", "20260126", "20260226")
        self.add("m.ofx", "card", [row("20260304", "451.74", "Pagamento recebido", PAID_FEB)], "0.00", "20260226", "20260326")
        self.assertEqual(self.total("cash", "2026-03"), (45175, 0))

    def test_es22_bill_paid_outside_the_statement_does_not_explain_a_transfer(self) -> None:
        self.bank()
        self.store.add_rule("fulana exemplo", "non_spending.family_transfer", member="spouse")
        hers = [("h1.ofx", [row("20260105", "-30.00", "Padaria", "h1")], "-30.00", "20251226", "20260126"),
                ("h2.ofx", [row("20260204", "30.00", "Pagamento recebido", "h2")], "0.00", "20260126", "20260226")]
        for name, rows, balance, start, end in hers:
            (self.tmp / name).write_text(file("card", rows, balance, start, end).replace("card-one", "card-two"), encoding="utf-8")
            self.store.import_file(self.tmp / name, member="spouse")
        for month in (None, "2026-03"):
            self.assertEqual(Report(self.store).undetailed(month)["family"], {"spouse": 4000})

    def test_es23_monthly_view_counts_the_purchase_day_and_one_installment(self) -> None:
        self.feb(), self.mar()
        self.assertEqual(self.total("monthly", "2026-02"), (10000 + 30000 + 5175, 0))
        # a parcela 2 foi lançada em 26/02, mas é a de março; a outra compra de março foi estornada
        self.assertEqual(self.total("monthly", "2026-03"), (30000, 0))
        self.assertEqual(self.total("monthly")[0], 75175)

    def test_es24_goal_levels_and_only_the_ones_that_went_up(self) -> None:
        self.feb()  # combustível 100,00 e total 451,75 em fevereiro
        for category, amount in (("total", 100000), ("transport", 12500), ("transport.fuel", 10000)):
            goals.set_goal(self.store, category, amount)
        rows = goals.progress(self.store, "2026-02")
        self.assertEqual([(r["category"], r["spent"], r["percent"], r["level"]) for r in rows],
                         [("total", 45175, 45, "ok"), ("transport", 10000, 80, "near"), ("transport.fuel", 10000, 100, "over")])
        self.assertEqual([r["category"] for r in goals.crossed([], rows)], ["transport", "transport.fuel"])
        self.assertEqual(goals.crossed(rows, rows), [])
        near = [{**rows[2], "level": "near"}]
        self.assertEqual([r["category"] for r in goals.crossed(near, [rows[2]])], ["transport.fuel"])
        self.store.undo_import(1)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM goals").fetchone()[0], 3)

    def test_es25_history_says_which_months_are_complete(self) -> None:
        self.feb(), self.mar()
        h = goals.history(self.store, 2, date(2026, 4, 10))
        self.assertEqual(goals.latest_month(self.store, date(2026, 3, 5)), "2026-03")
        self.assertEqual([(m["month"], m["complete"]) for m in h["months"]], [("2026-01", False), ("2026-02", True)])
        self.assertEqual({r["category"]: r["average"] for r in h["rows"]}["transport"], 5000)
        # um banco criado antes das metas ganha a tabela ao abrir
        self.store.db.execute("DROP TABLE goals")
        with Store(self.store.folder) as again:
            self.assertEqual(goals.progress(again, "2026-02"), [])

    def test_es26_work_is_spending_but_not_part_of_the_total_goal(self) -> None:
        self.feb()
        goals.set_goal(self.store, "total", 100000)
        self.store.add_rule("spotify", "work.work_software", member="spouse")
        self.assertEqual(self.total("monthly", "2026-02", "work")[0], 5000)
        self.assertEqual(self.total("monthly", "2026-02")[0], 45175)
        self.assertEqual(goals.progress(self.store, "2026-02")[0]["spent"], 40175)
        goals.set_goal(self.store, "work", 10000)
        self.assertEqual(goals.progress(self.store, "2026-02")[1]["spent"], 5000)

    def test_es17_due_date_gaps_permissions_and_command_line(self) -> None:
        self.feb(due=date(2026, 3, 9))
        self.assertEqual(self.store.db.execute("SELECT due FROM statements").fetchone()[0], "2026-03-09")
        self.add("later.ofx", "card", [], "0.00", "20260326", "20260426")
        self.assertEqual([(g["start"], g["end"]) for g in Report(self.store).gaps()], [("2026-02-26", "2026-03-26")])
        modes = {p.stat().st_mode & 0o077 for p in (self.store.folder, self.store.folder / "expenses.db", *self.store.documents.iterdir())}
        self.assertEqual(modes, {0})
        cli = [sys.executable, "-B", str(ROOT / "addons" / "expenses" / "expenses.py")]
        env = {**os.environ, "JARVIS_DATA": str(self.tmp / "tenant")}
        out = subprocess.run([*cli, "import", str(self.tmp / "later.ofx")], env=env, capture_output=True, text=True)
        self.assertEqual((out.returncode, json.loads(out.stdout)["status"]), (0, "imported"))
        self.assertTrue((self.tmp / "tenant" / "expenses" / "expenses.db").is_file())
        bad = subprocess.run([*cli, "undo", "99"], env=env, capture_output=True, text=True)
        self.assertEqual((bad.returncode, bad.stdout), (2, ""))


if __name__ == "__main__":
    unittest.main()
