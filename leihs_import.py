#!/usr/bin/env python3
"""
leihs_import.py — create or update Leihs inventory models from a CSV file.

Targets the Leihs 4 inventory REST API (https://<host>/inventory/api-docs/).
Python 3.8+, standard library only.

Typical use:
    python3 leihs_import.py models.csv --pool "Rathaus Bad Godesberg" \
        --user you@example.org

    python3 leihs_import.py models.csv --pool <pool-uuid> --token <API-token>

See README.md for the CSV format.
"""

import argparse
import csv
import getpass
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid as uuidlib
from http.cookiejar import CookieJar

DEFAULT_URL = "https://leihbar.godesberg.love"
TOKEN_CACHE = os.path.expanduser("~/.config/leihbar-tools/tokens.json")
PAGE_SIZE = 200
TOKEN_DESCRIPTION = "leihbar-tools leihs_import.py"

# ---------------------------------------------------------------------------
# CSV column mapping: canonical name -> accepted header aliases
# ---------------------------------------------------------------------------
COLUMN_ALIASES = {
    "id": ["id", "model_id", "uuid"],
    "product": ["product", "name", "produkt", "modell", "product_name"],
    "version": ["version", "versionierung"],
    "description": ["description", "beschreibung", "desc"],
    "manufacturer": ["manufacturer", "hersteller"],
    "technical_detail": ["technical_detail", "technische_details", "technik"],
    "hand_over_note": ["hand_over_note", "uebergabe_hinweis", "übergabe_hinweis"],
    "internal_description": ["internal_description", "interne_beschreibung"],
    "is_package": ["is_package", "ist_paket", "package", "paket"],
    "categories": ["categories", "kategorien", "category", "kategorie"],
    "properties": ["properties", "eigenschaften", "felder", "fields"],
    "entitlements": ["entitlements", "entitlements_gruppen"],
}
ALIASES_TO_CANONICAL = {}
for canon, aliases in COLUMN_ALIASES.items():
    for a in aliases:
        ALIASES_TO_CANONICAL[a] = canon

TRUE_WORDS = {"1", "true", "yes", "ja", "wahr", "x"}
FALSE_WORDS = {"0", "false", "no", "nein", "falsch", ""}


def norm_key(s):
    """Normalize a header/cell for lookups: lowercase, strip, unify umlauts."""
    s = (s or "").strip().lower()
    s = s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


