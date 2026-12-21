"""Leitor de OFX do add-on expenses (OX1–OX14). Todos os dados são inventados."""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "addons" / "expenses"))

import ofx_reader as ofx  # noqa: E402

BRT = timezone(timedelta(hours=-3))


def fitid(day: str, n: int = 1) -> str:
    stamp = int(datetime.strptime(day, "%Y%m%d").replace(hour=12, tzinfo=BRT).timestamp())
    return f"{stamp:08x}-0000-4000-8000-{n:06x}abcdef"


def row(day: str, amount: str, memo: str, id_: str) -> str:
    kind = "DEBIT" if amount.startswith("-") else "CREDIT"
    return (f"<STMTTRN>\n<TRNTYPE>{kind}</TRNTYPE>\n<DTPOSTED>{day}000000[-3:BRT]</DTPOSTED>\n<TRNAMT>{amount}</TRNAMT>\n"
            f"<FITID>{id_}</FITID>\n<MEMO>{memo}</MEMO>\n</STMTTRN>\n")


def file(source: str, rows: list[str], balance: str, start: str = "20260125", end: str = "20260226") -> str:
    tag, msg = ("STMTRS", "BANKMSGSRSV1") if source == "bank" else ("CCSTMTRS", "CREDITCARDMSGSRSV1")
    account = ("<BANKACCTFROM>\n<BANKID>0260</BANKID>\n<ACCTID>1234-5</ACCTID>\n</BANKACCTFROM>" if source == "bank"
               else "<CCACCTFROM>\n<ACCTID>card-one</ACCTID>\n</CCACCTFROM>")
    return (f"OFXHEADER:100\nDATA:OFXSGML\n<OFX>\n<SIGNONMSGSRSV1><SONRS><FI><ORG>NU</ORG><FID>260</FID></FI></SONRS>"
            f"</SIGNONMSGSRSV1>\n<{msg}>\n<{tag}>\n<CURDEF>BRL</CURDEF>\n{account}\n<BANKTRANLIST>\n"
            f"<DTSTART>{start}000000[-3:BRT]</DTSTART>\n<DTEND>{end}000000[-3:BRT]</DTEND>\n{''.join(rows)}</BANKTRANLIST>\n"
            f"<LEDGERBAL>\n<BALAMT>{balance}</BALAMT>\n<DTASOF>{end}000000[-3:BRT]</DTASOF>\n</LEDGERBAL>\n"
            f"</{tag}>\n</{msg}>\n</OFX>\n")


ABROAD, PAYMENT, BIKE = fitid("20260204", 1), fitid("20260126", 2), fitid("20251210", 3)
CARD = [
    row("20260205", "-100.00", "Loja Exemplo *Assinatura", ABROAD),
    row("20260205", "-3.50", 'IOF de "Loja Exemplo *Assinatura"', ABROAD),
    row("20260206", "3.50", "IOF de volta de Loja Exemplo *Assinatura", fitid("20260206", 4)),
    row("20260126", "900.00", "Pagamento recebido", PAYMENT),
    row("20260125", "-250.10", "Bicicletaria Ficticia - Parcela 2/3", BIKE),
]


