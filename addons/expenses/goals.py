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
SAVINGS = "savings"  # meta de guardar dinheiro: conta o que foi aplicado menos o que foi resgatado
SAVED = ("non_spending.investment_in", "non_spending.investment_out")
WORK = "work"  # custo do trabalho de alguém da família: aparece no gasto, mas não na meta do total
NEAR = 80  # por cento
ABOVE = 130  # por cento do costume: daí em diante o grupo aparece como acima
WORTH = 10000  # centavos: diferença menor que isso não vale um aviso
LEVELS = ("ok", "near", "over")


def check_target(store: Store, category: str) -> str:
    if category == SAVINGS:
        return category
    if category != TOTAL and (category not in store.taxonomy.labels or category == UNCATEGORIZED
                              or category.split(".")[0] in ("income", "non_spending")):
        raise StoreError(f"não dá para criar meta para {category}: use {TOTAL}, {SAVINGS}, um grupo ou uma categoria de gasto")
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
        if path == SAVINGS:
            done = saved(store, month)
            rows.append({"category": path, "label": "Guardar no mês", "kind": "saving", "goal": goal, "spent": done, "left": goal - done,
                         "percent": max(done, 0) * 100 // goal, "level": "ok", "reached": done >= goal})
            continue
        spent = sum(i.amount for i in items if (path == TOTAL and not i.category.startswith(WORK + ".")) or i.category == path or i.category.startswith(path + "."))
        level = level_of(spent, goal)
        rows.append({"category": path, "label": "Total da família" if path == TOTAL else store.taxonomy.labels[path],
                     "goal": goal, "spent": spent, "left": goal - spent, "percent": spent * 100 // goal, "level": level})
    return rows


def saved(store: Store, month: str) -> int:
    """Aplicações menos resgates do mês, nas contas de banco. Resgatar mais do que aplicou dá negativo."""
    return -(store.db.execute(
        "SELECT COALESCE(SUM(e.amount), 0) FROM entries e JOIN accounts a ON a.id = e.account_id WHERE a.source = 'bank'"
        f" AND e.category IN (?, ?) AND substr(e.posted, 1, 7) = ?", (*SAVED, month)).fetchone()[0])


def crossed(before: list[dict], after: list[dict]) -> list[dict]:
    """As metas que subiram de nível: é só disso que o assistente avisa."""
    level = {r["category"]: LEVELS.index(r["level"]) for r in before}
    return [r for r in after if LEVELS.index(r["level"]) > level.get(r["category"], 0)]


def data_until(store: Store) -> list[dict]:
    return [{k: v for k, v in r.items() if k != "id"} for r in _until(store)]


def _until(store: Store) -> list[dict]:
    """Até que dia cada conta tem dados: a fatura aberta vai até o dia em que foi importada, não até o fechamento."""
    rows = store.db.execute(
        "SELECT a.id, a.source, a.member, s.end, d.imported_at FROM statements s JOIN accounts a ON a.id = s.account_id"
        " JOIN documents d ON d.id = s.document_id WHERE a.source != 'receipt' ORDER BY a.id").fetchall()
    last: dict[int, dict] = {}
    for r in rows:
        until = min(r["end"], datetime.fromisoformat(r["imported_at"]).astimezone().date().isoformat())
        if r["id"] not in last or until > last[r["id"]]["until"]:
            last[r["id"]] = {"id": r["id"], "source": r["source"], "member": r["member"], "until": until}
    return list(last.values())


BANK_LATE, CARD_LATE = 10, 40  # dias sem dados até a conta contar como atrasada; no cartão, uma fatura nova já fechou


def accounts(store: Store, today: date | None = None) -> list[dict]:
    """Cada conta com até que dia tem dados e o estado: `missing` (falta fatura no meio), `late` (parou de chegar) ou `ok`."""
    today = today or date.today()
    gaps: dict[int, list[dict]] = {}
    for g in Report(store).gaps():
        gaps.setdefault(g["account"], []).append({"start": g["start"], "end": g["end"]})
    until = {r["id"]: r for r in _until(store)}
    rows = store.db.execute(
        "SELECT a.id, a.source, a.member, a.number, COUNT(DISTINCT s.document_id) AS documents,"
        " (SELECT COUNT(*) FROM entries e WHERE e.account_id = a.id AND e.category = 'uncategorized' AND e.amount < 0) AS uncategorized"
        " FROM accounts a JOIN statements s ON s.account_id = a.id WHERE a.source != 'receipt' GROUP BY a.id ORDER BY a.id").fetchall()
    out = []
    for r in rows:
        day = until[r["id"]]["until"]
        behind = max(0, (today - date.fromisoformat(day)).days)
        missing = gaps.get(r["id"], [])
        state = "missing" if missing else "late" if behind > (CARD_LATE if r["source"] == "card" else BANK_LATE) else "ok"
        out.append({"source": r["source"], "member": r["member"], "ending": r["number"][-4:], "until": day, "days_behind": behind,
                    "state": state, "missing_bills": missing, "documents": r["documents"], "uncategorized": r["uncategorized"]})
    return out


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


def level_of(spent: int, goal: int) -> str:
    return "over" if spent >= goal else "near" if spent * 100 >= goal * NEAR else "ok"


def open_day(store: Store, month: str) -> tuple[int, int] | None:
    """(dia até onde há dados, dias do mês) quando o mês ainda está aberto; None quando já fechou ou não tem dados."""
    until = max((d["until"] for d in data_until(store)), default="")
    days = calendar.monthrange(int(month[:4]), int(month[5:]))[1]
    return (int(until[8:]), days) if until[:7] == month and int(until[8:]) < days else None


def pace(store: Store, month: str, rows: list[dict]) -> dict | None:
    """Ritmo de cada meta no mês aberto: quanto era esperado até o último dia com dados e onde o mês fecha nesse passo.

    A projeção é uma regra de três. Serve para gasto espalhado pelo mês (mercado, transporte); para conta paga de uma vez
    (escola, plano de saúde) ela erra, e o assistente precisa dizer que é estimativa.
    """
    if not (found := open_day(store, month)):
        return None
    day, days = found
    for r in rows:
        if r.get("kind") == "saving":  # guardar não tem ritmo: costuma ser uma aplicação só
            continue
        r["expected"], r["projection"] = r["goal"] * day // days, r["spent"] * days // day
        r["projected_level"] = level_of(r["projection"], r["goal"])
    return {"day": f"{month}-{day:02d}", "days_left": days - day}


def trends(store: Store, month: str, months: int = 3) -> dict:
    """O mês contra a média dos meses anteriores, por grupo, e os nomes que apareceram agora."""
    first = date.fromisoformat(month + "-01")
    names = [add_months(first, -n).strftime("%Y-%m") for n in range(months, 0, -1)]
    now_by, before_by, seen, fresh = {}, {}, set(), {}
    for i in Report(store).items("monthly"):
        m, group = i.day.strftime("%Y-%m"), i.category.split(".")[0]
        if m in names:
            before_by[group] = before_by.get(group, 0) + i.amount
            seen.add(i.merchant.casefold())
        elif m == month:
            now_by[group] = now_by.get(group, 0) + i.amount
            f = fresh.setdefault(i.merchant.casefold(), {"name": i.merchant, "category": i.category, "total": 0, "entries": 0})
            f["total"] += i.amount
            f["entries"] += 1
    day, days = open_day(store, month) or (1, 1)
    rows = []
    for g in set(now_by) | set(before_by):
        spent, average = now_by.get(g, 0), before_by.get(g, 0) // months
        usual = average * day // days  # no mês aberto, a média vale só até o dia com dados
        rows.append({"category": g, "label": store.taxonomy.labels[g], "spent": spent, "average": average, "usual": usual,
                     "change": spent - usual, "above": spent - usual >= WORTH and spent * 100 >= usual * ABOVE})
    new = sorted((f for k, f in fresh.items() if k not in seen and f["total"] >= WORTH), key=lambda f: (-f["total"], f["name"]))
    return {"month": month, "open": days > 1, **({"day": f"{month}-{day:02d}"} if days > 1 else {}),
            "months": [{"month": m, "complete": is_covered(store, m)} for m in names],
            "total": sum(now_by.values()), "average": sum(before_by.values()) // months,
            "rows": sorted(rows, key=lambda r: (-r["change"], r["category"])),
            "new_names": [{**f, "label": store.taxonomy.labels[f["category"]]} for f in new[:5]]}