class LeihsError(Exception):
    pass


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------
class LeihsClient:
    def __init__(self, base_url, timeout=60):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.token = None
        self.cookie_jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )

    def _request(self, method, path, body=None, json_body=None, form=None,
                 headers=None, send_token=True):
        url = self.base_url + path
        data = None
        hdrs = {"Accept": "application/json", "User-Agent": "leihbar-tools/1.0"}
        if headers:
            hdrs.update(headers)
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        elif form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        if self.token and send_token:
            hdrs["Authorization"] = "Token " + self.token
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
                status = resp.getcode()
        except urllib.error.HTTPError as e:
            raw = e.read()
            status = e.code
        except urllib.error.URLError as e:
            raise LeihsError("Cannot reach %s: %s" % (url, e.reason))
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            parsed = raw.decode("utf-8", "replace")
        return status, parsed

    # -- authentication ------------------------------------------------------
    def login_and_create_token(self, user, password):
        """Session sign-in, then create an API token (30 days validity)."""
        # 1. fetch sign-in page to obtain the anti-csrf cookie
        status, _ = self._request("GET", "/inventory/sign-in", send_token=False)
        csrf = None
        for cookie in self.cookie_jar:
            if cookie.name == "leihs-anti-csrf-token":
                csrf = cookie.value
        if not csrf:
            raise LeihsError(
                "No anti-csrf cookie from %s/inventory/sign-in (HTTP %s). "
                "Is this a Leihs 4 inventory service?" % (self.base_url, status))
        # 2. sign in
        status, body = self._request(
            "POST", "/inventory/sign-in",
            form={"user": user, "password": password},
            headers={"x-csrf-token": csrf}, send_token=False)
        session = any(c.name == "leihs-user-session" for c in self.cookie_jar)
        if not session:
            msg = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            raise LeihsError("Sign-in failed (HTTP %s): %s" % (status, msg[:200]))
        # 3. create API token
        status, body = self._request(
            "POST", "/inventory/token/",
            json_body={"description": TOKEN_DESCRIPTION,
                       "scopes": {"read": True, "write": True,
                                  "admin_read": True, "admin_write": True}},
            headers={"x-csrf-token": csrf}, send_token=False)
        if status != 200 or not isinstance(body, dict) or "token" not in body:
            raise LeihsError("Token creation failed (HTTP %s): %s" % (status, body))
        self.token = body["token"]
        return self.token

    # -- API calls -----------------------------------------------------------
    def get(self, path):
        status, body = self._request("GET", path)
        if status != 200:
            raise LeihsError("GET %s -> HTTP %s: %s" % (path, status, body))
        return body

    def post(self, path, payload):
        status, body = self._request("POST", path, json_body=payload)
        if status != 200:
            raise LeihsError("POST %s -> HTTP %s: %s" % (path, status, body))
        return body

    def put(self, path, payload):
        status, body = self._request("PUT", path, json_body=payload)
        if status != 200:
            raise LeihsError("PUT %s -> HTTP %s: %s" % (path, status, body))
        return body

    def get_pools(self):
        prof = self.get("/inventory/profile/")
        return prof.get("available_inventory_pools") or []


# ---------------------------------------------------------------------------
# Token cache
# ---------------------------------------------------------------------------
def cache_path_token(url, user):
    return "%s|%s" % (url.rstrip("/"), user)


def load_token_cache():
    try:
        with open(TOKEN_CACHE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_token_cache(cache):
    os.makedirs(os.path.dirname(TOKEN_CACHE), exist_ok=True)
    tmp = TOKEN_CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cache, f, indent=1)
    os.replace(tmp, TOKEN_CACHE)
    os.chmod(TOKEN_CACHE, 0o600)


# ---------------------------------------------------------------------------
# Reference data per pool
# ---------------------------------------------------------------------------
def flatten_categories(node, out):
    for child in node.get("children") or []:
        name = child.get("name")
        cid = child.get("category_id") or child.get("id")
        if name and cid:
            out.setdefault(norm_key(name), []).append((name, cid))
        flatten_categories(child, out)
    return out


class PoolContext:
    def __init__(self, client, pool_id):
        self.client = client
        self.pool_id = pool_id
        self.categories = flatten_categories(
            client.get("/inventory/%s/category-tree/" % pool_id), {})
        self.entitlement_groups = {}
        for g in client.get("/inventory/%s/entitlement-groups/" % pool_id) or []:
            self.entitlement_groups.setdefault(norm_key(g.get("name")), []).append(
                (g.get("name"), g.get("id")))
        self.models = {}   # (product, version) -> model summary
        self.models_by_id = {}
        page = 1
        while True:
            data = client.get("/inventory/%s/models/?page=%d&size=%d"
                              % (pool_id, page, PAGE_SIZE))
            rows = data.get("data") or []
            for m in rows:
                key = (norm_key(m.get("product")), norm_key(m.get("version")))
                self.models[key] = m
                self.models_by_id[m.get("id")] = m
            pag = data.get("pagination") or {}
            if page >= pag.get("total_pages", 1) or not rows:
                break
            page += 1

    def resolve_category(self, name):
        hits = self.categories.get(norm_key(name)) or []
        if not hits:
            raise LeihsError("unknown category '%s'" % name)
        if len(hits) > 1:
            sys.stderr.write(
                "  warning: category '%s' exists %d times, using first (%s)\n"
                % (name, len(hits), hits[0][1]))
        return hits[0][1]

    def resolve_entitlement_group(self, name):
        hits = self.entitlement_groups.get(norm_key(name)) or []
        if not hits:
            raise LeihsError("unknown entitlement group '%s'" % name)
        return hits[0][1]


