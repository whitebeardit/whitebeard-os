"""store.py — banco local (SQLite) do add-on expenses: importa os arquivos, classifica e guarda as regras da pessoa.

Os arquivos recebidos são a fonte: ficam copiados em `documents/` e os lançamentos são derivados deles. Desfazer uma
importação é marcar o arquivo como desfeito e refazer a conta. As regras e as escolhas da pessoa ficam em tabelas
próprias e sobrevivem a isso. Valores em centavos; negativo = saiu dinheiro. Só biblioteca padrão.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import ofx_reader

HERE = Path(__file__).resolve().parent
SCHEMA_VERSION = 1
OWNER = "owner"
UNCATEGORIZED = "uncategorized"
SCHEMA = """
CREATE TABLE accounts (id INTEGER PRIMARY KEY, source TEXT NOT NULL, bank_id TEXT NOT NULL, number TEXT NOT NULL,
  member TEXT NOT NULL DEFAULT 'owner', UNIQUE (source, bank_id, number));
CREATE TABLE documents (id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, name TEXT NOT NULL, due TEXT,
  imported_at TEXT NOT NULL, position INTEGER NOT NULL, undone INTEGER NOT NULL DEFAULT 0);
CREATE TABLE statements (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts,
  document_id INTEGER NOT NULL REFERENCES documents, start TEXT NOT NULL, end TEXT NOT NULL, balance INTEGER,
  due TEXT, due_estimated INTEGER NOT NULL DEFAULT 0);
CREATE TABLE entries (id TEXT PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts,
  statement_id INTEGER NOT NULL REFERENCES statements ON DELETE CASCADE, position INTEGER NOT NULL, fitid TEXT NOT NULL,
  kind TEXT NOT NULL, posted TEXT NOT NULL, purchased TEXT, amount INTEGER NOT NULL, description TEXT NOT NULL,
  merchant TEXT NOT NULL, method TEXT NOT NULL, installment INTEGER, installments INTEGER,
  prepayment INTEGER NOT NULL DEFAULT 0, category TEXT NOT NULL DEFAULT 'uncategorized', member TEXT NOT NULL DEFAULT 'owner',
  decided_by TEXT NOT NULL DEFAULT '', taxonomy_version INTEGER NOT NULL DEFAULT 0);
CREATE INDEX entries_fitid ON entries (fitid);
CREATE TABLE rules (id INTEGER PRIMARY KEY, pattern TEXT NOT NULL, category TEXT NOT NULL, member TEXT, method TEXT,
  direction TEXT, created_at TEXT NOT NULL);
CREATE TABLE overrides (entry_id TEXT PRIMARY KEY, category TEXT NOT NULL, member TEXT, created_at TEXT NOT NULL);
"""
# tabelas novas, sem mudar as que já existem: o banco antigo ganha as tabelas e continua na mesma versão
NEW_TABLES = (
    "CREATE TABLE IF NOT EXISTS goals (category TEXT PRIMARY KEY, amount INTEGER NOT NULL, created_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS receipts (id INTEGER PRIMARY KEY AUTOINCREMENT, amount INTEGER NOT NULL, day TEXT NOT NULL, time TEXT,"
    " payee TEXT NOT NULL, method TEXT NOT NULL, member TEXT NOT NULL, transaction_id TEXT, installments INTEGER, note TEXT,"
    " entry_id TEXT, created_at TEXT NOT NULL)",
    # regra que o assistente criou sozinho, sem a pessoa confirmar: perde para as regras dela e some com um "não"
    "CREATE TABLE IF NOT EXISTS suggestions (rule_id INTEGER PRIMARY KEY REFERENCES rules ON DELETE CASCADE, created_at TEXT NOT NULL)",
)
CARD_METHODS = ("credit_card", "debit_card")  # onde o nome é de loja, não de pessoa
METHODS = ("credit_card", "debit_card", "pix", "transfer", "boleto", "cash", "other")
BANK_TEXT = (
    (re.compile(r"Transferência (?:enviada|recebida) pelo Pix - (.+)", re.I), "pix"),
    (re.compile(r"Transferência (?:enviada|recebida) - (.+)", re.I), "transfer"),
    (re.compile(r"Pagamento de boleto efetuado - (.+)", re.I), "boleto"),
    (re.compile(r"Compra no débito(?: via NuPay)? - (.+)", re.I), "debit_card"),
)
# " - CPF/CNPJ - banco ..." e " (Transferência enviada)" depois do nome
AFTER_NAME = re.compile(r"\s+-\s+(?:[•*\d][•*\d.\-/]{8,}).*$|\s+\((?:Transferência|Pix)[^)]*\)$", re.I)
REFUND_OF = re.compile(r'Estorno de "(.+?)"')
ROUNDING = 2  # centavos que o total da fatura pode variar em relação à soma dos lançamentos
FILE_DUE = re.compile(r"(\d{4}-\d{2}-\d{2})\.ofx$", re.I)


class StoreError(ValueError):
    """O pedido não pode ser atendido; nada foi gravado."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def money(value: int) -> str:
    whole, part = divmod(abs(value), 100)
    return f"{'-' if value < 0 else ''}R$ {whole:,}".replace(",", ".") + f",{part:02d}"


