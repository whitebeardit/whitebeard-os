"""goals.py — metas mensais de gasto do add-on expenses: quanto já foi, quanto falta e quando avisar.

A meta usa a visão `monthly` do relatório: cada compra no dia em que foi feita e, do parcelado, só a parcela do mês. Pela
visão de caixa, a compra de hoje no cartão só apareceria quando a fatura fosse paga, tarde demais para mudar alguma coisa.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta

from report import Report, add_months
from store import UNCATEGORIZED, Store, StoreError, now

TOTAL = "total"  # meta para o gasto inteiro da casa
WORK = "work"  # custo do trabalho de alguém da família: aparece no gasto, mas não na meta do total
NEAR = 80  # por cento
LEVELS = ("ok", "near", "over")


def check_target(store: Store, category: str) -> str:
    if category != TOTAL and (category not in store.taxonomy.labels or category == UNCATEGORIZED
                              or category.split(".")[0] in ("income", "non_spending")):
        raise StoreError(f"não dá para criar meta para {category}: use {TOTAL}, um grupo ou uma categoria de gasto")
    return category


def set_goal(store: Store, category: str, amount: int) -> None:
    check_target(store, category)
    if amount <= 0:
        raise StoreError("o valor da meta precisa ser maior que zero")
    store.db.execute("INSERT OR REPLACE INTO goals VALUES (?, ?, ?)", (category, amount, now()))


def remove_goal(store: Store, category: str) -> None:
    if not store.db.execute("DELETE FROM goals WHERE category = ?", (category,)).rowcount:
        raise StoreError(f"não há meta para {category}")


def latest_month(store: Store, today: date | None = None) -> str:
    """O mês mais novo com lançamento. A fatura aberta pode ter data futura; ela não conta."""
    today = today or date.today()
    last = store.db.execute("SELECT MAX(posted) FROM entries WHERE posted <= ?", (today.isoformat(),)).fetchone()[0]
    return (last or today.isoformat())[:7]


def progress(store: Store, month: str) -> list[dict]:
    items = Report(store).items("monthly", month)
    rows = []
    for g in store.db.execute("SELECT category, amount FROM goals ORDER BY category = 'total' DESC, category"):
        path, goal = g["category"], g["amount"]
        spent = sum(i.amount for i in items if (path == TOTAL and not i.category.startswith(WORK + ".")) or i.category == path or i.category.startswith(path + "."))
        level = "over" if spent >= goal else "near" if spent * 100 >= goal * NEAR else "ok"
        rows.append({"category": path, "label": "Total da família" if path == TOTAL else store.taxonomy.labels[path],
                     "goal": goal, "spent": spent, "left": goal - spent, "percent": spent * 100 // goal, "level": level})
    return rows


def crossed(before: list[dict], after: list[dict]) -> list[dict]:
    """As metas que subiram de nível: é só disso que o assistente avisa."""
    level = {r["category"]: LEVELS.index(r["level"]) for r in before}
    return [r for r in after if LEVELS.index(r["level"]) > level.get(r["category"], 0)]


def data_until(store: Store) -> list[dict]:
    """Até que dia cada conta tem dados: a fatura aberta vai até o dia em que foi importada, não até o fechamento."""
    rows = store.db.execute(
        "SELECT a.id, a.source, a.member, s.end, d.imported_at FROM statements s JOIN accounts a ON a.id = s.account_id"
        " JOIN documents d ON d.id = s.document_id WHERE a.source != 'receipt' ORDER BY a.id").fetchall()
    last: dict[int, dict] = {}
    for r in rows:
        until = min(r["end"], datetime.fromisoformat(r["imported_at"]).astimezone().date().isoformat())
        if r["id"] not in last or until > last[r["id"]]["until"]:
            last[r["id"]] = {"source": r["source"], "member": r["member"], "until": until}
    return list(last.values())


def is_covered(store: Store, month: str) -> bool:
    """Todas as contas têm extrato ou fatura para o mês inteiro."""
    first = date.fromisoformat(month + "-01")
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    accounts: dict[int, list[tuple[date, date]]] = {}
    for r in store.db.execute("SELECT s.account_id, s.start, s.end FROM statements s JOIN accounts a ON a.id = s.account_id"
                              " WHERE a.source != 'receipt' ORDER BY s.start"):
        accounts.setdefault(r["account_id"], []).append((date.fromisoformat(r["start"]), date.fromisoformat(r["end"])))
    for periods in accounts.values():
        day = first - timedelta(days=1)
        for start, end in periods:
            if start <= day + timedelta(days=1):
                day = max(day, end)
        if day < last:
            return False
    return bool(accounts)


def history(store: Store, months: int, today: date | None = None) -> dict:
    """Gasto por grupo nos últimos meses fechados: a base para propor metas."""
    current = date.fromisoformat(latest_month(store, today) + "-01")
    names = [add_months(current, -n).strftime("%Y-%m") for n in range(months, 0, -1)]
    items = Report(store).items("monthly")
    spent: dict[str, dict[str, int]] = {}
    for i in items:
        month = i.day.strftime("%Y-%m")
        if month in names:
            group = spent.setdefault(i.category.split(".")[0], {})
            group[month] = group.get(month, 0) + i.amount
    rows = [{"category": g, "label": store.taxonomy.labels[g], "average": sum(v.values()) // months,
             "months": {m: v.get(m, 0) for m in names}} for g, v in spent.items()]
    return {"months": [{"month": m, "complete": is_covered(store, m)} for m in names],
            "rows": sorted(rows, key=lambda r: (-r["average"], r["category"]))}