# ---------------------------------------------------------------------------
# CSV row -> model payload
# ---------------------------------------------------------------------------
def parse_bool(value):
    v = (value or "").strip().lower()
    if v in TRUE_WORDS:
        return True
    if v in FALSE_WORDS:
        return False
    raise LeihsError("cannot read is_package value '%s' (use yes/no)" % value)


def split_list(value):
    return [p.strip() for p in re.split(r"[;|\n]+", value or "") if p.strip()]


def parse_properties(value):
    props = []
    for part in split_list(value):
        if "=" not in part:
            raise LeihsError("property '%s' is not key=value" % part)
        k, v = part.split("=", 1)
        props.append({"key": k.strip(), "value": v.strip()})
    return props


def parse_entitlements(value):
    ents = []
    for part in split_list(value):
        m = re.match(r"^(.+?)\s*[=:]\s*(\d+)$", part)
        if not m:
            raise LeihsError("entitlement '%s' is not GroupName=quantity" % part)
        ents.append({"group": m.group(1).strip(), "quantity": int(m.group(2))})
    return ents


def row_to_fields(row):
    """Map normalized CSV row to canonical fields; empty cells are dropped."""
    fields = {}
    for raw_key, value in row.items():
        canon = ALIASES_TO_CANONICAL.get(norm_key(raw_key))
        if canon is None:
            if (value or "").strip():
                sys.stderr.write("  warning: ignoring unknown column '%s'\n" % raw_key)
            continue
        value = (value or "").strip()
        if value == "":
            continue  # empty cell = do not touch
        fields[canon] = value
    return fields


def build_payload(fields, ctx, existing=None):
    """Build the JSON body. existing = current model dict (update) or None (create)."""
    if existing:
        body = {
            "id": existing["id"],
            "product": existing.get("product"),
            "version": existing.get("version"),
            "is_package": bool(existing.get("is_package")),
            "description": existing.get("description"),
            "manufacturer": existing.get("manufacturer"),
            "technical_detail": existing.get("technical_detail"),
            "hand_over_note": existing.get("hand_over_note"),
            "internal_description": existing.get("internal_description"),
            "cover_image_id": existing.get("cover_image_id"),
            "categories": [{"id": c["id"]} for c in existing.get("categories") or []],
            "properties": [{"key": p["key"], "value": p["value"], "id": p.get("id")}
                           for p in existing.get("properties") or []],
            "entitlements": [{"group_id": e["group_id"], "quantity": e["quantity"]}
                             for e in existing.get("entitlements") or []],
            "accessories": [{"id": a["id"]} for a in existing.get("accessories") or []],
            "compatibles": [{"id": c["id"]} for c in existing.get("compatibles") or []],
        }
    else:
        body = {"id": None, "product": None, "version": "", "is_package": False,
                "categories": [], "properties": [], "entitlements": []}

    if "product" in fields:
        body["product"] = fields["product"]
    if "version" in fields:
        body["version"] = fields["version"]
    for col in ("description", "manufacturer", "technical_detail",
                "hand_over_note", "internal_description"):
        if col in fields:
            body[col] = fields[col]
    if "is_package" in fields:
        body["is_package"] = parse_bool(fields["is_package"])
    if "categories" in fields:
        body["categories"] = [{"id": ctx.resolve_category(c)}
                              for c in split_list(fields["categories"])]
    if "properties" in fields:
        body["properties"] = parse_properties(fields["properties"])
    if "entitlements" in fields:
        body["entitlements"] = [
            {"group_id": ctx.resolve_entitlement_group(e["group"]),
             "quantity": e["quantity"]}
            for e in parse_entitlements(fields["entitlements"])]
    return body


