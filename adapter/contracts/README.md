# adapter/contracts

Every non-obvious line in `fields.toml` has a `# NEDEN:` comment with its reason.

| File | Read by | What |
|---|---|---|
| `fields.toml` | Rust normalizer, `adapter/contract.py`, profiling, UI | field types, rate units, category maps, rule severities |
| `normalization_cases.csv` | `cargo test` (`tests/vectors.rs`), `tests/test_rust_vectors.py`, `tests/test_contract.py` | input → expected output vectors |

## `normalization_cases.csv` convention

Header: `field_type,unit_or_map,input,expected,expected_rule` (RFC 4180 quoting, UTF-8, LF).

- **Independent.** Every `expected` value is derived from the rules, never copied from the
  output of the generator or the normalizer (plan §10.1b). A new normalization rule needs at least one
  new row here.
- `field_type`: one of the contract types (`date`, `rate`, `money`, `enum`, `bool`, `int`,
  `id`, `text`).
- `unit_or_map`: `percent` / `fraction` for `rate`; the map name under `[enums]` / `[bools]`
  for `enum` / `bool`; empty otherwise.
- `expected`: the normalized value.
  - date → ISO `YYYY-MM-DD`; bool → `true` / `false`; enum → canonical value
    (`UNKNOWN` for an unknown code, plan §3.3).
  - rate and money are compared **as Decimal values**, not as strings (`1` = `1.0000000000`).
    Money is written with scale 2 (`98940.00`).
  - empty when the row raises an ERROR (no value is written) — except enum `UNKNOWN`.
- `expected_rule`: the **single most severe** rule the value triggers, empty if none.
  Priority: ERROR > WARNING > conversion FIX (`N002`, `N004`, `N005`, `N006`, `N008`,
  `N010`) > trim FIX (`N001`). So `" K "` → `N008` (trim is implied), `" 785.08 "` → `N001`.
  - A conversion FIX is recorded **whenever the trimmed input differs from the output form**:
    `20240115` → `N002`, `2024-01-15` → none; `K` → `N008`, `PAID` → none;
    `E` → `N010`, `true` → none. Every unitless value in a percent column is `N006`
    (even `0` and `100`), unless `0 < x < 1`, which is `N013` WARNING (value still /100,
    never re-guessed as percent points).
  - Padding money to two decimals (`98940` → `98940.00`) is not a rule.
- Vectors test **value normalization only**, independent of a concrete field. An empty
  input means NULL with no rule; whether the field is required (`V001`) is a field-level
  check tested elsewhere. Range rules use the type default: money negative → `V005`,
  rate negative → `V018`. Field-specific bounds (`V006`, `V017`, `V019`, …) come from
  `min` / `max` in `fields.toml`.
- An unknown yes/no value is `N009` with an empty `expected` (a boolean column cannot
  store `UNKNOWN`; the ERROR rejects the snapshot anyway).
- Category keys are matched after NFKC → trim → **default Unicode upper** (not Turkish
  locale): `aktif` → `AKTIF`, so a map lists both `AKTIF` and `AKTİF`.

## Common changes

| Request | One-line edit |
|---|---|
| "`Ödendi` → PAID" | add `"ÖDENDİ", "ÖDENDI"` (both I spellings!) to `PAID` in `[enums.installment_status]` and flip the four `ÖDENDİ`-family vector rows (one is NFD-decomposed) from `UNKNOWN,N009` to `PAID,N008` |
| "zero-installment loan is an error" | `V011 = "ERROR"` (863 real COMMERCIAL loans would be rejected) |
| "`2024/01/15` format" | `date_formats` + Rust date branch + vector rows (the `N003` rows flip) |
