"""Servidor MCP do add-on expenses (EM1–EM20), falando pelo stdio como o Hermes fala. Todos os dados são inventados."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "addons" / "expenses"), str(ROOT / "test")]

from expenses_mcp import TOOLS, cents, money  # noqa: E402
from test_expenses_ofx import file, fitid, row  # noqa: E402

BILL = [row("20260205", "-1234.50", "Bistro Ficticio", fitid("20260204", 1)),
        row("20260206", "-65.50", "Loja Misteriosa", fitid("20260205", 2))]
SERVER = ROOT / "addons" / "expenses" / "expenses_mcp.py"


class ExpensesMcpTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.start()
        self.addCleanup(lambda: self.stop())
        self.bill = self.tmp / "doc_1_Nubank_2026-03-05.ofx"
        self.bill.write_text(file("card", BILL, "-1300.00", "20260126", "20260226"), encoding="utf-8")

    def start(self, **env: str) -> None:
        self.server = subprocess.Popen([sys.executable, "-B", str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                       env={**os.environ, "JARVIS_DATA": str(self.tmp / "data"), **env})

    def stop(self) -> None:
        self.server.stdin.close()
        self.server.wait(10)
        self.server.stdout.close()

    def ask(self, method: str, params: dict | None = None) -> dict:
        self.server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}) + "\n")
        self.server.stdin.flush()
        return json.loads(self.server.stdout.readline())

    def tool(self, name: str, /, **args) -> dict:
        r = self.ask("tools/call", {"name": name, "arguments": args})["result"]
        self.assertFalse(r["isError"], r)
        return json.loads(r["content"][0]["text"])

    def refused(self, name: str, /, **args) -> str:
        r = self.ask("tools/call", {"name": name, "arguments": args})["result"]
        self.assertTrue(r["isError"], r)
        return r["content"][0]["text"]

    def load(self) -> dict:
        return self.tool("import_file", path=str(self.bill), member="owner")

    def test_em1_handshake_and_tools(self) -> None:
        self.assertEqual(self.ask("initialize")["result"]["serverInfo"]["name"], "expenses")
        self.assertEqual({t["name"] for t in self.ask("tools/list")["result"]["tools"]}, set(TOOLS))
        self.assertIn("error", self.ask("nope"))

    def test_em2_new_account_is_not_stored_until_someone_says_whose_it_is(self) -> None:
        r = self.tool("import_file", path=str(self.bill))
        self.assertEqual((r["status"], r["stored"], r["entries"]), ("new_account", False, 2))
        self.assertEqual(self.tool("list_documents")["documents"], [])
        self.assertEqual(list((self.tmp / "data" / "expenses" / "documents").iterdir()), [])
        self.assertEqual(self.tool("import_file", path=str(self.bill), member="ana")["member"], "ana")
        # conta conhecida não pergunta de novo; depois de desfazer, volta a perguntar
        self.assertEqual(self.tool("import_file", path=str(self.bill))["status"], "already_imported")
        self.tool("undo_import", document=self.tool("list_documents")["documents"][0]["document"])
        self.assertEqual(self.tool("import_file", path=str(self.bill))["status"], "new_account")

    def test_em2_same_person_written_in_another_way(self) -> None:
        self.assertEqual(self.tool("import_file", path=str(self.bill), member="Zoé Ana")["member"], "zoe_ana")
        self.tool("add_rule", pattern="bistro", category="food.restaurants", member="zoe_ana")
        self.assertEqual(self.tool("spending_report", member="ZOÉ ANA")["total"], "R$ 1.300,00")
        self.refused("spending_report", member="!!")

    def test_em3_import_answers_with_what_the_assistant_has_to_say(self) -> None:
        r = self.load()
        self.assertEqual((r["status"], r["added"], r["due"], r["due_estimated"]), ("imported", 2, "2026-03-05", False))
        self.assertEqual(r["pending"]["rows"][0]["name"], "Bistro Ficticio")
        self.assertEqual(r["missing_bills"], [])

    def test_em4_rule_reports_what_it_caught(self) -> None:
        self.load()
        r = self.tool("add_rule", pattern="bistro", category="food.restaurants")
        self.assertEqual((r["entries"], r["names"], r["label"]), (1, ["Bistro Ficticio"], "Restaurantes e bares"))
        self.assertEqual(len(self.tool("list_rules")["rules"]), 1)
        self.tool("remove_rule", rule=r["rule"])
        self.assertEqual(self.tool("list_pending")["entries"], 2)

    def test_em5_report_goes_down_to_the_purchase(self) -> None:
        self.load()
        self.tool("add_rule", pattern="bistro", category="food.restaurants")
        top = self.tool("spending_report", month="2026-03")
        self.assertEqual((top["total"], top["rows"][0]["key"], top["rows"][0]["share"]), ("R$ 1.300,00", "food", "95%"))
        self.assertEqual(self.tool("spending_report", month="2026-03", path="food")["rows"][0]["label"], "Restaurantes e bares")
        self.assertEqual(top["basis_label"], "pelo dia em que o dinheiro saiu")
        self.assertEqual({d["source"] for d in top["data_until"]}, {s["source"] for s in self.tool("goal_report")["data_until"]})
        self.assertIn("parcela do mês", self.tool("spending_report", month="2026-03", basis="monthly")["basis_label"])
        items = self.tool("list_entries", month="2026-03", path="food.restaurants")
        self.assertEqual((items["total"], items["rows"][0]["name"]), ("R$ 1.234,50", "Bistro Ficticio"))
        self.assertEqual(self.tool("list_entries", name="misteriosa")["entries"], 1)

    def test_em5_total_is_the_family_unless_someone_asks_for_one_person(self) -> None:
        self.load()
        self.tool("add_rule", pattern="bistro", category="food.restaurants", member="ana")
        whole, ana = (self.tool("spending_report", month="2026-03", **kw) for kw in ({}, {"member": "ana"}))
        self.assertEqual((whole["total"], whole["member"]), ("R$ 1.300,00", "todos"))
        self.assertEqual((ana["total"], ana["member"]), ("R$ 1.234,50", "ana"))

    def test_em5_income_report_sums_identified_family_income(self) -> None:
        bank = self.tmp / "income.ofx"
        bank.write_text(file("bank", [
            row("20260305", "5000.00", "Empresa Ficticia", fitid("20260305", 10)),
            row("20260306", "750.00", "Cliente Ficticio", fitid("20260306", 11)),
            row("20260307", "125.00", "Entrada sem classificar", fitid("20260307", 12)),
        ], "5875.00", "20260301", "20260331"), encoding="utf-8")
        self.tool("import_file", path=str(bank), member="owner")
        self.tool("add_rule", pattern="empresa ficticia", category="income.salary", direction="in")
        self.tool("add_rule", pattern="cliente ficticio", category="income.freelance", direction="in")

        report = self.tool("income_report", month="2026-03")

        self.assertEqual((report["total"], report["member"]), ("R$ 5.750,00", "todos"))
        self.assertEqual([(r["key"], r["total"]) for r in report["rows"]], [
            ("income.salary", "R$ 5.000,00"),
            ("income.freelance", "R$ 750,00"),
        ])
        self.assertEqual(report["unclassified"], {"total": "R$ 125,00", "entries": 1})

    def test_em6_one_entry_classified_by_hand(self) -> None:
        self.load()
        entry = self.tool("list_entries", name="misteriosa")["rows"][0]["entry"]
        self.tool("classify_entry", entry=entry, category="shopping.home_decor")
        self.assertEqual(self.tool("list_pending")["entries"], 1)

    def test_em7_bad_requests_are_refused_and_the_server_goes_on(self) -> None:
        self.load()
        (self.tmp / "x.pdf").write_text("x", encoding="utf-8")
        self.assertIn("OFX", self.refused("import_file", path=str(self.tmp / "x.pdf")))
        self.refused("import_file", path=str(self.tmp / "missing.ofx"))
        self.assertIn("mês inválido", self.refused("spending_report", month="2026-13"))
        self.assertIn("categoria desconhecida", self.refused("spending_report", path="nope"))
        self.assertIn("categoria desconhecida", self.refused("add_rule", pattern="bistro", category="food"))
        self.assertIn("falta entry", self.refused("classify_entry", category="food.restaurants"))
        self.assertIn("argumento desconhecido", self.refused("list_pending", other=1))
        self.refused("list_pending", limit=1000)
        self.refused("undo_import", document="1")
        self.refused("nope")
        self.assertEqual(self.tool("list_pending")["entries"], 2)

    def test_em8_money_is_ready_to_show(self) -> None:
        self.assertEqual([money(v) for v in (0, 5, -1234567, 100000000)], ["R$ 0,00", "R$ 0,05", "-R$ 12.345,67", "R$ 1.000.000,00"])

    def test_em9_skill_only_mentions_tools_and_categories_that_exist(self) -> None:
        text = (ROOT / "addons" / "expenses" / "skills" / "expenses" / "SKILL.md").read_text(encoding="utf-8")
        labels = self.tool("list_categories")["categories"]
        for category in re.findall(r"`((?:non_spending|food)\.\w+)`", text):
            self.assertIn(category, labels)
        fields = {"new_account", "already_imported", "due_estimated", "missing_bills", "goal_alerts", "data_until", "basis_label", "already_added", "not_in_statement", "projected_level", "new_names", "monthly_total", "previous_amount", "last_amount", "same_name", "to_suggest", "days_behind"}
        self.assertLessEqual(set(re.findall(r"`([a-z]+_[a-z_]+)`", text)), set(TOOLS) | fields)

    def test_em10_goal_warns_once_when_it_is_crossed(self) -> None:
        self.tool("set_goal", category="food", amount="R$ 1.500,00")
        self.tool("set_goal", category="total", amount="5000")
        self.assertNotIn("goal_alerts", self.load())
        alert = self.tool("add_rule", pattern="bistro", category="food.restaurants")["goal_alerts"]
        self.assertEqual([(r["category"], r["spent"], r["left"], r["percent"], r["level"]) for r in alert["rows"]],
                         [("food", "R$ 1.234,50", "R$ 265,50", "82%", "near")])
        entry = self.tool("list_entries", name="misteriosa")["rows"][0]["entry"]
        self.assertNotIn("goal_alerts", self.tool("classify_entry", entry=entry, category="shopping.home_decor"))
        report = self.tool("goal_report")
        self.assertEqual((report["month"], report["uncategorized"], [g["category"] for g in report["goals"]]), ("2026-02", "R$ 0,00", ["total", "food"]))
        self.assertEqual(report["data_until"], [{"source": "card", "member": "owner", "until": "2026-02-26"}])
        # a fatura vai até o dia 26 de um mês de 28: o ritmo é uma regra de três em cima disso
        self.assertEqual(report["pace"], {"day": "2026-02-26", "days_left": 2})
        food = report["goals"][1]
        self.assertEqual((food["expected"], food["projection"], food["projected_level"]), ("R$ 1.392,85", "R$ 1.329,46", "near"))
        self.assertNotIn("pace", self.tool("goal_report", month="2026-01"))
        self.tool("remove_goal", category="food")
        self.assertEqual(len(self.tool("goal_report")["goals"]), 1)

    def test_em14_month_against_the_months_before(self) -> None:
        before = self.tmp / "doc_2_Nubank_2026-02-05.ofx"
        before.write_text(file("card", [row("20260110", "-300.00", "Bistro Ficticio", fitid("20260109", 3))], "-300.00",
                               "20251226", "20260126"), encoding="utf-8")
        self.tool("import_file", path=str(before), member="owner")
        self.load()
        self.tool("add_rule", pattern="bistro", category="food.restaurants")
        t = self.tool("spending_trends", month="2026-02")
        self.assertEqual((t["open"], t["day"], t["total"], t["average"]), (True, "2026-02-26", "R$ 1.300,00", "R$ 100,00"))
        food = t["rows"][0]
        # média de 3 meses: 300 / 3 = 100; até o dia 26 de 28, o costume é 92,85
        self.assertEqual((food["category"], food["spent"], food["average"], food["usual"], food["change"], food["above"]),
                         ("food", "R$ 1.234,50", "R$ 100,00", "R$ 92,85", "R$ 1.141,65", True))
        self.assertEqual([n["name"] for n in t["new_names"]], [])  # o bistrô já existia; a loja nova ficou abaixo de R$ 100
        self.assertEqual([m["month"] for m in t["months"]], ["2025-11", "2025-12", "2026-01"])
        closed = self.tool("spending_trends", month="2026-01")
        self.assertEqual((closed["open"], closed["rows"][0]["usual"], closed["new_names"][0]["name"]), (False, "R$ 0,00", "Bistro Ficticio"))

    def bills(self, *months: tuple[str, str, str, list[str], str]) -> None:
        for n, (due, start, end, rows, balance) in enumerate(months):
            f = self.tmp / f"doc_{n + 5}_Nubank_{due}.ofx"
            f.write_text(file("card", rows, balance, start, end), encoding="utf-8")
            self.tool("import_file", path=str(f), member="owner")

    def test_em15_charges_that_come_back_every_month(self) -> None:
        self.bills(("2026-01-05", "20251126", "20251226", [row("20251210", "-39.90", "Streaming Ficticio", fitid("20251210", 1))], "-39.90"),
                   ("2026-02-05", "20251226", "20260126", [row("20260110", "-39.90", "Streaming Ficticio", fitid("20260110", 2)),
                                                           row("20260111", "-39.90", "Streaming Ficticio", fitid("20260111", 3)),
                                                           row("20260112", "-80.00", "Mercado Inventado", fitid("20260112", 4))], "-159.80"),
                   ("2026-03-05", "20260126", "20260226", [row("20260210", "-44.90", "Streaming Ficticio", fitid("20260210", 5)),
                                                           row("20260212", "-95.00", "Mercado Inventado", fitid("20260212", 6))], "-139.90"))
        r = self.tool("recurring_charges")
        self.assertEqual((r["names"], r["monthly_total"], r["months"][-1]), (1, "R$ 39,90", "2026-02"))  # o mercado só veio em 2 meses
        s = r["rows"][0]
        self.assertEqual((s["name"], s["usual"], s["months"], s["changed"], s["previous_amount"], s["last_amount"], s["twice"], s["active"]),
                         ("Streaming Ficticio", "R$ 39,90", 3, True, "R$ 39,90", "R$ 44,90", ["2026-01"], True))

    def test_em16_goal_of_putting_money_aside(self) -> None:
        bank = self.tmp / "doc_9_extrato.ofx"
        bank.write_text(file("bank", [row("20260203", "-500.00", "Aplicacao RDB Ficticia", fitid("20260203", 7)),
                                      row("20260210", "120.00", "Resgate RDB Ficticio", fitid("20260210", 8)),
                                      row("20260211", "-50.00", "Padaria Imaginaria", fitid("20260211", 9))], "1000.00"), encoding="utf-8")
        self.tool("import_file", path=str(bank), member="owner")
        self.tool("add_rule", pattern="aplicacao rdb", category="non_spending.investment_in")
        self.tool("add_rule", pattern="resgate rdb", category="non_spending.investment_out")
        goal = self.tool("set_goal", category="savings", amount="400")["goals"][0]
        self.assertEqual((goal["kind"], goal["spent"], goal["left"], goal["percent"], goal["reached"], goal["level"]),
                         ("saving", "R$ 380,00", "R$ 20,00", "95%", False, "ok"))
        self.assertNotIn("projection", goal)
        self.assertTrue(self.tool("set_goal", category="savings", amount="380")["goals"][0]["reached"])
        self.assertEqual(self.tool("spending_report", month="2026-02")["total"], "R$ 50,00")  # guardar não é gasto

    def test_em17_pdf_is_read_but_never_imported(self) -> None:
        self.assertIn("não achei", self.refused("read_pdf", path=str(self.bill)))
        fake = self.tmp / "fake.pdf"
        fake.write_text("isto não é um PDF", encoding="utf-8")
        self.assertIn("não é um PDF", self.refused("read_pdf", path=str(fake)))
        if not shutil.which("pdftotext"):
            self.skipTest("pdftotext não instalado")
        stream = b"BT /F1 12 Tf 72 720 Td (Comprovante de pagamento) Tj 0 -20 Td (Valor: R$ 123,45 para Loja Inventada) Tj ET"
        objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                   b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
                   b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
                   b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
        body, offsets = b"%PDF-1.4\n", []
        for n, o in enumerate(objects, 1):
            offsets.append(len(body))
            body += b"%d 0 obj\n%s\nendobj\n" % (n, o)
        xref = len(body)
        body += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
        body += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
        real = self.tmp / "comprovante.pdf"
        real.write_bytes(body)
        read = self.tool("read_pdf", path=str(real))
        self.assertIn("R$ 123,45 para Loja Inventada", read["text"])
        self.assertFalse(read["truncated"])
        self.assertEqual(self.tool("list_documents")["documents"], [])  # ler não importa
        self.stop()
        self.start(EXPENSES_PDF_DIRS=str(self.tmp / "inbox"))
        self.assertIn("recebido na conversa", self.refused("read_pdf", path=str(real)))

    def test_em11_bad_goals_are_refused(self) -> None:
        for amount in ("0", "-10", "mil", "1.5", "10,999", ""):
            self.refused("set_goal", category="food", amount=amount)
        for category in ("nope", "uncategorized", "income.salary", "non_spending"):
            self.refused("set_goal", category=category, amount="100")
        self.refused("remove_goal", category="food")
        self.assertEqual([cents(t) for t in ("1500", "1.500", "1.500,00", "R$ 1500,5")], [150000, 150000, 150000, 150050])

    def test_em12_family_group_never_sees_income_nor_undoes(self) -> None:
        bank = self.tmp / "bank.ofx"
        bank.write_text(file("bank", [row("20260305", "5000.00", "Empresa Ficticia", fitid("20260305", 10)),
                                      row("20260306", "-40.00", "Loja Misteriosa", fitid("20260306", 11))], "1.00", "20260301", "20260331"), encoding="utf-8")
        self.tool("import_file", path=str(bank), member="owner")
        self.tool("add_rule", pattern="empresa ficticia", category="income.salary", direction="in")
        rule = self.tool("list_rules")["rules"][0]["rule"]
        self.tool("remove_rule", rule=rule)
        self.stop()
        self.start(EXPENSES_SHARED="1")
        names = {t["name"] for t in self.ask("tools/list")["result"]["tools"]}
        self.assertEqual(set(TOOLS) - names, {"income_report", "undo_import", "remove_rule"})
        self.refused("income_report")
        self.refused("undo_import", document=1)
        self.assertEqual([r["name"] for r in self.tool("list_pending")["rows"]], ["Loja Misteriosa"])
        self.assertIn("renda", self.refused("add_rule", pattern="empresa ficticia", category="income.salary"))
        self.assertEqual(self.tool("add_rule", pattern="empresa ficticia", category="non_spending.own_transfer")["names"], [])
        for name in ("list_pending", "list_entries", "spending_report", "goal_report", "goal_history"):
            self.assertNotIn("Empresa", json.dumps(self.tool(name)))
            self.assertNotIn("5.000,00", json.dumps(self.tool(name)))

    def test_em13_receipt_is_answered_with_what_happened(self) -> None:
        self.load()
        old = {"amount": "1.234,50", "date": "2026-02-04", "payee": "Bistro Ficticio", "method": "credit_card", "member": "owner"}
        self.assertEqual(self.tool("add_receipt", **old)["status"], "matched")
        self.tool("set_goal", category="food", amount="50")
        new = {"amount": "45,00", "date": "2026-02-20", "payee": "Padaria Ficticia", "method": "cash", "member": "owner", "note": "bolo"}
        r = self.tool("add_receipt", **new)
        self.assertEqual((r["status"], r["name"], r["amount"], r["label"]), ("added", "Padaria Ficticia", "R$ 45,00", "Padaria e café"))
        self.assertEqual(r["goal_alerts"]["rows"][0]["percent"], "90%")
        self.assertEqual(self.tool("add_receipt", **new)["status"], "already_added")
        listed = self.tool("list_receipts")
        self.assertEqual((listed["receipts"], listed["waiting"]), (2, 1))
        self.assertEqual(len(self.tool("list_documents")["documents"]), 1)
        self.tool("remove_receipt", receipt=r["receipt"])
        self.assertEqual(self.tool("spending_report", basis="monthly")["total"], "R$ 1.300,00")
        self.assertIn("pessoas são", self.refused("add_receipt", **{**new, "member": "beltrana"}))
        self.assertIn("fatura", self.refused("add_receipt", **{**new, "payee": "Fatura do cartão Nubank"}))
        self.refused("add_receipt", **{**new, "date": "2999-01-01"})
        self.refused("add_receipt", **{**new, "date": "20/02/2026"})

    def second_bill(self) -> None:
        self.load()
        self.bills(("2026-04-05", "20260226", "20260326", [row("20260310", "-40.00", "Loja Misteriosa", fitid("20260310", 3)),
                                                           row("20260311", "-22.00", "Posto Inventado", fitid("20260311", 4))], "-62.00"))

    def test_em18_fixing_one_purchase_offers_the_rule(self) -> None:
        self.second_bill()
        entry = next(r["example"] for r in self.tool("list_pending")["rows"] if r["name"] == "Loja Misteriosa")
        same = self.tool("classify_entry", entry=entry, category="shopping.home_decor")["same_name"]
        self.assertEqual((same["name"], same["entries"], same["applied"]), ("Loja Misteriosa", 1, False))
        self.assertIn(same["total"], ("R$ 40,00", "R$ 65,50"))  # a outra compra da loja, seja qual for a do exemplo
        self.assertEqual(self.tool("list_rules")["rules"], [])
        done = self.tool("classify_entry", entry=entry, category="shopping.home_decor", same_name=True)["same_name"]
        self.assertEqual((done["applied"], done["entries"]), (True, 1))
        self.assertEqual([r["name"] for r in self.tool("list_pending")["rows"]], ["Bistro Ficticio"])
        rule = self.tool("list_rules")["rules"][0]
        self.assertEqual((rule["pattern"], rule["method"], rule["direction"], rule["suggested"]), ("loja misteriosa", "credit_card", "out", False))
        # nome que só aparece uma vez não oferece regra
        only = self.tool("list_pending")["rows"][0]["example"]
        self.assertNotIn("same_name", self.tool("classify_entry", entry=only, category="food.restaurants"))
        self.assertIn("true ou false", self.refused("classify_entry", entry=only, category="food.restaurants", same_name="sim"))

    def test_em19_assistant_classifies_clear_names_and_the_person_can_refuse(self) -> None:
        self.assertEqual([r["name"] for r in self.load()["to_suggest"]["rows"]], ["Bistro Ficticio", "Loja Misteriosa"])
        self.second_bill()
        r = self.tool("suggest_rule", pattern="bistro", category="food.restaurants")
        self.assertEqual((r["entries"], r["names"], r["suggested"]), (1, ["Bistro Ficticio"], True))
        self.assertEqual([(x["pattern"], x["total"], x["label"]) for x in self.tool("list_suggestions")["rows"]],
                         [("bistro", "R$ 1.234,50", "Restaurantes e bares")])
        self.assertTrue(self.tool("list_rules")["rules"][0]["suggested"])
        # não cria nada se não pegar lançamento sem categoria, se mudar o que já tem categoria, ou para renda e transferência
        self.assertIn("nenhum", self.refused("suggest_rule", pattern="inexistente", category="food.restaurants"))
        self.assertIn("já têm categoria", self.refused("suggest_rule", pattern="inventado", category="food.restaurants"))  # o posto
        self.assertIn("pergunte", self.refused("suggest_rule", pattern="loja", category="non_spending.own_transfer"))
        self.refused("suggest_rule", pattern="loja", category="food.restaurants", method="pix")
        self.assertEqual(self.tool("list_suggestions")["suggestions"], 1)
        # a regra da pessoa com o mesmo texto troca a sugestão; outra, mais curta, ganha da sugestão mais longa
        self.tool("add_rule", pattern="bistro", category="food.delivery")
        self.assertEqual((self.tool("list_suggestions")["suggestions"], len(self.tool("list_rules")["rules"])), (0, 1))
        self.assertIn("já tem uma regra", self.refused("suggest_rule", pattern="bistro", category="food.restaurants"))
        self.tool("add_rule", pattern="loja", category="shopping.home_decor")
        self.assertIn("nenhum", self.refused("suggest_rule", pattern="loja misteriosa", category="food.groceries"))

    def test_em19_group_can_refuse_a_suggestion_but_not_a_rule(self) -> None:
        self.load()
        self.stop()
        self.start(EXPENSES_SHARED="1")
        rule = self.tool("suggest_rule", pattern="loja misteriosa", category="shopping.home_decor")["rule"]
        kept = self.tool("add_rule", pattern="bistro", category="food.restaurants")["rule"]
        self.assertIn("não há sugestão", self.refused("reject_suggestion", rule=kept))
        self.tool("reject_suggestion", rule=rule)
        self.assertEqual([r["name"] for r in self.tool("list_pending")["rows"]], ["Loja Misteriosa"])
        self.refused("reject_suggestion", rule=rule)

    def test_em20_each_account_says_how_fresh_it_is(self) -> None:
        self.assertEqual(self.tool("accounts_status"), {"state": "empty", "accounts": []})
        self.load()
        self.bills(("2026-06-05", "20260426", "20260526", [row("20260510", "-10.00", "Loja Misteriosa", fitid("20260510", 5))], "-10.00"))
        status = self.tool("accounts_status")
        card = status["accounts"][0]
        self.assertEqual((status["state"], card["state"], card["source"], card["member"], card["until"], card["documents"], card["uncategorized"]),
                         ("missing", "missing", "card", "owner", "2026-05-26", 2, 3))
        self.assertEqual(card["missing_bills"], [{"start": "2026-02-26", "end": "2026-04-26"}])
        self.assertEqual(len(card["ending"]), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