SIMPLE_FIELDS = ("product", "version", "description", "manufacturer",
                 "technical_detail", "hand_over_note",
                 "internal_description", "is_package")


def payload_changed(body, existing):
    for f in SIMPLE_FIELDS:
        old = existing.get(f)
        new = body.get(f)
        if f == "is_package":
            if bool(old) != bool(new):
                return True
            continue
        if f == "version":
            old, new = old or "", new or ""
        if (old or None) != (new or None):
            return True
    def cat_ids(model):
        return sorted(c["id"] for c in model.get("categories") or [])
    if cat_ids(body) != cat_ids(existing):
        return True
    def props(model):
        return sorted((p["key"], p["value"]) for p in model.get("properties") or [])
    if props(body) != props(existing):
        return True
    def ents(model):
        return sorted((e.get("group_id"), e.get("quantity"))
                      for e in model.get("entitlements") or [])
    if ents(body) != ents(existing):
        return True
    return False


# ---------------------------------------------------------------------------
# Main import
# ---------------------------------------------------------------------------
def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        text = f.read()
    first_line = text.splitlines()[0] if text.strip() else ""
    delim = ","
    best = 0
    for cand in (";", ",", "\t"):
        n = first_line.count(cand)
        if n > best:
            best, delim = n, cand
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    if not reader.fieldnames:
        raise LeihsError("CSV file is empty: %s" % path)
    rows = []
    for i, row in enumerate(reader, start=2):  # line numbers incl. header
        rows.append((i, row))
    return rows, delim