class OfxReaderTest(unittest.TestCase):
    def card(self) -> ofx.Statement:
        return ofx.parse(file("card", CARD, "-350.10").encode())

    def test_ox1_card_bill_adds_up_without_the_previous_payment(self) -> None:
        st = self.card()
        self.assertEqual((st.source, st.account_id, st.currency), ("card", "card-one", "BRL"))
        self.assertEqual((st.start, st.end, st.balance), (date(2026, 1, 25), date(2026, 2, 26), Decimal("-350.10")))
        self.assertEqual(st.problems, [])

    def test_ox2_purchase_and_its_iof_share_the_id_but_not_the_key(self) -> None:
        a, b = self.card().entries[:2]
        self.assertEqual(a.fitid, b.fitid)
        self.assertEqual((a.kind, b.kind, self.card().entries[2].kind), ("purchase", "iof", "iof_refund"))
        self.assertNotEqual(a.key, b.key)

    def test_ox3_key_survives_a_change_in_the_iof_text(self) -> None:
        later = [r.replace('IOF de "Loja Exemplo *Assinatura"', "IOF de compra internacional") for r in CARD]
        st = ofx.parse(file("card", later, "-350.10").encode())
        self.assertEqual([e.key for e in st.entries], [e.key for e in self.card().entries])

    def test_ox4_installments_of_one_purchase_group_by_id(self) -> None:
        second = self.card().entries[4]
        third = ofx.parse(file("card", [row("20260225", "-250.08", "Bicicletaria Ficticia - Parcela 3/3", BIKE)],
                               "-250.08", "20260225", "20260326").encode()).entries[0]
        self.assertEqual((second.installment, second.installments, second.description), (2, 3, "Bicicletaria Ficticia"))
        self.assertEqual(second.fitid, third.fitid)
        self.assertNotEqual(second.key, third.key)

    def test_ox5_purchase_date_is_estimated_only_when_plausible(self) -> None:
        st = self.card()
        self.assertEqual(st.entries[0].estimated_purchase_date, date(2026, 2, 4))
        self.assertEqual(st.entries[4].estimated_purchase_date, date(2025, 12, 10))
        for id_ in ("no-timestamp", fitid("20200101")):
            rows = [row("20260205", "-1.00", "Padaria", id_)]
            self.assertIsNone(ofx.parse(file("card", rows, "-1.00").encode()).entries[0].estimated_purchase_date)

    def test_ox6_bill_payment_has_the_same_key_in_both_files(self) -> None:
        rows = [row("20260126", "-900.00", "Pagamento de fatura", PAYMENT),
                row("20260127", "-20.00", "Transferência enviada pelo Pix - Fulana", fitid("20260127", 5))]
        bank = ofx.parse(file("bank", rows, "55.00").encode())
        self.assertEqual((bank.source, bank.problems), ("bank", []))
        self.assertEqual(bank.entries[0].key, self.card().entries[3].key)
        self.assertEqual([e.kind for e in bank.entries], ["bill_payment", "debit"])

    def test_ox7_problems_are_reported(self) -> None:
        def problems(rows: list[str], balance: str) -> list[str]:
            return [p.split(":")[0] for p in ofx.parse(file("card", rows, balance).encode()).problems]
        one = row("20260205", "-10.00", "Padaria", fitid("20260205"))
        self.assertEqual(problems([one], "-10.01"), ["total_mismatch"])
        self.assertEqual(problems([one, one], "-20.00"), ["duplicate_key"])
        self.assertEqual(problems([row("20260401", "-10.00", "Padaria", "x")], "-10.00"), ["date_out_of_period"])
        self.assertEqual(problems([row("20260205", "-10.00", "Loja - Parcela 4/3", "x")], "-10.00"), ["invalid_installment"])
        self.assertEqual(problems([one], ""), ["missing_total"])

    def test_ox8_encodings_and_entities(self) -> None:
        text = file("card", [row("20260205", "-10.00", "Açaí &amp; Cia", "x")], "-10.00")
        for encoding in ("utf-8", "utf-8-sig", "cp1252"):
            self.assertEqual(ofx.parse(text.encode(encoding)).entries[0].description, "Açaí & Cia")

    def test_ox9_fields_without_closing_tags(self) -> None:
        text = file("card", CARD, "-350.10")
        for tag in ("TRNTYPE", "DTPOSTED", "TRNAMT", "FITID", "MEMO", "BALAMT", "DTASOF", "ACCTID", "CURDEF"):
            text = text.replace(f"</{tag}>", "")
        self.assertEqual(ofx.parse(text.encode()), self.card())

    def test_ox10_unreadable_files_are_refused(self) -> None:
        text = file("card", CARD, "-350.10")
        cut = text[: text.index("<FITID>")]
        broken = [b"", b"Data,Valor\n", cut.encode(), text.replace("</OFX>", "").encode(),
                  text.replace("-100.00", "NaN").encode(), text.replace("20260205000000", "20261399000000").encode(),
                  text.replace(f"<FITID>{BIKE}</FITID>", "").encode(), (text + text).encode()]
        for raw in broken:
            with self.assertRaises(ofx.OfxError):
                ofx.parse(raw)

    def test_ox11_too_big_is_refused(self) -> None:
        with self.assertRaises(ofx.OfxError):
            ofx.parse(b" " * (ofx.MAX_BYTES + 1))

    def test_ox12_summary_has_no_names(self) -> None:
        text = str(ofx.summary(self.card()))
        self.assertNotIn("Loja", text)
        self.assertNotIn("card-one", text)

    def test_ox13_refund_points_to_the_purchase(self) -> None:
        id_ = fitid("20260204")
        rows = [row("20260205", "-80.00", "Quadra Ficticia", id_),
                row("20260207", "80.00", 'Estorno de "Quadra Ficticia" (Quadra Ficticia)', id_)]
        st = ofx.parse(file("card", rows, "0.00").encode())
        self.assertEqual([e.kind for e in st.entries], ["purchase", "refund"])
        self.assertEqual(st.entries[0].fitid, st.entries[1].fitid)
        self.assertEqual(st.problems, [])

    def test_ox14_payment_before_closing_reduces_the_bill(self) -> None:
        def bill(extra: list[str], balance: str) -> ofx.Statement:
            return ofx.parse(file("card", CARD + extra, balance).encode())
        early = row("20260210", "200.00", "Pagamento recebido", fitid("20260210", 6))
        st = bill([early], "-150.10")
        self.assertEqual(st.problems, [])
        self.assertEqual([(e.amount, e.prepayment) for e in st.entries if e.kind == "bill_payment"],
                         [(Decimal("900.00"), False), (Decimal("200.00"), True)])
        self.assertFalse(any(e.prepayment for e in self.card().entries))
        twin = row("20260211", "200.00", "Pagamento recebido", fitid("20260211", 7))
        self.assertEqual([p.split(":")[0] for p in bill([early, twin], "-150.10").problems], ["ambiguous_prepayment"])
        self.assertEqual([p.split(":")[0] for p in bill([early], "-150.11").problems], ["total_mismatch"])


if __name__ == "__main__":
    unittest.main()
