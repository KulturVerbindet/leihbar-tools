# leihbar-tools

Tools for the Leihs instance at [leihbar.godesberg.love](https://leihbar.godesberg.love).

## leihs_import.py — create or update models from a CSV

`leihs_import.py` reads a CSV file and creates or updates inventory models
(„Modelle") in a Leihs pool. It talks to the Leihs 4 inventory REST API.
Requirements: Python 3.8+, standard library only.

### Quick start

```sh
# list the pools you have access to
python3 leihs_import.py --list-pools

# first run asks for your login, then creates and caches an API token
python3 leihs_import.py models.csv --pool "Rathaus Bad Godesberg" --dry-run
python3 leihs_import.py models.csv --pool "Rathaus Bad Godesberg"
```

You can also skip the login flow by passing a token directly
(Admin UI → your profile → API tokens, or via `--user`/`--password` once):

```sh
export LEIHS_TOKEN=***        # or: --token ***
python3 leihs_import.py models.csv --pool <pool-uuid>
```

Environment variables: `LEIHS_URL` (default
`https://leihbar.godesberg.love`), `LEIHS_USER`, `LEIHS_PASSWORD`,
`LEIHS_TOKEN`. The created token is cached in
`~/.config/leihbar-tools/tokens.json` and is valid for 30 days.
Use `--new-token` to force a fresh one.

### How create vs. update is decided

A row updates an existing model when a model with the same **product +
version** already exists in the pool (or when the row has an `id` column
with the model UUID). Otherwise a new model is created.

Update semantics: the script reads the current model, applies the CSV
columns on top, and writes the result back (PUT). An **empty cell means
"do not touch"** — the existing value is kept. Categories, properties and
entitlements are replaced as a whole when their column has a value.
Rows that would not change anything are reported as `unchanged` and not
written.

### CSV format

The file must be UTF-8. `,` or `;` as delimiter (auto-detected). Column
headers are case-insensitive; German aliases are accepted. See
`models.example.csv`.

| Column (aliases)                | Meaning                                             |
|---------------------------------|-----------------------------------------------------|
| `product` (`name`, `modell`)    | Model name. Required for new models.                |
| `version`                       | Version string. Part of the match key.              |
| `id` (`model_id`)               | Model UUID to update a model whose name differs.    |
| `description` (`beschreibung`)  | Public description.                                 |
| `manufacturer` (`hersteller`)   | Manufacturer.                                       |
| `technical_detail` (`technik`)  | Technical details.                                  |
| `hand_over_note` (`übergabe_hinweis`) | Handover note for the lending desk.         |
| `internal_description` (`interne_beschreibung`) | Internal only.                        |
| `is_package` (`ist_paket`)      | `ja`/`nein`, `yes`/`no`, `true`/`false`. Default `nein`. |
| `categories` (`kategorien`)     | Category names separated by `;` or `\|`. Must exist in the pool. |
| `properties` (`eigenschaften`)  | Custom fields as `key=value;key2=value2` (or `\|`). |
| `entitlements`                  | `EntitlementGroup=quantity;...` (optional).         |

Notes:

- Categories are looked up by name (case-insensitive). Unknown names
  fail that row and are reported — create them first in the Admin UI.
- Images and attachments are **not** handled by this script; use the
  inventory UI for those.
- Leihs shows a model as `product + version`; the CSV `product` maps to
  the API field `product`.

### Options

```
--pool NAME|UUID    target pool (name match or UUID); required unless
                    the account sees exactly one pool
--list-pools        print accessible pools and exit
--dry-run           print planned actions, change nothing
--no-create         only update existing models
--no-update         only create new models
--url URL           other Leihs instance
--token / --user / --new-token    authentication, see above
```

Exit codes: `0` all rows OK, `1` at least one row failed, `2` setup error
(cannot login, pool not found, ...).

### Example run

```
$ python3 leihs_import.py models.csv --pool "Rathaus Bad Godesberg"
Pool: aa73bf02-24b4-4890-94e0-6ee2d258b211
Pool has 6 models, 42 categories.

line 2: Akkuschrauber 18V -> created 1d2c...
line 3: Beamer HD -> updated 9f0a...
line 4: Werkzeugkoffer Set -> unchanged
line 5: Faltzelt 3x3 -> FAILED: unknown category 'Aussenbereich'

Summary: 1 created, 1 updated, 1 unchanged, 1 failed.
```

### API background

The script uses the Leihs 4 inventory API
(`<base>/inventory/api-docs/`): `POST /inventory/<pool>/models/` to
create, `PUT /inventory/<pool>/models/<id>` to update. Authentication is
an API token (`Authorization: Token ...`); the script creates one for
you via sign-in + `POST /inventory/token/` and caches it.
