"""dashboard.py — painel do mês do add-on expenses: um HTML que abre sem internet e sem JavaScript, e a imagem dele.

O HTML desce de grupo para categoria e estabelecimento com <details>. A imagem é um resumo em duas colunas, para caber na
tela do celular sem perder a leitura, fotografado pelo Chrome ou Chromium da máquina; sem navegador, sai só o HTML. Renda não aparece. Só biblioteca padrão.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from datetime import date
from html import escape
from pathlib import Path

import goals
from report import Item, Report, add_months
from store import OWNER, UNCATEGORIZED, Store, money

BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome", "microsoft-edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
WIDTH, TIMEOUT, KEEP_DAYS = 1000, 60, 7
TOP_GROUPS = 9  # na imagem; o resto vai junto em "Outros"
MONTHS = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro", "novembro", "dezembro")
LEVEL = {"ok": ("✓", "dentro"), "near": ("!", "perto do limite"), "over": ("✕", "passou")}
SOURCE = {"card": "Cartão", "bank": "Conta"}
STATE = {"ok": ("ok", "✓", "em dia"), "late": ("near", "!", "sem arquivo novo"), "missing": ("over", "✕", "falta fatura")}
CSS = """
:root{color-scheme:light;--page:#f6f6f5;--surface:#fff;--ink:#191919;--ink2:#666;--line:#e6e6e4;--bar:#257de0;--track:#e4effc;
--soft:#9dc8f7;--mute:#b9b9b6;--ok:#0aac23;--near:#fbb315;--over:#dc3c3d}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#101010;--surface:#191919;--ink:#efefef;--ink2:#9c9c9c;--line:#333;
--bar:#338ced;--track:#22344a;--soft:#1757ac;--mute:#5c5c5a}}
:root.still{color-scheme:light;--page:#f6f6f5;--surface:#fff;--ink:#191919;--ink2:#666;--line:#e6e6e4;--bar:#257de0;--track:#e4effc;--soft:#9dc8f7;--mute:#b9b9b6}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,"Liberation Sans",sans-serif}
main{max-width:760px;margin:0 auto;padding:24px 16px}h1{font-size:20px;margin:0}h2{font-size:16px;margin:0 0 2px}
p{margin:0}.sub{color:var(--ink2);font-size:13px}section{background:var(--surface);border-radius:12px;padding:18px;margin-top:14px}
.hero{font-size:48px;font-weight:650;line-height:1.15;margin-top:4px}.tiles{display:flex;flex-wrap:wrap;gap:12px 28px;margin-top:14px}
.tiles b{display:block;font-size:18px;font-weight:600}.rows{margin-top:12px}
.row{display:grid;grid-template-columns:minmax(96px,30%) 1fr 104px;gap:12px;align-items:center;padding:6px 0;min-height:32px}
.row .n{overflow-wrap:anywhere}.v{font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
.bar{height:14px;border-radius:0 4px 4px 0;background:var(--bar);min-width:2px}.bar.mute{background:var(--mute)}
.meter{height:10px;border-radius:5px;background:var(--track);overflow:hidden}.meter i{display:block;height:100%;border-radius:5px;background:var(--bar)}
.meter .near{background:var(--near)}.meter .over{background:var(--over)}
.goal{padding:8px 0}.goal div:first-child{display:flex;justify-content:space-between;gap:12px;margin-bottom:5px}
.badge{display:inline-block;width:17px;height:17px;border-radius:50%;text-align:center;font-size:11px;line-height:17px;font-weight:700;color:#fff;background:var(--ok);margin-right:6px}
.badge.near{background:var(--near);color:#191919}.badge.over{background:var(--over)}
details>summary{list-style:none;cursor:pointer}details>summary::-webkit-details-marker{display:none}
summary .n::before{content:"›";display:inline-block;width:14px;color:var(--ink2)}details[open]>summary .n::before{transform:rotate(90deg)}
.still summary .n::before{content:none}summary:hover,.row:hover{background:var(--page)}
.in{margin-left:14px;border-left:1px solid var(--line);padding-left:12px}.in .bar{height:8px}
.cols{display:flex;align-items:flex-end;gap:10px;margin-top:16px}.cols div{flex:1;text-align:center;font-size:13px}
.cols i{display:block;width:24px;margin:4px auto 0;background:var(--soft);border-radius:4px 4px 0 0}.cols .now i{background:var(--bar)}
.cols .now{font-weight:600}.cols u{display:block;text-decoration:none;border-top:1px solid var(--line);padding-top:4px}
table{width:100%;border-collapse:collapse;margin-top:10px}td{padding:6px 0;border-top:1px solid var(--line);vertical-align:top}td+td{padding-left:12px}
.still .only-file{display:none}.still main{max-width:none;display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:start}
.still section{margin:0}.still .wide{grid-column:1/-1}.still .side{display:grid;gap:14px}.still .goal{padding:6px 0}.still .row{grid-template-columns:36% 1fr 104px}
"""


def month_name(month: str) -> str:
    return f"{MONTHS[int(month[5:]) - 1]} de {month[:4]}"


def person(member: str) -> str:
    return os.environ.get("EXPENSES_OWNER_NAME", "Titular") if member == OWNER else member.replace("_", " ").title()


def short(value: int) -> str:
    return f"{value / 100000:.1f} mil".replace(".", ",") if value >= 100000 else f"{value // 100}"


def grouped(items: list[Item], key) -> list[tuple[str, int, list[Item]]]:
    found: dict[str, list[Item]] = defaultdict(list)
    for i in items:
        found[key(i)].append(i)
    return sorted(((k, sum(i.amount for i in v), v) for k, v in found.items()), key=lambda r: (-r[1], r[0]))


def bar(name: str, value: int, top: int, mute: bool = False) -> str:
    width = max(0, 100 * value / top) if top > 0 else 0
    return (f'<span class="n">{escape(name)}</span><span><span class="bar{" mute" if mute else ""}" style="display:block;width:{width:.1f}%"></span></span>'
            f'<span class="v">{money(value)}</span>')


def by_group(items: list[Item]) -> list[tuple[str, int, list[Item]]]:
    """Do maior para o menor, com o que falta classificar no fim: ele não é um destino do dinheiro."""
    groups = [g for g in grouped(items, lambda i: i.category.split(".")[0]) if abs(g[1]) >= 100]
    return sorted(groups, key=lambda g: g[0] == UNCATEGORIZED)


def summary(items: list[Item], labels: dict[str, str]) -> str:
    groups = by_group(items)
    known, waiting = [(labels[g], v) for g, v, _ in groups if g != UNCATEGORIZED], [v for g, v, _ in groups if g == UNCATEGORIZED]
    if len(known) > TOP_GROUPS + 1:
        known = [*known[:TOP_GROUPS], ("Outros", sum(v for _, v in known[TOP_GROUPS:]))]
    top = max([v for _, v in known] + waiting + [0])
    return "".join(f'<div class="row">{bar(n, v, top, n == "Outros")}</div>' for n, v in known) + "".join(
        f'<div class="row">{bar(labels[UNCATEGORIZED], v, top, True)}</div>' for v in waiting)


def drill(items: list[Item], labels: dict[str, str]) -> str:
    """Grupo → categoria → estabelecimento."""
    out, groups = [], by_group(items)
    top = max([g[1] for g in groups] + [0])
    for group, total, inside in groups:
        inner = []
        for category, subtotal, purchases in grouped(inside, lambda i: i.category):
            shops = grouped(purchases, lambda i: i.merchant)
            rows = "".join(f'<div class="row">{bar(n, v, shops[0][1])}</div>' for n, v, _ in shops[:15])
            if len(shops) > 15:
                rows += f'<p class="sub">e mais {len(shops) - 15}, somando {money(sum(v for _, v, _ in shops[15:]))}</p>'
            inner.append(rows if category == UNCATEGORIZED else
                         f'<details><summary class="row">{bar(labels[category], subtotal, total)}</summary><div class="in">{rows}</div></details>')
        out.append(f'<details><summary class="row">{bar(labels[group], total, top, group == UNCATEGORIZED)}</summary><div class="in">{"".join(inner)}</div></details>')
    return "".join(out)


def goal_html(rows: list[dict]) -> str:
    out = []
    for g in sorted(rows, key=lambda r: -r["percent"]):
        icon, text = LEVEL[g["level"]]
        left = f"faltam {money(g['left'])}" if g["left"] >= 0 else f"{money(-g['left'])} acima"
        out.append(f'<div class="goal"><div><span><span class="badge {g["level"]}">{icon}</span>{escape(g["label"])} '
                   f'<span class="sub">{text}</span></span><span class="v">{g["percent"]}%</span></div>'
                   f'<div class="meter"><i class="{g["level"]}" style="width:{max(0, min(100, g["percent"]))}%"></i></div>'
                   f'<p class="sub">{money(g["spent"])} de {money(g["goal"])} · {left}</p></div>')
    return "".join(out)


def accounts_html(store: Store) -> str:
    """Até que dia cada conta tem dados: sem isso, um total baixo pode ser só arquivo que não chegou."""
    out = []
    for a in goals.accounts(store):
        level, icon, text = STATE[a["state"]]
        if a["state"] == "late":
            text += f" há {a['days_behind']} dias"
        elif a["state"] == "missing":
            text += " de " + ", ".join(f"{date.fromisoformat(g['start']):%d/%m} a {date.fromisoformat(g['end']):%d/%m}" for g in a["missing_bills"])
        out.append(f'<tr><td><span class="badge {level}">{icon}</span>{SOURCE[a["source"]]} de {escape(person(a["member"]))}<br>'
                   f'<span class="sub">{text}</span></td><td class="v">até {date.fromisoformat(a["until"]):%d/%m}</td></tr>')
    return "".join(out)


def build(store: Store, month: str, still: bool = False) -> str:
    report, labels = Report(store), store.taxonomy.labels
    monthly = report.items("monthly")
    totals: dict[str, int] = defaultdict(int)
    for i in monthly:
        totals[i.day.strftime("%Y-%m")] += i.amount
    items = [i for i in monthly if i.day.strftime("%Y-%m") == month]
    first = date.fromisoformat(month + "-01")
    names = [add_months(first, -n).strftime("%Y-%m") for n in range(5, -1, -1)]
    while len(names) > 1 and names[0] not in totals:
        names.pop(0)
    covered = {m: goals.is_covered(store, m) for m in names}
    before = [totals[m] for m in names[:-1] if m in totals][-3:]
    out_of_account = sum(i.amount for i in report.items("cash", month) if not i.forecast)
    waiting = sum(i.amount for i in items if i.category == UNCATEGORIZED)
    tiles = [("Saiu da conta no mês", money(out_of_account)), ("Falta classificar", money(waiting))]
    if before:
        tiles.insert(0, (f"Média {'dos ' + str(len(before)) + ' meses anteriores' if len(before) > 1 else 'do mês anterior'}", money(sum(before) // len(before))))
    people, rows = grouped(items, lambda i: i.member), goals.progress(store, month)
    peak = max([totals[m] for m in names] + [1])
    columns = "".join(
        f'<div class="{"now" if m == month else ""}" title="{month_name(m)}: {money(totals[m])}">{short(max(0, totals[m]))}'
        f'<i style="height:{max(2, round(120 * max(0, totals[m]) / peak))}px"></i><u>{MONTHS[int(m[5:]) - 1][:3]}{"" if covered[m] else "*"}</u></div>'
        for m in names)
    biggest = "".join(
        f'<tr><td class="sub">{i.day:%d/%m}</td><td>{escape(i.merchant)}<br><span class="sub">{escape(labels[i.category])} · {escape(person(i.member))}</span></td>'
        f'<td class="v">{money(i.amount)}</td></tr>' for i in sorted(items, key=lambda i: (-i.amount, i.day, i.entry))[:8] if i.amount > 0)
    accounts = accounts_html(store)
    where = (f'<section><h2>Para onde foi o dinheiro</h2><p class="sub only-file">Toque num grupo para abrir.</p>'
             f'<div class="rows">{summary(items, labels) if still else drill(items, labels)}</div></section>')
    parts = [
        f'<div class="wide"><h1>Gastos da família</h1><p class="sub">{month_name(month).capitalize()}</p></div>',
        f'<section class="wide"><h2>Compras do mês</h2><p class="hero">{money(sum(i.amount for i in items))}</p>'
        f'<div class="tiles">{"".join(f"<div><span class=sub>{t}</span><b>{v}</b></div>" for t, v in tiles)}</div></section>',
        f'<section><h2>Metas</h2><div class="rows">{goal_html(rows)}</div></section>' if rows else "",
        where,
        f'<section><h2>Por pessoa</h2><p class="sub">De quem é a compra, o cartão ou a conta</p><div class="rows">'
        f'{"".join(f"<div class=row>{bar(person(m), v, people[0][1])}</div>" for m, v, _ in people)}</div></section>' if len(people) > 1 else "",
        f'<section><h2>Mês a mês</h2><p class="sub">Compras, em reais</p><div class="cols">{columns}</div>'
        f'{"" if all(covered.values()) else "<p class=sub style=margin-top:10px>* mês sem todos os extratos e faturas: o total pode ser maior.</p>"}</section>',
        f'<section><h2>Maiores gastos</h2><table>{biggest}</table></section>' if biggest and not still else "",
        f'<section><h2>Contas</h2><p class="sub">Até que dia há dados de cada uma</p><table>{accounts}</table></section>' if accounts else "",
        f'<p class="sub wide" style="margin-top:{0 if still else 16}px">Cada compra conta no dia em que foi feita e, do parcelado, só a parcela do mês. '
        f'Renda não aparece.</p>',
    ]
    if still:  # duas colunas de altura parecida: metas e meses de um lado, grupos e pessoas do outro
        title, hero, goal, spent, people_part, months_part, _, accounts_part, foot = parts
        parts = [title, hero, f'<div class="side">{goal}{months_part}</div>', f'<div class="side">{spent}{people_part}{accounts_part}</div>', foot]
    script = "script-src 'unsafe-inline';" if still else ""
    measure = "<script>document.title=Math.ceil(document.querySelector('main').getBoundingClientRect().height)</script>" if still else ""
    return ('<!DOCTYPE html><html lang="pt-BR"' + (' class="still"' if still else "") + '><head><meta charset="utf-8">'
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; {script}\">"
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>Gastos da família</title><style>{CSS}</style></head>'
            f'<body><main>{"".join(parts)}</main>{measure}</body></html>')


def browser() -> str | None:
    chosen = os.environ.get("EXPENSES_BROWSER")
    return shutil.which(chosen) if chosen is not None else next((p for b in BROWSERS if (p := shutil.which(b))), None)


def photograph(page: str, target: Path) -> bool:
    """PNG do painel. Falhar aqui não impede a entrega do HTML."""
    program = browser()
    if not program:
        return False
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        source = Path(tmp) / "page.html"
        source.write_text(page, encoding="utf-8")
        base = [program, "--headless=new", "--disable-gpu", "--no-first-run", "--hide-scrollbars", f"--user-data-dir={tmp}/profile"]
        try:
            dom = subprocess.run([*base, f"--window-size={WIDTH},1000", "--dump-dom", source.as_uri()],
                                 capture_output=True, text=True, timeout=TIMEOUT, check=True).stdout
            height = re.search(r"<title>(\d{2,5})</title>", dom)
            if not height:
                return False
            subprocess.run([*base, f"--window-size={WIDTH},{min(int(height.group(1)), 4000)}", "--force-device-scale-factor=2",
                            f"--screenshot={target}", source.as_uri()], capture_output=True, timeout=TIMEOUT, check=True)
        except (OSError, subprocess.SubprocessError):
            return False
    return target.is_file() and target.stat().st_size > 0


def create(store: Store, month: str) -> dict:
    folder = store.folder / "reports"
    folder.mkdir(mode=0o700, exist_ok=True)
    for old in folder.glob("gastos-*"):
        if old.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
            old.unlink(missing_ok=True)
    page, image = folder / f"gastos-{month}.html", folder / f"gastos-{month}.png"
    image.unlink(missing_ok=True)
    page.write_text(build(store, month), encoding="utf-8")
    page.chmod(0o600)
    if not photograph(build(store, month, still=True), image):
        return {"month": month, "file": str(page), "image": None}
    image.chmod(0o600)
    return {"month": month, "file": str(page), "image": str(image)}
