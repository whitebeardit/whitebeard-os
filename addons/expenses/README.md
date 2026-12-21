# Expenses add-on (in development)

Personal spending from the documents you send to the bot: statements, card bills, receipts and invoices, classified and
shown in a dashboard with drill-down. It can't be installed yet: only the OFX reader exists.

`ofx_reader.py` reads Nubank's OFX exports (checking account statement and credit card bill), types each entry and
checks that the bill adds up. When `problems` is not empty, the file must not be stored.

```sh
python3 addons/expenses/ofx_reader.py statement.ofx          # counts and totals only
python3 addons/expenses/ofx_reader.py statement.ofx --json   # every entry
```

Never commit a real statement, not even an anonymized one: tests use invented data only.