def cents(value: Decimal) -> int:
    scaled = value * 100
    if scaled != scaled.to_integral_value():
        raise StoreError(f"valor com fração de centavo: {value}")
    return int(scaled)


def normalize(text: str) -> str:
    """Minúsculas, sem acento, com o `*` dos intermediadores de pagamento virando espaço."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^\w&.]+", " ", text).split())


def member_key(name: str | None) -> str | None:
    """"Maria Eduarda" e "maria_eduarda" são a mesma pessoa: senão a fatura dela não explica o dinheiro enviado a ela."""
    if name is None:
        return None
    key = re.sub(r"\W+", "_", normalize(name)).strip("_")
    if not key:
        raise StoreError("nome de pessoa inválido")
    return key


def matches(pattern: str, text: str) -> bool:
    """Palavras inteiras em qualquer ponto do texto; `*` no fim aceita a continuação da palavra."""
    prefix = pattern.endswith("*")
    body = re.escape(normalize(pattern.rstrip("*")))
    return re.search(rf"(?<!\w){body}" + ("" if prefix else r"(?!\w)"), text) is not None


def split_bank_text(description: str) -> tuple[str, str]:
    for pattern, method in BANK_TEXT:
        if m := pattern.match(description):
            return AFTER_NAME.sub("", m.group(1)).strip(), method
    return description, "other"


def entry_id(source: str, bank_id: str, number: str, key: str) -> str:
    return hashlib.sha256("|".join((source, bank_id, number, key)).encode()).hexdigest()[:12]


def data_dir() -> Path:
    base = os.environ.get("JARVIS_DATA")
    if not base:
        raise StoreError("defina JARVIS_DATA ou informe a pasta com --data")
    return Path(base).expanduser() / "expenses"


class Taxonomy:
    def __init__(self) -> None:
        raw = json.loads((HERE / "taxonomy.json").read_text(encoding="utf-8"))
        self.version: int = raw["version"]
        self.labels = {UNCATEGORIZED: raw["groups"][UNCATEGORIZED]["label"]}
        for group, node in raw["groups"].items():
            self.labels[group] = node["label"]
            self.labels.update({f"{group}.{c}": label for c, label in node["categories"].items()})
        self.keywords: list[tuple[str, str]] = [
            (p, item["category"]) for item in json.loads((HERE / "keywords.json").read_text(encoding="utf-8"))
            for p in item["patterns"]]

    def require(self, category: str) -> str:
        if category not in self.labels or "." not in category:
            raise StoreError(f"categoria desconhecida: {category}")
        return category


class Store:
    def __init__(self, folder: Path | str) -> None:
        self.folder = Path(folder)
        self.documents = self.folder / "documents"
        self.documents.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.folder.chmod(0o700)
        path = self.folder / "expenses.db"
        path.touch(mode=0o600)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.taxonomy = Taxonomy()
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            self.db.executescript(f"BEGIN; {SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;")
        elif version != SCHEMA_VERSION:
            raise StoreError(f"banco na versão {version}, este código lê a {SCHEMA_VERSION}")
        for table in NEW_TABLES:
            self.db.execute(table)

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.db.close()

    def transaction(self) -> "Transaction":
        return Transaction(self.db)

    # --- arquivos -------------------------------------------------------------------------------------------------

    def import_file(self, path: str | Path, due: date | None = None, member: str | None = None) -> dict:
        path, member = Path(path), member_key(member)
        with open(path, "rb") as f:
            raw = f.read(ofx_reader.MAX_BYTES + 1)
        st = ofx_reader.parse(raw)
        if st.problems:
            self.check_carry_over(st)
        if st.currency not in ("", "BRL"):
            raise StoreError(f"moeda não suportada: {st.currency}")
        if due is None and st.source == "card" and (m := FILE_DUE.search(path.name)):
            try:
                guess = date.fromisoformat(m.group(1))
            except ValueError:
                guess = None
            due = guess if guess and 0 <= (guess - st.end).days <= 20 else None
        if due and due < st.end:
            raise StoreError("o vencimento não pode ser antes do fechamento da fatura")
        sha = hashlib.sha256(raw).hexdigest()
        known = self.db.execute("SELECT id, undone FROM documents WHERE sha256 = ?", (sha,)).fetchone()
        if known and not known["undone"]:
            return {"document": known["id"], "status": "already_imported", "added": 0, "removed": 0}
        before = {r[0] for r in self.db.execute("SELECT id FROM entries")}
        copy = self.documents / f"{sha}.ofx"
        fresh = not copy.exists()
        if fresh:
            with open(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(raw)
        try:
            with self.transaction():
                position = self.db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM documents").fetchone()[0]
                if known:
                    doc = known["id"]
                    self.db.execute("UPDATE documents SET undone = 0, position = ?, due = COALESCE(?, due), imported_at = ? WHERE id = ?",
                                    (position, due and due.isoformat(), now(), doc))
                else:
                    doc = self.db.execute("INSERT INTO documents (sha256, name, due, imported_at, position) VALUES (?, ?, ?, ?, ?)",
                                          (sha, path.name, due and due.isoformat(), now(), position)).lastrowid
                account = self.insert_statement(st, doc, due)
                if member:
                    self.db.execute("UPDATE accounts SET member = ? WHERE id = ?", (member, account))
                receipts.place(self)
                self.reclassify()
        except BaseException:
            if fresh:
                copy.unlink(missing_ok=True)
            raise
        after = {r[0] for r in self.db.execute("SELECT id FROM entries")}
        return {"document": doc, "status": "imported", "source": st.source, "start": st.start.isoformat(), "end": st.end.isoformat(),
                "added": len(after - before), "removed": len(before - after)}

    def check_carry_over(self, st: ofx_reader.Statement) -> None:
        """Recusa o arquivo com problema, a não ser que a diferença do total seja exatamente o que ficou da fatura anterior
        (o banco pode somar isso no total sem criar um lançamento) ou centavos de arredondamento."""
        refused = "arquivo recusado: " + "; ".join(st.problems)
        if [p.split(":")[0] for p in st.problems] != ["total_mismatch"]:
            raise StoreError(refused)
        missing = cents(st.balance - sum(e.amount for e in st.entries if e.kind != "bill_payment"))
        if abs(missing) <= ROUNDING:
            return
        previous = self.db.execute(
            "SELECT s.balance FROM statements s JOIN accounts a ON a.id = s.account_id"
            " WHERE a.source = ? AND a.bank_id = ? AND a.number = ? AND s.end = ?",
            (st.source, st.bank_id, st.account_id, st.start.isoformat())).fetchone()
        if not previous:
            raise StoreError(f"{refused}. A diferença pode ser o que ficou da fatura anterior: importe primeiro a fatura deste "
                             f"cartão que fechou em {st.start:%d/%m/%Y} e depois tente esta de novo")
        left = (previous["balance"] or 0) + sum(cents(e.amount) for e in st.entries if e.kind == "bill_payment")
        if left >= 0 or abs(left - missing) > ROUNDING:
            raise StoreError(refused)

    def insert_statement(self, st: ofx_reader.Statement, doc: int, due: date | None) -> int:
        ident = (st.source, st.bank_id, st.account_id)
        self.db.execute("INSERT OR IGNORE INTO accounts (source, bank_id, number) VALUES (?, ?, ?)", ident)
        account = self.db.execute("SELECT id FROM accounts WHERE source = ? AND bank_id = ? AND number = ?", ident).fetchone()[0]
        if st.source == "card":
            # a mesma fatura de novo (estava aberta e fechou): a última importada vale
            self.db.execute("DELETE FROM statements WHERE account_id = ? AND start = ?", (account, st.start.isoformat()))
            overlap = self.db.execute("SELECT 1 FROM statements WHERE account_id = ? AND start < ? AND end > ?",
                                      (account, st.end.isoformat(), st.start.isoformat())).fetchone()
            if overlap:
                raise StoreError("o período cruza o de outra fatura já importada")
        due_day = (due or st.end + timedelta(days=7)).isoformat() if st.source == "card" else None
        statement = self.db.execute(
            "INSERT INTO statements (account_id, document_id, start, end, balance, due, due_estimated) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (account, doc, st.start.isoformat(), st.end.isoformat(), None if st.balance is None else cents(st.balance),
             due_day, int(st.source == "card" and due is None))).lastrowid
        for position, e in enumerate(st.entries):
            id_, posted, amount = entry_id(*ident, e.key), e.posted.isoformat(), cents(e.amount)
            old = self.db.execute("SELECT posted, amount FROM entries WHERE id = ?", (id_,)).fetchone()
            if old:
                if st.source == "bank" and tuple(old) == (posted, amount):
                    continue  # extratos com períodos que se cruzam
                raise StoreError(f"o lançamento {id_} já existe com outros dados ou em outra fatura")
            description = "".join(c for c in e.description if c.isprintable())
            merchant, method = split_bank_text(description) if st.source == "bank" else (description, "credit_card")
            if e.kind == "refund" and (m := REFUND_OF.match(description)):
                merchant = m.group(1)
            self.db.execute(
                "INSERT INTO entries (id, account_id, statement_id, position, fitid, kind, posted, purchased, amount, description,"
                " merchant, method, installment, installments, prepayment) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (id_, account, statement, position, e.fitid, e.kind, posted,
                 e.estimated_purchase_date and e.estimated_purchase_date.isoformat(), amount, description, merchant, method,
                 e.installment, e.installments, int(e.prepayment)))
        return account

    def undo_import(self, document: int) -> dict:
        row = self.db.execute("SELECT undone FROM documents WHERE id = ?", (document,)).fetchone()
        if not row or row["undone"]:
            raise StoreError(f"não há importação ativa com o número {document}")
        before = self.db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        with self.transaction():
            self.db.execute("UPDATE documents SET undone = 1 WHERE id = ?", (document,))
            self.db.execute("DELETE FROM statements")
            for d in self.db.execute("SELECT id, sha256, due FROM documents WHERE undone = 0 ORDER BY position").fetchall():
                st = ofx_reader.read(self.documents / f"{d['sha256']}.ofx")
                self.insert_statement(st, d["id"], date.fromisoformat(d["due"]) if d["due"] else None)
            receipts.place(self)
            self.reclassify()
        return {"document": document, "status": "undone",
                "removed": before - self.db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]}

    # --- classificação --------------------------------------------------------------------------------------------

    def add_rule(self, pattern: str, category: str, member: str | None = None, method: str | None = None,
                 direction: str | None = None, suggested: bool = False) -> dict:
        """`suggested`: regra criada sem a pessoa confirmar. Só entra se pegar algum lançamento sem categoria e não mudar
        nenhum que já tinha; uma regra da pessoa com o mesmo texto a apaga."""
        pattern = normalize(pattern.rstrip("*")) + ("*" if pattern.endswith("*") else "")
        if len(pattern.rstrip("*")) < 3:
            raise StoreError("texto curto demais para uma regra")
        if method not in (None, *METHODS) or direction not in (None, "in", "out"):
            raise StoreError("forma de pagamento ou sentido desconhecido")
        self.taxonomy.require(category)
        member = member_key(member)
        with self.transaction():
            guessed = "id IN (SELECT rule_id FROM suggestions)"
            if suggested:
                if self.db.execute(f"SELECT 1 FROM rules WHERE pattern = ? AND NOT {guessed}", (pattern,)).fetchone():
                    raise StoreError("a pessoa já tem uma regra com esse texto")
                before = dict(self.db.execute("SELECT id, category FROM entries WHERE category != ?", (UNCATEGORIZED,)).fetchall())
            else:
                self.db.execute(f"DELETE FROM rules WHERE pattern = ? AND {guessed}", (pattern,))
            self.db.execute("DELETE FROM rules WHERE pattern = ? AND method IS ? AND direction IS ?", (pattern, method, direction))
            rule = self.db.execute("INSERT INTO rules (pattern, category, member, method, direction, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                                   (pattern, category, member, method, direction, now())).lastrowid
            if suggested:
                self.db.execute("INSERT INTO suggestions VALUES (?, ?)", (rule, now()))
            self.reclassify()
            n = self.db.execute("SELECT COUNT(*) FROM entries WHERE decided_by = ?", (f"rule:{rule}",)).fetchone()[0]
            if suggested:
                if not n:
                    raise StoreError("nenhum lançamento sem categoria tem esse texto no nome")
                after = dict(self.db.execute("SELECT id, category FROM entries").fetchall())
                if any(after.get(k) != v for k, v in before.items()):
                    raise StoreError("esse texto pega lançamentos que já têm categoria: mostre à pessoa e use add_rule se ela confirmar")
        return {"rule": rule, "entries": n}

    def suggestions(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT r.id AS rule, r.pattern, r.category, r.method, COUNT(e.id) AS entries, COALESCE(-SUM(e.amount), 0) AS total"
            " FROM suggestions s JOIN rules r ON r.id = s.rule_id LEFT JOIN entries e ON e.decided_by = 'rule:' || r.id"
            " GROUP BY r.id ORDER BY total DESC, r.id")
        return [dict(r) for r in rows]

    def reject_suggestion(self, rule: int) -> None:
        with self.transaction():
            if not self.db.execute("DELETE FROM rules WHERE id = ? AND id IN (SELECT rule_id FROM suggestions)", (rule,)).rowcount:
                raise StoreError(f"não há sugestão com o número {rule}")
            self.reclassify()

    def same_name(self, id_: str) -> dict | None:
        """Os outros lançamentos com o mesmo nome, forma de pagamento e sentido, que a pessoa ainda não classificou um a um."""
        e = self.db.execute("SELECT merchant, method, amount, kind FROM entries WHERE id = ?", (id_,)).fetchone()
        pattern = normalize(e["merchant"])
        if len(pattern) < 3:
            return None
        out = e["amount"] < 0 or e["kind"] == "refund"
        n, total = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM entries WHERE merchant = ? AND method = ? AND id != ?"
            " AND (amount < 0 OR kind = 'refund') = ? AND id NOT IN (SELECT entry_id FROM overrides)",
            (e["merchant"], e["method"], id_, out)).fetchone()
        return {"name": e["merchant"], "pattern": pattern, "method": e["method"], "direction": "out" if out else "in",
                "entries": n, "total": abs(total)} if n else None

    def remove_rule(self, rule: int) -> None:
        with self.transaction():
            if not self.db.execute("DELETE FROM rules WHERE id = ?", (rule,)).rowcount:
                raise StoreError(f"não há regra com o número {rule}")
            self.reclassify()

    def classify_entry(self, id_: str, category: str, member: str | None = None) -> None:
        self.taxonomy.require(category)
        member = member_key(member)
        if not self.db.execute("SELECT 1 FROM entries WHERE id = ?", (id_,)).fetchone():
            raise StoreError(f"não há lançamento {id_}")
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO overrides VALUES (?, ?, ?, ?)", (id_, category, member, now()))
            self.reclassify()

    def decide(self, e: sqlite3.Row, rules: list[sqlite3.Row]) -> tuple[str, str | None, str]:
        """(categoria, membro, quem decidiu), da escolha da pessoa até as palavras-chave do add-on."""
        if e["override_category"]:
            return e["override_category"], e["override_member"], "override"
        if e["kind"] == "bill_payment":
            return "non_spending.card_bill_payment", None, "kind:bill_payment"
        if e["kind"] in ("iof", "iof_refund"):
            return "financial.iof", None, f"kind:{e['kind']}"
        text = normalize(e["merchant"])
        direction = "out" if e["amount"] < 0 or e["kind"] == "refund" else "in"
        for r in rules:
            if r["method"] in (None, e["method"]) and r["direction"] in (None, direction) and matches(r["pattern"], text):
                return r["category"], r["member"], f"rule:{r['id']}"
        if e["source"] == "bank":
            if matches("resgate", text):
                return "non_spending.investment_out", None, "keyword:resgate"
            if matches("aplicacao", text):
                return "non_spending.investment_in", None, "keyword:aplicacao"
        if direction == "out":  # dinheiro que entra não é gasto: sem regra da pessoa, vira pergunta
            for pattern, category in self.taxonomy.keywords:
                if matches(pattern, text):
                    return category, None, f"keyword:{pattern}"
        return UNCATEGORIZED, None, ""

    def reclassify(self) -> None:
        # a regra mais específica (texto maior) ganha; no empate, a mais nova
        guessed = {r[0] for r in self.db.execute("SELECT rule_id FROM suggestions")}  # as do assistente vêm depois das da pessoa
        rules = sorted(self.db.execute("SELECT * FROM rules"),
                       key=lambda r: (r["id"] in guessed, -len(r["pattern"]), -(bool(r["method"]) + bool(r["direction"])), -r["id"]))
        rows = self.db.execute(
            "SELECT e.*, a.source, a.member AS account_member, o.category AS override_category, o.member AS override_member"
            " FROM entries e JOIN accounts a ON a.id = e.account_id LEFT JOIN overrides o ON o.entry_id = e.id").fetchall()
        decided = {e["id"]: self.decide(e, rules) for e in rows}
        # o estorno segue a compra que ele devolve, inclusive quando ela foi classificada à mão
        bought = {(e["account_id"], e["fitid"]): e["id"] for e in rows if e["kind"] in ("purchase", "installment")}
        for e in rows:
            origin = bought.get((e["account_id"], e["fitid"]))
            if e["kind"] == "refund" and origin and not e["override_category"]:
                decided[e["id"]] = (*decided[origin][:2], f"refund_of:{origin}")
        self.db.executemany(
            "UPDATE entries SET category = ?, member = ?, decided_by = ?, taxonomy_version = ? WHERE id = ?",
            [(c, m or e["account_member"], by, self.taxonomy.version, e["id"]) for e in rows for c, m, by in [decided[e["id"]]]])

    def pending(self) -> list[dict]:
        """O que falta classificar, junto por nome, do maior valor para o menor."""
        rows = self.db.execute(
            "SELECT merchant, method, CASE WHEN amount < 0 THEN 'out' ELSE 'in' END AS direction, COUNT(*) AS entries,"
            " SUM(amount) AS total, MIN(posted) AS first, MAX(posted) AS last, MIN(id) AS example FROM entries"
            " WHERE category = 'uncategorized' GROUP BY merchant, method, direction ORDER BY ABS(SUM(amount)) DESC, merchant")
        return [dict(r) for r in rows]


class Transaction:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def __enter__(self) -> None:
        self.db.execute("BEGIN IMMEDIATE")

    def __exit__(self, kind: object, *exc: object) -> None:
        self.db.execute("ROLLBACK" if kind else "COMMIT")


import receipts  # noqa: E402  (receipts usa este módulo)
