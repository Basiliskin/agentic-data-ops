# Redaction Rules replace personal data inside free-text columns before load

ADR-0022 protects a column as a whole: `drop` loses it, `hash` keeps it joinable but unreadable. A free-text column (a support note, a comment, an order message) is worth loading as text, and the personal data in it is a few words: an email address, a card number, a phone number. So a `pii:` entry can also be `{redact: [rule names]}`: each named Redaction Rule finds its matches in the value and replaces only them, before dlt loads the row.

```yaml
# adops.yaml
pii_rules:
  order_ref:
    pattern: 'ORD-\d{6}'
    replace: {style: mask, keep: 2}
    match: ["see ORD-123456"]
    no_match: ["ORD-12"]

# pipelines/shop.yaml, on a Sync table
    pii:
      notes: {redact: [email, card, order_ref]}
      orders__items.note: {redact: [email]}   # a MongoDB Child-table column
```

**A rule.** A Redaction Rule is a regular expression (`pattern`), a Replacement Style (`replace`), an optional Validator and optional `match` / `no_match` examples. The Replacement Styles are `token` (the default; writes `<rule name>`), `hash` (the salted HMAC of the matched text, keyed by the PII Salt of ADR-0022), `mask` (every character but the last `keep` becomes `char`, `*` by default) and `fixed` (writes `text`). A Validator, `luhn` or `iban`, is a checksum a match must pass to be replaced; a match that fails it is left as it is, so `4111 1111 1111 1112` stays readable when the `card` rule runs.

**Built-in Rules and the library.** adops ships `email`, `phone`, `card` (Luhn), `ip` and `iban` (IBAN checksum). A Project's `pii_rules:` adds its own; an entry with a Built-in Rule's name replaces it, and `adops validate` warns that it does. `redact:` lists rules from that merged library and runs them in the listed order, each on the previous rule's output. A value that is not text (a number, NULL, a MongoDB object or list) passes through unchanged, so a MongoDB object or list column is not searched; its text fields are named instead (`customer__note`, `orders__items.note`). Community Source tables take `redact:` from 0.13.0. A Community Source's nested object arrives as one JSON column (ADR-0024), which is not searched, and its fields cannot be named. Redaction is the same in every Environment: unlike `keep`, there is no raw-in-prod form.

**Checked before any run.** `adops validate` compiles each rule a Pipeline uses, checks every `match` example is matched (and passes the Validator) and no `no_match` example is, and names a `redact:` rule that is neither built in nor in `pii_rules:`. A run that hits an unknown rule name stops before any Step starts. A rule whose style is `hash` needs the PII Salt like a hashed column does.

**Any change reloads the table.** ADR-0022 reloads only when a treatment tightens, because loosening cannot put back what was removed. A redaction change has no such order: a new pattern may catch what the old one missed, or miss what it caught, and keeping old rows would leave a table redacted two ways. So each snapshot's saved treatments (`pii_json`) also hold the full definitions of the rules each redact column ran, and when they differ from the current ones in any way (a rule added, removed or reordered, or a used rule's pattern, style, Validator or examples edited) the run drops and reloads that table from the Source, the same reload ADR-0022 describes, with no accepted-change record. Changing a column from `hash` or `drop` to `redact` and back counts too. Editing only a rule's examples also reloads; that is the cost of comparing whole definitions instead of guessing which fields matter.

**Used rules enter the Step Fingerprint.** `pii_rules:` is not part of the Settings Marker, so editing a rule does not make every Step of every Pipeline a Changed Step. Instead each Sync Step's Step Fingerprint folds in the definitions of the rules its redact columns use. A deploy or a Branch run reruns exactly the Steps that use an edited rule; a Step that uses no rule keeps the fingerprint it had before this feature.

**A Rule Time Limit, not a trusted pattern.** A pattern like `(a|aa)+$` can take exponential time on a short value. Rules run through the third-party `regex` library, installed with adops, with a time limit of 0.1 s per rule per value. A value that hits the limit fails the Sync Step before anything is loaded, with an error naming the rule (`Redaction Rule order_ref ran past its time limit on one value`) and never the value, which may be the personal data being hidden. Validation runs each example under the same limit and reports a slow one as a timeout.

**What this does not do.** This lets redact columns' values be searched, by the rules the owner named only.

- Columns without a `pii:` entry are never redacted. They are only sampled for the Sampled PII Warning (ADR-0022): the first 1,000 rows per table are checked against the Built-in Rules and only counts are reported. That warning never changes a value and never fails a run.
- A rule finds only what its pattern describes. Names, addresses and free-form identifiers have no reliable pattern, so the Built-in Rules do not cover them.
- Rows the Source has deleted are lost by a reload, and backups are not scrubbed, exactly as in ADR-0022.
