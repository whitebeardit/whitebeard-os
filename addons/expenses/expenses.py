#!/usr/bin/env python3
"""expenses.py — linha de comando do add-on expenses: importa, classifica e mostra os totais. Só biblioteca padrão.

Os dados ficam em $JARVIS_DATA/expenses (ou --data PASTA), nunca no repositório.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date

import goals
from ofx_reader import OfxError
from report import BASES, Report
from store import METHODS, Store, StoreError, data_dir


def month(text: str) -> str:
    return date.fromisoformat(text + "-01").strftime("%Y-%m")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", help="pasta dos dados (padrão: $JARVIS_DATA/expenses)")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("import", help="importa um OFX")
    p.add_argument("file")
    p.add_argument("--due", type=date.fromisoformat, help="vencimento da fatura, AAAA-MM-DD (padrão: o do nome do arquivo)")
    p.add_argument("--member", help="de quem é a conta ou o cartão")
    p = sub.add_parser("undo", help="desfaz uma importação")
    p.add_argument("document", type=int)
    p = sub.add_parser("rule-add", help="cria uma regra: texto do nome → categoria")
    p.add_argument("pattern")
    p.add_argument("category")
    p.add_argument("--member")
    p.add_argument("--method", choices=METHODS)
    p.add_argument("--direction", choices=("in", "out"))
    p = sub.add_parser("rule-remove", help="apaga uma regra")
    p.add_argument("rule", type=int)
    sub.add_parser("rules", help="lista as regras")
    p = sub.add_parser("classify", help="classifica um lançamento só")
    p.add_argument("entry")
    p.add_argument("category")
    p.add_argument("--member")
    sub.add_parser("pending", help="o que falta classificar")
    p = sub.add_parser("report", help="totais; --path desce um nível")
    p.add_argument("--month", type=month, help="AAAA-MM")
    p.add_argument("--basis", choices=BASES, default="cash")
    p.add_argument("--path", help="grupo ou categoria, ex.: food ou food.restaurants")
    p.add_argument("--member")
    sub.add_parser("gaps", help="faturas que faltam entre as importadas")
    p = sub.add_parser("goal-set", help="cria ou muda a meta mensal de um grupo, de uma categoria ou do total")
    p.add_argument("category", help="total, food, food.restaurants...")
    p.add_argument("amount", type=int, help="em centavos")
    p = sub.add_parser("goal-remove", help="apaga uma meta")
    p.add_argument("category")
    p = sub.add_parser("goals", help="quanto já foi gasto de cada meta")
    p.add_argument("--month", type=month, help="AAAA-MM (padrão: o mês mais novo com lançamento)")
    return ap


def run(store: Store, a: argparse.Namespace) -> object:
    match a.command:
        case "import":
            return store.import_file(a.file, a.due, a.member)
        case "undo":
            return store.undo_import(a.document)
        case "rule-add":
            return store.add_rule(a.pattern, a.category, a.member, a.method, a.direction)
        case "rule-remove":
            store.remove_rule(a.rule)
            return {"rule": a.rule, "status": "removed"}
        case "rules":
            return [dict(r) for r in store.db.execute("SELECT * FROM rules ORDER BY id")]
        case "classify":
            store.classify_entry(a.entry, a.category, a.member)
            return {"entry": a.entry, "category": a.category}
        case "pending":
            return store.pending()
        case "report":
            return Report(store).summary(a.basis, a.month, a.path, a.member)
        case "goal-set":
            goals.set_goal(store, a.category, a.amount)
            return {"category": a.category, "goal": a.amount}
        case "goal-remove":
            goals.remove_goal(store, a.category)
            return {"category": a.category, "status": "removed"}
        case "goals":
            return goals.progress(store, a.month or goals.latest_month(store))
        case _:
            return Report(store).gaps()


def main() -> int:
    a = parser().parse_args()
    try:
        with Store(a.data or data_dir()) as store:
            print(json.dumps(run(store, a), ensure_ascii=False, indent=2))
    except (StoreError, OfxError, OSError, sqlite3.Error) as e:
        print(f"[expenses] {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
