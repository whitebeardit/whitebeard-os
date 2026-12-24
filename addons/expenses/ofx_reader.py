#!/usr/bin/env python3
"""ofx_reader.py — lê o OFX do Nubank (extrato da conta e fatura do cartão) para o add-on expenses.

Devolve um Statement com os lançamentos já tipados e a lista `problems`: quem grava deve recusar o arquivo quando ela
não estiver vazia. O arquivo é dado não confiável: nada do texto dele é interpretado como instrução.

O que o formato do Nubank tem de particular:
- a compra internacional e o IOF dela repetem o FITID, e as parcelas de uma compra repetem o FITID de uma fatura para
  outra. Por isso a chave é FITID + tipo (+ número da parcela). A descrição fica fora: o texto do IOF varia;
- o estorno repete o FITID da compra que ele devolve;
- o pagamento da fatura tem o mesmo FITID no extrato e na fatura (é o que liga os dois arquivos);
- o que se paga antes do fechamento abate a própria fatura. O arquivo não distingue esse pagamento do da fatura
  anterior; o leitor deduz pelo total e marca `prepayment`;
- o que ficou da fatura anterior ora vem como lançamento ("Valor pendente do mês anterior"), ora só dentro do total. No
  segundo caso o leitor aponta `total_mismatch`, e quem grava confere com a fatura anterior, que este arquivo não tem;
- a parcela é lançada no início da fatura. A data da compra é estimada pelo começo do FITID, que parece ser o instante
  de criação. Isso não é documentado: use só como estimativa.

Uso: ofx_reader.py ARQUIVO [--json]   (sem --json mostra só contagens e totais). Só biblioteca padrão.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from itertools import combinations
from pathlib import Path

MAX_BYTES = 5 * 1024 * 1024
MAX_PAYMENTS = 12  # limite de pagamentos para procurar quais abateram a fatura
NUBANK_FID = "260"
BRT = timezone(timedelta(hours=-3))
TOKEN = re.compile(r"<(/?)([A-Za-z0-9.]+)>([^<]*)")
FITID_TIME = re.compile(r"([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
INSTALLMENT = re.compile(r"\s*-\s*Parcela (\d{1,3})/(\d{1,3})$")
SECTIONS = {"FI", "BANKACCTFROM", "CCACCTFROM", "BANKTRANLIST", "STMTTRN", "LEDGERBAL"}


class OfxError(ValueError):
    """O arquivo não é um OFX que este leitor saiba ler."""


@dataclass
class Entry:
    key: str
    fitid: str
    kind: str  # purchase, installment, iof, iof_refund, refund, bill_payment, credit (cartão); bill_payment, debit, credit (conta)
    posted: date
    amount: Decimal  # negativo = saiu dinheiro
    description: str
    installment: int | None = None
    installments: int | None = None
    estimated_purchase_date: date | None = None
    prepayment: bool = False  # pagamento que abateu esta mesma fatura


@dataclass
class Statement:
    source: str  # bank | card
    bank_id: str
    account_id: str
    currency: str
    start: date
    end: date
    balance: Decimal | None
    balance_date: date | None
    entries: list[Entry] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def decode(raw: bytes) -> str:
    # o cabeçalho declara codificações diferentes no extrato e na fatura; o conteúdo decide
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def parse_amount(text: str) -> Decimal:
    if not re.fullmatch(r"[+-]?\d+([.,]\d+)?", text):
        raise OfxError(f"valor inválido: {text[:30]!r}")
    try:
        return Decimal(text.replace(",", "."))
    except InvalidOperation as e:
        raise OfxError(f"valor inválido: {text[:30]!r}") from e


def parse_date(text: str) -> date:
    try:
        return datetime.strptime(text[:8], "%Y%m%d").date()
    except ValueError as e:
        raise OfxError(f"data inválida: {text[:30]!r}") from e


def scan(text: str) -> tuple[dict[str, dict[str, str]], list[dict[str, str]], list[str]]:
    """Campos por seção, lançamentos e tipos de extrato. Aceita OFX 1.x sem a marca de fechamento dos campos."""
    data: dict[str, dict[str, str]] = {"": {}}
    rows: list[dict[str, str]] = []
    kinds: list[str] = []
    stack: list[str] = []
    row: dict[str, str] | None = None
    for closing, name, value in TOKEN.findall(text):
        name, value = name.upper(), html.unescape(value).strip()
        if closing:
            if name in stack:
                del stack[len(stack) - 1 - stack[::-1].index(name):]
            if name == "STMTTRN":
                if row is None:
                    raise OfxError("lançamento fechado sem ter sido aberto")
                rows.append(row)
                row = None
        elif name in SECTIONS:
            if name == "STMTTRN":
                if row is not None:
                    raise OfxError("lançamento sem fechamento")
                row = {}
            stack.append(name)
        elif name in ("STMTRS", "CCSTMTRS"):
            kinds.append("bank" if name == "STMTRS" else "card")
        elif row is not None:
            row.setdefault(name, value)
        else:
            data.setdefault(stack[-1] if stack else "", {}).setdefault(name, value)
    if row is not None:
        raise OfxError("arquivo cortado: o último lançamento não fecha")
    if "</OFX>" not in text.upper():
        raise OfxError("arquivo cortado: falta o fim do OFX")
    return data, rows, kinds


def kind_of(source: str, amount: Decimal, memo: str) -> str:
    if source == "bank":
        if amount < 0 and memo == "Pagamento de fatura":
            return "bill_payment"
        return "debit" if amount < 0 else "credit"
    if amount >= 0:
        if memo == "Pagamento recebido":
            return "bill_payment"
        if memo.startswith("IOF de volta"):
            return "iof_refund"
        return "refund" if memo.startswith("Estorno de ") else "credit"
    if memo.startswith("IOF de "):
        return "iof"
    return "installment" if INSTALLMENT.search(memo) else "purchase"


def estimate_purchase_date(fitid: str, posted: date, installment: int | None) -> date | None:
    m = FITID_TIME.fullmatch(fitid)
    if not m:
        return None
    created = datetime.fromtimestamp(int(m.group(1), 16), BRT).date()
    limit = 3 if installment is None else 31 * (installment + 1)
    return created if 0 <= (posted - created).days <= limit else None


def read_entry(row: dict[str, str], source: str, nubank: bool) -> Entry:
    missing = [k for k in ("FITID", "DTPOSTED", "TRNAMT") if not row.get(k)]
    if missing:
        raise OfxError(f"lançamento sem {', '.join(missing)}")
    fitid, memo = row["FITID"], row.get("MEMO") or row.get("NAME") or ""
    amount, posted = parse_amount(row["TRNAMT"]), parse_date(row["DTPOSTED"])
    kind = kind_of(source, amount, memo)
    entry = Entry(f"{fitid}:{kind}", fitid, kind, posted, amount, memo)
    if kind == "installment":
        m = INSTALLMENT.search(memo)
        entry.installment, entry.installments = int(m.group(1)), int(m.group(2))
        entry.description = memo[: m.start()]
        entry.key += f":{entry.installment}"
    if nubank and kind in ("purchase", "installment"):
        entry.estimated_purchase_date = estimate_purchase_date(fitid, posted, entry.installment)
    return entry


def find_prepayments(st: Statement, missing: Decimal) -> list[list[Entry]]:
    """Conjuntos de pagamentos que somam exatamente o que falta para chegar ao total da fatura."""
    paid = [e for e in st.entries if e.kind == "bill_payment"]
    if missing <= 0 or len(paid) > MAX_PAYMENTS:
        return []
    return [list(c) for n in range(1, len(paid) + 1) for c in combinations(paid, n) if sum(e.amount for e in c) == missing]


def check(st: Statement) -> list[str]:
    problems = []
    seen: set[str] = set()
    for e in st.entries:
        if e.key in seen:
            problems.append(f"duplicate_key: {e.key}")
        seen.add(e.key)
        if not st.start <= e.posted <= st.end:
            problems.append(f"date_out_of_period: {e.key}")
        if e.installment is not None and not 1 <= e.installment <= (e.installments or 0):
            problems.append(f"invalid_installment: {e.key}")
    if st.source == "card":
        # o total da fatura é a soma dos lançamentos sem o pagamento da fatura anterior, menos o que foi pago antes do
        # fechamento; o extrato não traz saldo inicial, então lá não há o que somar
        total = sum((e.amount for e in st.entries if e.kind != "bill_payment"), Decimal(0))
        if st.balance is None:
            problems.append("missing_total")
        elif total != st.balance:
            found = find_prepayments(st, st.balance - total)
            if len(found) == 1:
                for e in found[0]:
                    e.prepayment = True
            elif found:
                problems.append(f"ambiguous_prepayment: {len(found)} combinations")
            else:
                problems.append(f"total_mismatch: entries {total}, file {st.balance}")
    return problems


def parse(raw: bytes) -> Statement:
    if len(raw) > MAX_BYTES:
        raise OfxError("arquivo grande demais para um extrato")
    text = decode(raw)
    if "<OFX>" not in text.upper():
        raise OfxError("não é um arquivo OFX")
    data, rows, kinds = scan(text)
    if len(kinds) != 1:
        raise OfxError(f"esperava um extrato no arquivo, encontrei {len(kinds)}")
    source = kinds[0]
    account = data.get("BANKACCTFROM" if source == "bank" else "CCACCTFROM", {})
    period, balance = data.get("BANKTRANLIST", {}), data.get("LEDGERBAL", {})
    if not account.get("ACCTID") or not period.get("DTSTART") or not period.get("DTEND"):
        raise OfxError("arquivo sem conta ou sem período")
    bank_id = data.get("FI", {}).get("FID") or account.get("BANKID", "")
    nubank = bank_id.lstrip("0") == NUBANK_FID
    st = Statement(
        source=source, bank_id=bank_id, account_id=account["ACCTID"], currency=data[""].get("CURDEF", ""),
        start=parse_date(period["DTSTART"]), end=parse_date(period["DTEND"]),
        balance=parse_amount(balance["BALAMT"]) if balance.get("BALAMT") else None,
        balance_date=parse_date(balance["DTASOF"]) if balance.get("DTASOF") else None,
        entries=[read_entry(r, source, nubank) for r in rows])
    st.problems = check(st)
    return st


def read(path: str | Path) -> Statement:
    with open(path, "rb") as f:
        return parse(f.read(MAX_BYTES + 1))


def summary(st: Statement) -> dict:
    kinds: dict[str, list] = {}
    for e in st.entries:
        k = kinds.setdefault(e.kind, [0, Decimal(0)])
        k[0] += 1
        k[1] += e.amount
    return {"source": st.source, "start": st.start, "end": st.end, "balance": st.balance, "entries": len(st.entries),
            "kinds": {k: {"count": n, "total": t} for k, (n, t) in sorted(kinds.items())}, "problems": st.problems}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--json", action="store_true", help="mostra todos os lançamentos")
    args = ap.parse_args()
    try:
        st = read(args.file)
    except (OfxError, OSError) as e:
        print(f"[expenses] {e}", file=sys.stderr)
        return 2
    print(json.dumps(asdict(st) if args.json else summary(st), ensure_ascii=False, indent=2, default=str))
    return 1 if st.problems else 0


if __name__ == "__main__":
    sys.exit(main())
