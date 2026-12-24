"""recurring.py — cobranças que se repetem (assinaturas, mensalidades) no add-on expenses.

Usa a visão de competência: a compra parcelada aparece uma vez só, então parcela não vira assinatura. Uma cobrança é
recorrente quando o mesmo nome aparece em pelo menos 3 meses, com valor parecido, uma vez por mês e perto do mesmo dia.
Restaurante, posto e padaria também repetem nome e valor, mas em dias soltos: isso é hábito, não assinatura.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from statistics import median

from goals import latest_month
from report import Report, add_months
from store import Store, normalize

MIN_MONTHS = 3
CLOSE = 20  # por cento: até aqui o valor ainda é "o mesmo" (reajuste, câmbio)
NEAR_DAY = 5  # dias em volta do dia de costume; fim de semana e feriado empurram a cobrança
CHANGED = 5  # por cento: daqui em diante a última cobrança conta como mudança de preço


def find(store: Store, months: int = 6, today: date | None = None) -> dict:
    last = date.fromisoformat(latest_month(store, today) + "-01")
    names = [add_months(last, -n).strftime("%Y-%m") for n in range(months - 1, -1, -1)]
    charges = defaultdict(list)
    for i in Report(store).items("accrual"):
        if i.amount > 0 and i.day.strftime("%Y-%m") in names:
            charges[normalize(i.merchant)].append(i)
    rows = []
    for items in charges.values():
        usual = median(i.amount for i in items)
        same = sorted((i for i in items if abs(i.amount - usual) * 100 <= usual * CLOSE), key=lambda i: (i.day, i.entry))
        by_month = defaultdict(list)
        for i in same:
            by_month[i.day.strftime("%Y-%m")].append(i)
        if len(by_month) < MIN_MONTHS or len(same) > len(by_month) + 1 or len(same) * 10 < len(items) * 6:
            continue
        days = [v[0].day.day for v in by_month.values()]
        usual_day = int(median(days))
        off = sum(min(abs(d - usual_day), 30 - abs(d - usual_day)) > NEAR_DAY for d in days)
        if off > (len(days) > 3):  # com 4 meses ou mais, um mês fora do dia ainda passa
            continue
        newest, before = same[-1], same[-2]
        rows.append({"name": newest.merchant, "category": newest.category, "label": store.taxonomy.labels[newest.category],
                     "usual": int(usual), "months": len(by_month), "day": usual_day, "since": same[0].day.isoformat(), "last_day": newest.day.isoformat(),
                     "last_amount": newest.amount, "previous_amount": before.amount,
                     "changed": abs(newest.amount - before.amount) * 100 > before.amount * CHANGED,
                     "twice": sorted(m for m, v in by_month.items() if len(v) > 1),
                     "active": newest.day.strftime("%Y-%m") in names[-2:]})
    rows.sort(key=lambda r: (not r["active"], -r["usual"], r["name"]))
    return {"months": names, "monthly_total": sum(r["usual"] for r in rows if r["active"]), "rows": rows}
