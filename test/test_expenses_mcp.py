"""Servidor MCP do add-on expenses (EM1–EM13), falando pelo stdio como o Hermes fala. Todos os dados são inventados."""
from __future__ import annotations

import json
import os
import re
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
        fields = {"new_account", "already_imported", "due_estimated", "missing_bills", "goal_alerts", "data_until", "basis_label", "already_added", "not_in_statement", "projected_level", "new_names"}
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
