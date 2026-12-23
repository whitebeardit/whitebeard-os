"""report.py — totais de gasto do add-on expenses, nas visões caixa e competência.

Competência: a compra conta inteira na data em que foi feita, mesmo parcelada.
Caixa: conta quando o dinheiro sai. No cartão, é o dia em que a fatura foi paga. Se ela foi paga em partes, cada
pagamento cobre as compras da mais antiga para a mais nova, então a soma do mês é sempre o que saiu. O que ainda não foi
pago usa o vencimento e sai como previsão (`forecast`).
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from store import UNCATEGORIZED, Store, member_key

BASES = ("cash", "accrual")
PAYMENT_WINDOW = 45  # dias depois do fechamento em que um pagamento do extrato ainda pode ser desta fatura


@dataclass
class Item:
    entry: str
    day: date
    amount: int  # centavos; positivo = gasto, negativo = devolução
    category: str
    member: str
    merchant: str
    method: str
    forecast: bool = False
    estimated: bool = False


def add_months(day: date, n: int) -> date:
    y, m = divmod(day.month - 1 + n, 12)
    return date(day.year + y, m + 1, min(day.day, calendar.monthrange(day.year + y, m + 1)[1]))


def is_spending(e) -> bool:
    if e["category"].split(".")[0] in ("non_spending", "income"):
        return False
    # entrada na conta sem classificação é receita a identificar, não gasto negativo
    return not (e["source"] == "bank" and e["amount"] > 0 and e["category"] == UNCATEGORIZED)


class Report:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.entries = store.db.execute(
            "SELECT e.*, a.source, a.member AS account_member FROM entries e JOIN accounts a ON a.id = e.account_id"
            " ORDER BY e.posted, e.position").fetchall()
        self.bills = store.db.execute(
            "SELECT s.* FROM statements s JOIN accounts a ON a.id = s.account_id WHERE a.source = 'card'"
            " ORDER BY s.account_id, s.start").fetchall()
        self.by_bill = defaultdict(list)
        for e in self.entries:
            self.by_bill[e["statement_id"]].append(e)
        self.matched_payments: set[str] = set()
        self.payments = self.match_payments()

    def match_payments(self) -> dict[int, list[tuple[date, int]]]:
        """Pagamentos de cada fatura: os antecipados, os que aparecem na fatura seguinte e, na falta dela, o do extrato."""
        out: dict[int, list[tuple[date, int]]] = {}
        by_start = {(b["account_id"], b["start"]): b for b in self.bills}
        on_card = {e["fitid"] for e in self.entries if e["source"] == "card" and e["kind"] == "bill_payment"}
        loose = [e for e in self.entries if e["source"] == "bank" and e["kind"] == "bill_payment" and e["fitid"] not in on_card]
        for b in self.bills:
            own = [e for e in self.by_bill[b["id"]] if e["kind"] == "bill_payment" and e["prepayment"]]
            following = by_start.get((b["account_id"], b["end"]))
            later = [e for e in self.by_bill[following["id"]] if e["kind"] == "bill_payment" and not e["prepayment"]] if following else []
            self.matched_payments |= {e["fitid"] for e in own + later}
            if not later:
                end = date.fromisoformat(b["end"])
                same = [e for e in loose if e["fitid"] not in self.matched_payments and e["amount"] == b["balance"]
                        and 0 <= (date.fromisoformat(e["posted"]) - end).days <= PAYMENT_WINDOW]
                if len(same) == 1:
                    later = same
                    self.matched_payments.add(same[0]["fitid"])
            out[b["id"]] = sorted((date.fromisoformat(e["posted"]), abs(e["amount"])) for e in own + later)
        return out

    @staticmethod
    def item(e, day: date, amount: int, **flags: bool) -> Item:
        return Item(e["id"], day, amount, e["category"], e["member"], e["merchant"], e["method"], **flags)

    def cash(self) -> list[Item]:
        items = [self.item(e, date.fromisoformat(e["posted"]), -e["amount"]) for e in self.entries if e["source"] == "bank"]
        latest = {b["account_id"]: b for b in self.bills}
        refunded = {(e["account_id"], e["fitid"]) for e in self.entries if e["kind"] == "refund"}
        for b in self.bills:
            lines = [e for e in self.by_bill[b["id"]] if e["kind"] != "bill_payment"]
            slots = [[day, amount] for day, amount in self.payments[b["id"]]]
            due, paid = date.fromisoformat(b["due"]), sum(a for _, a in slots)
            debits, credits = [e for e in lines if e["amount"] < 0], [e for e in lines if e["amount"] >= 0]
            settled = paid >= -sum(e["amount"] for e in lines)
            last = slots[-1][0] if slots else due
            # o que foi devolvido na fatura diminui o último pagamento dela
            if settled and slots:
                slots[-1][1] += sum(e["amount"] for e in credits)
            for e in debits:
                left = -e["amount"]
                while left:
                    while slots and not slots[0][1]:
                        slots.pop(0)
                    part = min(left, slots[0][1]) if slots else left
                    items.append(self.item(e, slots[0][0] if slots else due, part, forecast=not slots and not settled))
                    if slots:
                        slots[0][1] -= part
                    left -= part
                if e["installment"] and b["id"] == latest[b["account_id"]]["id"] and (e["account_id"], e["fitid"]) not in refunded:
                    items += [self.item(e, add_months(due, n), -e["amount"], forecast=True, estimated=True)
                              for n in range(1, e["installments"] - e["installment"] + 1)]
            items += [self.item(e, last if settled else due, -e["amount"], forecast=not settled) for e in credits]
        return self.spending(items)

    def accrual(self) -> list[Item]:
        items, plans = [], defaultdict(list)
        for e in self.entries:
            if e["installment"]:
                plans[e["account_id"], e["fitid"]].append(e)
            elif e["kind"] != "bill_payment":
                items.append(self.item(e, date.fromisoformat(e["purchased"] or e["posted"]), -e["amount"]))
        for parts in plans.values():
            first = min(parts, key=lambda e: e["installment"])
            missing = first["installments"] - len(parts)
            known = -sum(e["amount"] for e in parts)
            day = (date.fromisoformat(first["purchased"]) if first["purchased"]
                   else add_months(date.fromisoformat(first["posted"]), 1 - first["installment"]))
            items.append(self.item(first, day, known + missing * -parts[-1]["amount"], estimated=missing > 0))
        return self.spending(items)

    def spending(self, items: list[Item]) -> list[Item]:
        keep = {e["id"] for e in self.entries if is_spending(e)}
        return [i for i in items if i.entry in keep]

    def items(self, basis: str = "cash", month: str | None = None, path: str | None = None, member: str | None = None) -> list[Item]:
        if basis not in BASES:
            raise ValueError(f"visão desconhecida: {basis}")
        member = member_key(member)
        return [i for i in getattr(self, basis)()
                if (not month or i.day.strftime("%Y-%m") == month) and (not member or i.member == member)
                and (not path or i.category == path or i.category.startswith(path + "."))]

    def summary(self, basis: str = "cash", month: str | None = None, path: str | None = None, member: str | None = None) -> dict:
        """Um nível abaixo de `path`: grupos → categorias → estabelecimentos."""
        items, labels = self.items(basis, month, path, member), self.store.taxonomy.labels
        leaf = path is not None and ("." in path or path == UNCATEGORIZED)
        rows: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
        for i in items:
            key = i.merchant if leaf else i.category if path else i.category.split(".")[0]
            rows[key][0] += i.amount
            rows[key][1] += i.amount if i.forecast else 0
            rows[key][2] += 1
        return {"basis": basis, "month": month, "path": path, "total": sum(i.amount for i in items),
                "forecast": sum(i.amount for i in items if i.forecast), "undetailed": self.undetailed(month) if not path and not member else None,
                "rows": [{"key": k, "label": k if leaf else labels[k], "total": t, "forecast": f, "items": n}
                         for k, (t, f, n) in sorted(rows.items(), key=lambda r: (-r[1][0], r[0]))]}

    def undetailed(self, month: str | None = None) -> dict:
        """Dinheiro que saiu da conta para pagar compras que o banco ainda não conhece. Não entra no total de gastos."""
        def inside(day: str) -> bool:
            return not month or day.startswith(month)
        bills = -sum(e["amount"] for e in self.entries if e["source"] == "bank" and e["kind"] == "bill_payment"
                     and e["fitid"] not in self.matched_payments and inside(e["posted"]))
        # o que foi para cada pessoa da família, menos o que as faturas dela já explicam no mesmo período
        family: dict[str, int] = defaultdict(int)
        for e in self.entries:
            if e["source"] == "bank" and e["category"] == "non_spending.family_transfer" and inside(e["posted"]):
                family[e["member"]] -= e["amount"]
        owner_of = {e["id"]: e["account_member"] for e in self.entries if e["source"] == "card"}
        for i in self.cash():
            if not i.forecast and inside(i.day.isoformat()) and owner_of.get(i.entry) in family:
                family[owner_of[i.entry]] -= i.amount
        return {"card_bills": bills, "family": {m: v for m, v in sorted(family.items()) if v > 0}}

    def gaps(self) -> list[dict]:
        """Períodos sem fatura entre duas faturas importadas do mesmo cartão."""
        return [{"account": a["account_id"], "start": a["end"], "end": b["start"]}
                for a, b in zip(self.bills, self.bills[1:])
                if a["account_id"] == b["account_id"] and date.fromisoformat(b["start"]) - date.fromisoformat(a["end"]) > timedelta(days=1)]
