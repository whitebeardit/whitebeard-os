"""Comprovantes do add-on expenses (ER1–ER8): ligar à compra do extrato, sem contar duas vezes. Tudo é inventado."""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "addons" / "expenses"), str(ROOT / "test")]

import receipts  # noqa: E402
from ofx_reader import BRT  # noqa: E402
from report import Report  # noqa: E402
from store import Store, StoreError  # noqa: E402
from test_expenses_ofx import file, row  # noqa: E402


def at(text: str, n: int = 1) -> str:
    """FITID criado no instante dado, como o Nubank faz."""
    return f"{int(datetime.fromisoformat(text).replace(tzinfo=BRT).timestamp()):08x}-0000-4000-8000-{n:012d}"


PIX = "Transferência enviada pelo Pix - {} - 00.000.000/0001-00 - BANCO FICTICIO (0999) Agência: 1 Conta: 1-1"
BOLETO = at("2026-03-12T09:30:00", 2)
BANK = [row("20260306", "-91.37", PIX.format("PAPELARIA FICTICIA S.A."), at("2026-03-06T14:05:09", 1)),
        row("20260313", "-640.00", "Pagamento de boleto efetuado - COBRADORA FICTICIA", BOLETO),
        row("20260310", "-50.00", PIX.format("Fulana Exemplo"), at("2026-03-10T10:00:00", 3)),
        row("20260310", "-50.00", PIX.format("Fulana Exemplo"), at("2026-03-10T18:00:00", 4))]
CARD = [row("20260205", "-100.00", "Mp *Lojaexemplo", at("2026-02-04T12:00:00", 5)),
        row("20260210", "-33.33", "Sofas Ficticios - Parcela 1/3", at("2026-02-10T12:00:00", 6))]


class ExpensesReceiptsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = Store(self.tmp / "data")
        self.addCleanup(self.store.db.close)

    def load(self, name: str, source: str, rows: list[str], balance: str, start: str, end: str) -> int:
        path = self.tmp / name
        path.write_text(file(source, rows, balance, start, end), encoding="utf-8")
        return self.store.import_file(path)["document"]

    def bank(self) -> int:
        return self.load("bank.ofx", "bank", BANK, "1.00", "20260301", "20260331")

    def card(self) -> int:
        return self.load("card.ofx", "card", CARD, "-133.33", "20260126", "20260226")

    def add(self, amount: int, day: str, payee: str, method: str = "pix", **kw) -> dict:
        return receipts.add(self.store, amount, day, payee, method, kw.pop("member", "owner"), **kw)

    def total(self) -> int:
        return Report(self.store).summary("monthly")["total"]

    def test_er1_pix_matches_by_amount_and_time_and_boleto_by_id(self) -> None:
        self.bank()
        before = self.total()
        self.assertEqual(self.add(9137, "2026-03-06", "Papelaria", time="14:05:10", transaction_id="E0001")["status"], "matched")
        self.assertEqual(self.add(64000, "2026-03-12", "Clube Ficticio", "boleto", transaction_id=BOLETO.upper(), scheduled=True)["status"], "matched")
        self.assertEqual(self.total(), before)

    def test_er2_two_equal_payments_match_one_receipt_each(self) -> None:
        self.bank()
        a = self.add(5000, "2026-03-10", "Fulana Exemplo", time="18:00:01")
        b = self.add(5000, "2026-03-10", "Fulana Exemplo", time="10:00:01")
        third = self.add(5000, "2026-03-10", "Fulana Exemplo", time="23:00:00")
        self.assertEqual([a["status"], b["status"], third["status"]], ["matched", "matched", "added"])
        self.assertNotEqual(a["entry"], b["entry"])

    def test_er3_provisional_gives_way_to_the_statement_and_comes_back(self) -> None:
        r = self.add(9137, "2026-03-06", "Papelaria Ficticia", time="14:05:10")
        self.assertEqual((r["status"], self.total()), ("added", 9137))
        self.store.classify_entry(r["entry"], "education.books_materials")
        document = self.bank()
        self.assertEqual(self.total(), 9137 + 64000 + 10000)
        rows = self.store.db.execute("SELECT category FROM entries WHERE amount = -9137").fetchall()
        self.assertEqual([x[0] for x in rows], ["education.books_materials"])  # uma vez só, com a escolha da pessoa
        self.store.undo_import(document)
        self.assertEqual(self.total(), 9137)

    def test_er4_card_purchase_and_installments(self) -> None:
        self.assertEqual(self.add(10000, "2026-02-04", "Loja Exemplo", "credit_card")["status"], "added")
        self.assertEqual(self.add(10000, "2026-02-10", "Sofas Ficticios", "credit_card", installments=3)["status"], "added")
        self.assertEqual(self.total(), 10000 + 3333)
        s = Report(self.store).summary("cash", "2026-02")
        self.assertEqual(s["total"], s["forecast"])  # no cartão, só sai quando a fatura for paga
        self.card()
        self.assertEqual(self.total(), 13333)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM entries").fetchone()[0], 2)

    def test_er5_same_amount_from_another_person_or_name_is_not_the_same_payment(self) -> None:
        self.bank()
        self.store.add_rule("qualquer coisa", "food.snacks", member="spouse")
        self.assertEqual(self.add(9137, "2026-03-06", "Papelaria Ficticia", time="14:05:10", member="spouse")["status"], "added")
        other = self.add(9137, "2026-03-07", "Oficina Inventada")
        self.assertEqual((other["status"], other["not_in_statement"]), ("added", True))

    def test_er6_scheduled_repeated_and_cash(self) -> None:
        self.assertEqual(self.add(64000, "2026-03-13", "Clube", "boleto", scheduled=True), {"status": "scheduled", "stored": False})
        self.assertEqual(self.total(), 0)
        first = self.add(2000, "2026-03-05", "Feira", "cash")
        self.assertEqual(self.add(2000, "2026-03-05", "Feira", "cash"), {"status": "already_added", "receipt": first["receipt"], "entry": first["entry"]})
        self.bank()
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM entries WHERE method = 'cash'").fetchone()[0], 1)

    def test_er7_bad_receipts_leave_nothing(self) -> None:
        for args in ((0, "2026-03-05", "Feira"), (100, "2026-13-05", "Feira"), (100, "2026-03-05", " "), (100, "2026-03-05", "Feira", "cheque"),
                     (100, "2026-03-05", "Fatura do cartão Nubank")):
            with self.assertRaises(StoreError):
                self.add(*args)
        with self.assertRaises(StoreError):
            self.add(100, "2026-03-05", "Feira", "pix", installments=3)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 0)

    def test_er8_receipts_do_not_look_like_a_statement(self) -> None:
        import goals
        self.add(2000, "2026-03-05", "Feira", "cash")
        self.assertEqual((goals.data_until(self.store), goals.is_covered(self.store, "2026-03"), Report(self.store).gaps()), ([], False, []))
        with self.assertRaises(StoreError):
            self.store.undo_import(1)
        receipts.remove(self.store, 1)
        self.assertEqual(self.total(), 0)


if __name__ == "__main__":
    unittest.main()