def import_models(args):
    client = LeihsClient(args.url)

    # --- authenticate
    user = args.user or os.environ.get("LEIHS_USER")
    token = args.token or os.environ.get("LEIHS_TOKEN")
    if not token and user:
        cache = load_token_cache()
        key = cache_path_token(args.url, user)
        if not args.new_token and key in cache:
            token = cache[key]["token"]
    if not token:
        user = user or input("Leihs user (e-mail): ")
        password = os.environ.get("LEIHS_PASSWORD") or getpass.getpass("Password: ")
        sys.stdout.write("Signing in and creating an API token ...\n")
        token = client.login_and_create_token(user, password)
        cache = load_token_cache()
        cache[cache_path_token(args.url, user)] = {
            "token": token, "created": time.strftime("%Y-%m-%dT%H:%M:%S")}
        save_token_cache(cache)
        sys.stdout.write("Token cached in %s (valid ~30 days).\n" % TOKEN_CACHE)
    client.token = token

    # --- resolve pool
    pools = client.get_pools()
    if args.list_pools:
        for p in pools:
            print("%s  %s" % (p["id"], p.get("name")))
        return 0
    if not args.pool:
        if len(pools) == 1:
            args.pool = pools[0]["id"]
        else:
            raise LeihsError(
                "Multiple pools exist, pass --pool. Available:\n  " +
                "\n  ".join("%s  %s" % (p["id"], p.get("name")) for p in pools))
    pool_id = args.pool
    try:
        uuidlib.UUID(pool_id)
    except ValueError:
        hits = [p for p in pools if norm_key(p.get("name")) == norm_key(pool_id)]
        if not hits:
            hits = [p for p in pools if norm_key(pool_id) in norm_key(p.get("name") or "")]
        if len(hits) != 1:
            raise LeihsError("pool '%s' not found or ambiguous. Available:\n  " % args.pool +
                             "\n  ".join("%s  %s" % (p["id"], p.get("name")) for p in pools))
        pool_id = hits[0]["id"]
    sys.stdout.write("Pool: %s\n" % pool_id)

    ctx = PoolContext(client, pool_id)
    sys.stdout.write("Pool has %d models, %d categories.\n"
                     % (len(ctx.models), sum(len(v) for v in ctx.categories.values())))

    # --- process rows
    rows, delim = read_csv(args.csv)
    sys.stdout.write("CSV: %d rows, delimiter '%s'\n\n" % (len(rows), delim))
    created = updated = unchanged = failed = 0
    for line_no, raw_row in rows:
        fields = row_to_fields(raw_row)
        label = fields.get("product") or fields.get("id") or "(row %d)" % line_no
        if "product" not in fields and "id" not in fields:
            sys.stdout.write("line %d: SKIP - no product/name column value\n" % line_no)
            failed += 1
            continue
        try:
            # find existing model
            existing = None
            if "id" in fields:
                try:
                    existing = client.get("/inventory/%s/models/%s" % (pool_id, fields["id"]))
                except LeihsError:
                    existing = None
                if existing is None:
                    raise LeihsError("model id %s not found in pool" % fields["id"])
            else:
                key = (norm_key(fields.get("product", "")),
                       norm_key(fields.get("version", "")))
                summary = ctx.models.get(key)
                if summary:
                    existing = client.get("/inventory/%s/models/%s" % (pool_id, summary["id"]))
            body = build_payload(fields, ctx, existing)
            if "product" not in fields and existing is None:
                raise LeihsError("new model needs a product/name")
            if existing:
                if args.no_update:
                    sys.stdout.write("line %d: %s -> exists, --no-update, skipped\n"
                                     % (line_no, label))
                    unchanged += 1
                    continue
                if not payload_changed(body, existing):
                    sys.stdout.write("line %d: %s -> unchanged\n" % (line_no, label))
                    unchanged += 1
                    continue
                action = "updated"
                if args.dry_run:
                    sys.stdout.write("line %d: %s -> WOULD UPDATE %s\n"
                                     % (line_no, label, existing["id"]))
                else:
                    client.put("/inventory/%s/models/%s" % (pool_id, existing["id"]), body)
                    sys.stdout.write("line %d: %s -> updated %s\n"
                                     % (line_no, label, existing["id"]))
                updated += 1
            else:
                if args.no_create:
                    sys.stdout.write("line %d: %s -> new, --no-create, skipped\n"
                                     % (line_no, label))
                    unchanged += 1
                    continue
                if args.dry_run:
                    sys.stdout.write("line %d: %s -> WOULD CREATE\n" % (line_no, label))
                else:
                    res = client.post("/inventory/%s/models/" % pool_id, body)
                    ctx.models[(norm_key(body.get("product")), norm_key(body.get("version")))] = res
                    sys.stdout.write("line %d: %s -> created %s\n"
                                     % (line_no, label, res.get("id")))
                created += 1
        except LeihsError as e:
            sys.stdout.write("line %d: %s -> FAILED: %s\n" % (line_no, label, e))
            failed += 1

    print("\nSummary: %d created, %d updated, %d unchanged, %d failed."
          % (created, updated, unchanged, failed))
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser(
        description="Create or update Leihs models from a CSV file.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("csv", nargs="?", help="CSV file with model rows")
    ap.add_argument("--url", default=os.environ.get("LEIHS_URL", DEFAULT_URL),
                    help="Leihs base URL")
    ap.add_argument("--token", help="API token (else LEIHS_TOKEN, else login flow)")
    ap.add_argument("--user", help="login e-mail (else LEIHS_USER / prompt)")
    ap.add_argument("--new-token", action="store_true",
                    help="force a fresh login + token even if cached")
    ap.add_argument("--pool", help="pool name or UUID")
    ap.add_argument("--list-pools", action="store_true", help="list pools and exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="show what would happen, change nothing")
    ap.add_argument("--no-create", action="store_true", help="only update existing models")
    ap.add_argument("--no-update", action="store_true", help="only create new models")
    args = ap.parse_args()

    if not args.list_pools and not args.csv:
        ap.error("CSV file is required (or use --list-pools)")
    if args.list_pools:
        args.csv = None
    try:
        sys.exit(import_models(args))
    except LeihsError as e:
        sys.stderr.write("ERROR: %s\n" % e)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
