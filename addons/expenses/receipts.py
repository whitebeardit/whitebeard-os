"""receipts.py — comprovantes do add-on expenses (Pix, boleto, cartão, dinheiro), sem contar a mesma compra duas vezes.

Quem lê a imagem é o modelo; aqui chegam só os campos. O comprovante guardado na tabela `receipts` é a fonte. A cada
mudança, `place` refaz a ligação: se a compra está num extrato ou numa fatura, o comprovante só aponta para ela; se não
está, vira um lançamento provisório, que some quando o arquivo com a compra chegar.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from ofx_reader import BRT, FITID_TIME
from store import METHODS, OWNER, Store, StoreError, entry_id, member_key, normalize, now

SOURCE = "receipt"
SAME_MOMENT = 120  # segundos entre a hora do comprovante e a do lançamento no Nubank
CARD_DAYS = 5  # a compra no cartão pode ser lançada alguns dias depois
BANK_DAYS = 3
CARD_BILL = re.compile(r"\b(pagamento de )?fatura\b.*\bcartao\b")


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"\w+", normalize(text)) if len(w) >= 4}


def moment(day: str, time: str | None) -> float | None:
    return datetime.fromisoformat(f"{day}T{time}").replace(tzinfo=BRT).timestamp() if time else None


def score(r, e) -> int | None:
    """Quanto o lançamento `e` parece ser o do comprovante `r` (maior é melhor); None quando não é."""
    if r["transaction_id"] and r["transaction_id"] == e["fitid"].lower():
        return 1000
    card = r["method"] == "credit_card"
    if r["method"] == "cash" or card != (e["source"] == "card") or e["kind"] not in ("purchase", "installment", "debit"):
        return None
    if -e["amount"] != r["amount"] and not (r["installments"] and abs(-e["amount"] - r["amount"]) <= r["installments"]):
        return None
    if (e["installment"] or 1) != 1 or (e["installments"] or 1) != (r["installments"] or 1):
        return None
    if not card and e["account_member"] != r["member"]:
        return None
    named, at = bool(words(r["payee"]) & words(e["merchant"])), moment(r["day"], r["time"])
    made = FITID_TIME.fullmatch(e["fitid"])
    if at and made and abs(int(made.group(1), 16) - at) <= SAME_MOMENT:
        return 900 + named
    days = abs((date.fromisoformat(e["purchased"] or e["posted"]) - date.fromisoformat(r["day"])).days)
    if card:
        return 100 * named + 50 * (e["account_member"] == r["member"]) + 10 - days if days <= CARD_DAYS else None
    # no banco o nome vem inteiro: sem ele, valor igual em dia próximo é coincidência
    return 100 - days if named and days <= (0 if at and made else BANK_DAYS) else None


def place(store: Store) -> None:
    """Liga cada comprovante ao lançamento dele e recria os provisórios. Roda dentro da transação de quem chama."""
    db = store.db
    db.execute("DELETE FROM statements WHERE account_id IN (SELECT id FROM accounts WHERE source = ?)", (SOURCE,))
    rows = db.execute("SELECT * FROM receipts ORDER BY id").fetchall()
    if not rows:
        return
    amounts = {r["amount"] for r in rows}
    entries = [e for e in db.execute(
        "SELECT e.*, a.source, a.member AS account_member FROM entries e JOIN accounts a ON a.id = e.account_id WHERE e.amount < 0"
        " ORDER BY e.posted, e.position") if e["installments"] or -e["amount"] in amounts]
    pairs = sorted(((s, r["id"], e["id"]) for r in rows for e in entries if (s := score(r, e)) is not None),
                   key=lambda p: (-p[0], p[1], p[2]))
    found: dict[int, str] = {}
    for _, receipt, entry in pairs:
        if receipt not in found and entry not in found.values():
            found[receipt] = entry
    for r in rows:
        own = entry_id(SOURCE, "", "", str(r["id"]))
        if r["id"] in found:
            # a escolha feita no provisório vale para o lançamento de verdade, se ele ainda não tem uma
            db.execute("INSERT OR IGNORE INTO overrides SELECT ?, category, member, created_at FROM overrides WHERE entry_id = ?",
                       (found[r["id"]], own))
        else:
            insert_provisional(store, r, own)
        db.execute("UPDATE receipts SET entry_id = ? WHERE id = ?", (found.get(r["id"], own), r["id"]))


def insert_provisional(store: Store, r, own: str) -> None:
    db = store.db
    db.execute("INSERT OR IGNORE INTO documents (sha256, name, imported_at, position, undone) VALUES ('receipts', 'comprovantes', ?, 0, 1)", (now(),))
    db.execute("INSERT OR IGNORE INTO accounts (source, bank_id, number, member) VALUES (?, '', ?, ?)", (SOURCE, r["member"], r["member"]))
    account = db.execute("SELECT id FROM accounts WHERE source = ? AND number = ?", (SOURCE, r["member"])).fetchone()[0]
    statement = db.execute(
        "INSERT INTO statements (account_id, document_id, start, end) VALUES (?, (SELECT id FROM documents WHERE sha256 = 'receipts'), ?, ?)",
        (account, r["day"], r["day"])).lastrowid
    kind = "installment" if r["installments"] else "purchase" if r["method"] == "credit_card" else "debit"
    db.execute(
        "INSERT INTO entries (id, account_id, statement_id, position, fitid, kind, posted, purchased, amount, description, merchant,"
        " method, installment, installments) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (own, account, statement, f"receipt-{r['id']}", kind, r["day"], r["day"], -r["amount"], r["payee"], r["payee"],
         r["method"], 1 if r["installments"] else None, r["installments"]))


def refresh(store: Store) -> None:
    place(store)
    store.reclassify()


def known_members(store: Store) -> set[str]:
    return {OWNER} | {r[0] for r in store.db.execute(
        "SELECT member FROM accounts UNION SELECT member FROM rules WHERE member IS NOT NULL"
        " UNION SELECT member FROM overrides WHERE member IS NOT NULL")}


def is_expected(store: Store, r) -> bool:
    """O extrato da pessoa já cobre o dia do pagamento; se ele não está lá, saiu de outra conta ou foi lido errado."""
    return r["method"] not in ("cash", "credit_card") and bool(store.db.execute(
        "SELECT 1 FROM statements s JOIN accounts a ON a.id = s.account_id JOIN documents d ON d.id = s.document_id"
        " WHERE a.source = 'bank' AND a.member = ? AND s.start <= ? AND s.end >= ? AND substr(d.imported_at, 1, 10) > ?",
        (r["member"], r["day"], r["day"], r["day"])).fetchone())


def add(store: Store, amount: int, day: str, payee: str, method: str, member: str, time: str | None = None,
        transaction_id: str | None = None, installments: int | None = None, note: str | None = None,
        scheduled: bool = False, today: date | None = None) -> dict:
    payee = " ".join("".join(c for c in payee if c.isprintable()).split())[:120]
    if not payee or amount <= 0:
        raise StoreError("o comprovante precisa de nome e de valor maior que zero")
    if method not in METHODS:
        raise StoreError(f"forma de pagamento desconhecida: {method}")
    if CARD_BILL.search(normalize(payee)):
        raise StoreError("pagamento de fatura de cartão não é gasto: as compras da fatura já contam")
    try:
        when = date.fromisoformat(day)
        if time:
            time = datetime.strptime(time, "%H:%M:%S" if time.count(":") == 2 else "%H:%M").strftime("%H:%M:%S")
    except ValueError as e:
        raise StoreError("data ou hora inválida: use AAAA-MM-DD e HH:MM:SS") from e
    if not scheduled and when > (today or date.today()) + timedelta(days=1):
        raise StoreError("a data do comprovante está no futuro")
    if installments is not None and (method != "credit_card" or not 2 <= installments <= 48):
        raise StoreError("parcelas: de 2 a 48, só no cartão de crédito")
    member = member_key(member)
    if member not in (known := known_members(store)):
        raise StoreError(f"não conheço {member}; as pessoas são: {', '.join(sorted(known))}")
    transaction_id = (transaction_id or "").strip().lower() or None
    if installments:
        amount = round(amount / installments)
    same = store.db.execute(
        "SELECT * FROM receipts WHERE (transaction_id IS NOT NULL AND transaction_id = ?) OR (amount = ? AND day = ? AND time IS ?"
        " AND member = ? AND payee = ? AND (transaction_id IS NULL OR ? IS NULL))",
        (transaction_id, amount, day, time, member, payee, transaction_id)).fetchone()
    if same:
        return {"status": "already_added", "receipt": same["id"], "entry": same["entry_id"]}
    with store.transaction():
        receipt = store.db.execute(
            "INSERT INTO receipts (amount, day, time, payee, method, member, transaction_id, installments, note, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (amount, day, time, payee, method, member, transaction_id, installments, (note or "").strip()[:300] or None, now())).lastrowid
        refresh(store)
        r = store.db.execute("SELECT * FROM receipts WHERE id = ?", (receipt,)).fetchone()
        matched = r["entry_id"] != entry_id(SOURCE, "", "", str(receipt))
        if scheduled and not matched:
            # agendar não é pagar: o gasto só existe quando o banco confirmar
            store.db.execute("DELETE FROM receipts WHERE id = ?", (receipt,))
            refresh(store)
            return {"status": "scheduled", "stored": False}
    return {"status": "matched" if matched else "added", "receipt": receipt, "entry": r["entry_id"],
            **({"not_in_statement": True} if not matched and is_expected(store, r) else {})}


def remove(store: Store, receipt: int) -> None:
    with store.transaction():
        if not store.db.execute("DELETE FROM receipts WHERE id = ?", (receipt,)).rowcount:
            raise StoreError(f"não há comprovante com o número {receipt}")
        store.db.execute("DELETE FROM overrides WHERE entry_id = ?", (entry_id(SOURCE, "", "", str(receipt)),))
        refresh(store)
