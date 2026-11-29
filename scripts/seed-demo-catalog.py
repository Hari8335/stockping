#!/usr/bin/env python3
"""Idempotent demo catalog seeder using the authenticated Catalog REST API.

Reads scripts/data/demo-catalog.json and ensures every model and variant exists for one merchant.
Safety and idempotency rules:
  * Variants are identified by deterministic SKU (unique per merchant). Only DEMO- SKUs are ever written.
  * A product is reused when it already holds this model's seed SKUs; otherwise an EMPTY product with the
    exact same name/brand/category is adopted (recovers a run interrupted after product creation);
    otherwise a new product is created. Products holding non-seed variants are never adopted or changed.
  * Existing products and variants are never PATCHed. Differences from the dataset are reported as drift.
  * Initial stock is applied only to variants created by the current run, immediately after creation.
    Existing variants' inventory is never changed. If an existing seed variant is at 0 while the dataset
    expects stock, it cannot be distinguished from a merchant selling down to 0 or from an interrupted run,
    so it is reported as REVIEW for manual resolution. Out-of-stock (quantity 0) seed variants never
    create stock events.
  * --dry-run performs only authenticated reads and prints the plan.

Credentials: --email (or STOCKPING_SEED_EMAIL) and STOCKPING_SEED_PASSWORD, or an interactive hidden
prompt. Nothing secret is accepted on the command line or printed. --merchant-id must match the login.
"""
import argparse
import getpass
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path

DEFAULT_DATASET = Path(__file__).resolve().parent / "data" / "demo-catalog.json"
SKU_PATTERN = re.compile(r"DEMO-[A-Z0-9]+(?:-[A-Z0-9]+)+")
STORAGE_VALUES = {"128GB", "256GB", "512GB", "1TB"}
REQUIRED_BRANDS = {"Samsung", "Apple", "Google", "Xiaomi", "OnePlus"}


class SeedError(Exception):
    pass


# ---------------------------------------------------------------- dataset
def load_dataset(path):
    data = json.loads(Path(path).read_text())
    errors = []
    if data.get("illustrative") != {"price": True, "quantity": True}:
        errors.append("dataset must flag price and quantity as illustrative")
    category = data.get("category")
    if not isinstance(category, str) or not category.strip():
        errors.append("dataset category is required")
    models, keys, skus = data.get("models") or [], set(), set()
    if not models:
        errors.append("dataset has no models")
    for model in models:
        key, name, brand = model.get("key"), model.get("name"), model.get("brand")
        label = f"model {key or name!r}"
        if not key or key in keys:
            errors.append(f"{label}: missing or duplicate key")
        keys.add(key)
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            errors.append(f"{label}: invalid name")
        if brand not in REQUIRED_BRANDS:
            errors.append(f"{label}: brand must be one of {sorted(REQUIRED_BRANDS)}")
        combos = set()
        for variant in model.get("variants") or []:
            sku = variant.get("sku", "")
            vlabel = f"{label} variant {sku!r}"
            if not SKU_PATTERN.fullmatch(sku) or len(sku) > 100 or not sku.startswith(f"DEMO-{key}-"):
                errors.append(f"{vlabel}: SKU must be DEMO-{key}-... (uppercase, hyphenated)")
            if sku in skus:
                errors.append(f"{vlabel}: duplicate SKU")
            skus.add(sku)
            if variant.get("storage") not in STORAGE_VALUES:
                errors.append(f"{vlabel}: storage must be one of {sorted(STORAGE_VALUES)}")
            for field in ("finish", "color"):
                value = variant.get(field)
                if not isinstance(value, str) or not value.strip() or len(value) > 100:
                    errors.append(f"{vlabel}: invalid {field}")
            if "ram" in variant and not re.fullmatch(r"\d{1,2}GB", str(variant["ram"])):
                errors.append(f"{vlabel}: invalid ram")
            combo = (variant.get("storage"), variant.get("color"))
            if combo in combos:
                errors.append(f"{vlabel}: storage+color must be unique within a model")
            combos.add(combo)
            quantity, price = variant.get("quantity"), variant.get("price")
            if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
                errors.append(f"{vlabel}: quantity must be a non-negative integer")
            if not isinstance(price, (int, float)) or isinstance(price, bool) or price < 0 or Decimal(str(price)).as_tuple().exponent < -2:
                errors.append(f"{vlabel}: price must be non-negative with at most 2 decimals")
        if not model.get("variants"):
            errors.append(f"{label}: no variants")
    present = {m.get("brand") for m in models}
    if present != REQUIRED_BRANDS:
        errors.append(f"dataset must cover exactly {sorted(REQUIRED_BRANDS)}")
    if errors:
        raise SeedError("invalid dataset:\n  - " + "\n  - ".join(errors))
    return data


def attributes(variant):
    result = {"storage": variant["storage"], "color": variant["color"], "finish": variant["finish"]}
    if "ram" in variant:
        result["ram"] = variant["ram"]
    return result


def summary(data):
    variants = [v for m in data["models"] for v in m["variants"]]
    levels = {"in_stock": sum(v["quantity"] >= 4 for v in variants), "low_stock": sum(1 <= v["quantity"] <= 3 for v in variants),
              "out_of_stock": sum(v["quantity"] == 0 for v in variants)}
    brands = {}
    for m in data["models"]:
        brands.setdefault(m["brand"], [0, 0])
        brands[m["brand"]][0] += 1
        brands[m["brand"]][1] += len(m["variants"])
    return len(data["models"]), len(variants), levels, brands


# ---------------------------------------------------------------- HTTP
def http(base, method, path, body=None, token=None, expected=(200,)):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method=method, headers=headers)
    try:
        response = urllib.request.urlopen(req, timeout=20)
    except urllib.error.HTTPError as error:
        response = error
    except urllib.error.URLError as error:
        raise SeedError(f"{method} {path.split('?')[0]}: service unreachable ({error.reason})") from None
    with response:
        payload = response.read()
        result = json.loads(payload) if payload else None
        if response.status not in expected:
            code = result.get("code") if isinstance(result, dict) else None
            raise SeedError(f"{method} {path.split('?')[0]} -> HTTP {response.status} code={code}")
        return result


class Catalog:
    def __init__(self, base, token):
        self.base, self.token = base.rstrip("/"), token

    def get(self, path):
        return http(self.base, "GET", path, token=self.token)

    def post(self, path, body):
        return http(self.base, "POST", path, body, self.token, (201,))

    def patch(self, path, body):
        return http(self.base, "PATCH", path, body, self.token)

    def variant_by_sku(self, sku):
        result = self.get("/api/variants/search?" + urllib.parse.urlencode({"sku": sku, "size": 2}))
        if result["totalMatches"] > 1:
            raise SeedError(f"SKU {sku} is not unique")
        return result["candidates"][0] if result["candidates"] else None

    def products_named(self, name, brand):
        items, page = [], 0
        while True:
            result = self.get("/api/products?" + urllib.parse.urlencode({"name": name, "brand": brand, "page": page, "size": 100}))
            items += result["items"]
            if (page + 1) * 100 >= result["totalElements"]:
                return [p for p in items if p["name"] == name and p["brand"] == brand]
            page += 1


# ---------------------------------------------------------------- seeding
def seed(catalog, data, apply, log):
    category = data["category"]
    report = {"products_created": 0, "products_adopted": 0, "products_reused": 0, "variants_created": 0, "variants_existing": 0,
              "stock_initialized": 0, "stock_left_unchanged": 0, "stock_review": [], "drift": [], "conflicts": [], "coexisting_unmanaged_products": []}
    for model in data["models"]:
        name, brand, variants = model["name"], model["brand"], model["variants"]
        existing = {v["sku"]: catalog.variant_by_sku(v["sku"]) for v in variants}
        existing = {sku: view for sku, view in existing.items() if view}
        product_ids = {view["productId"] for view in existing.values()}
        same_named = catalog.products_named(name, brand)
        if len(product_ids) > 1:
            report["conflicts"].append(f"{model['key']}: seed SKUs are split across {len(product_ids)} products; resolve manually")
            log(f"CONFLICT {name}: seed SKUs split across products; skipped")
            continue
        unmanaged = []
        for product in same_named:
            if product["id"] in product_ids:
                continue
            detail = catalog.get(f"/api/products/{product['id']}")
            foreign = [v["sku"] for v in detail["variants"] if not v["sku"].startswith("DEMO-")]
            if foreign:
                unmanaged.append(product)
        if unmanaged:
            report["coexisting_unmanaged_products"].append({"model": name, "productIds": [p["id"] for p in unmanaged]})
        if product_ids:
            product_id, action = product_ids.pop(), "reuse"
            report["products_reused"] += 1
        else:
            adoptable = [p for p in same_named if p["category"] == category and p not in unmanaged
                         and not catalog.get(f"/api/products/{p['id']}")["variants"]]
            if len(adoptable) > 1:
                report["conflicts"].append(f"{model['key']}: {len(adoptable)} empty products named {name!r}; resolve manually")
                log(f"CONFLICT {name}: several empty same-named products; skipped")
                continue
            if adoptable:
                product_id, action = adoptable[0]["id"], "adopt"
                report["products_adopted"] += 1
            else:
                action = "create"
                product_id = catalog.post("/api/products", {"name": name, "brand": brand, "category": category})["id"] if apply else None
                report["products_created"] += 1
        created = initialized = 0
        for variant in variants:
            sku, wanted = variant["sku"], attributes(variant)
            view = existing.get(sku)
            if view is None:
                report["variants_created"] += 1
                created += 1
                if apply:
                    view = catalog.post(f"/api/products/{product_id}/variants",
                                        {"sku": sku, "attributes": wanted, "price": variant["price"], "status": "ACTIVE"})
                if variant["quantity"] > 0:
                    if apply:
                        catalog.patch(f"/api/variants/{view['id']}/inventory", {"quantity": variant["quantity"]})
                    report["stock_initialized"] += 1
                    initialized += 1
                continue
            report["variants_existing"] += 1
            differences = [field for field, same in (
                ("attributes", {k.lower(): v for k, v in view["attributes"].items()} == {k.lower(): v for k, v in wanted.items()}),
                ("price", view["price"] is not None and Decimal(str(view["price"])) == Decimal(str(variant["price"]))),
                ("status", view["status"] == "ACTIVE")) if not same]
            if differences:
                report["drift"].append({"sku": sku, "fields": differences})
            # Existing inventory is never written. Zero stock where the dataset expects stock is ambiguous
            # (merchant sold out, or a run interrupted between creation and stock initialization).
            report["stock_left_unchanged"] += 1
            if variant["quantity"] > 0 and catalog.get(f"/api/variants/{view['id']}/inventory")["quantity"] == 0:
                report["stock_review"].append({"sku": sku, "variantId": view["id"], "datasetQuantity": variant["quantity"]})
        log(f"{'PLAN' if not apply else 'DONE'} {action:6} {brand} {name}: {created} variant(s) to create, "
            f"{len(variants) - created} existing, {initialized} initial stock set(s)")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--catalog-url", default="http://127.0.0.1:8081")
    parser.add_argument("--demand-url", default="http://127.0.0.1:8082", help="used only for login")
    parser.add_argument("--email", default=os.environ.get("STOCKPING_SEED_EMAIL"))
    parser.add_argument("--merchant-id", help="required unless --validate-only; must equal the logged-in merchant")
    parser.add_argument("--dry-run", action="store_true", help="authenticated reads only; print the plan")
    parser.add_argument("--validate-only", action="store_true", help="validate the dataset offline and exit")
    parser.add_argument("--report", help="write a JSON report (IDs and SKUs only)")
    args = parser.parse_args(argv)
    try:
        data = load_dataset(args.dataset)
        models, variants, levels, brands = summary(data)
        print(f"Dataset {data['datasetVersion']}: {models} models, {variants} variants; "
              f"in-stock {levels['in_stock']}, low-stock {levels['low_stock']}, out-of-stock {levels['out_of_stock']}; "
              + ", ".join(f"{b} {m}/{v}" for b, (m, v) in sorted(brands.items())) + ". Prices and quantities are illustrative.")
        if args.validate_only:
            print("VALID dataset (no network access performed)")
            return 0
        if not args.merchant_id or not args.email:
            raise SeedError("--merchant-id and --email (or STOCKPING_SEED_EMAIL) are required")
        password = os.environ.get("STOCKPING_SEED_PASSWORD") or (getpass.getpass("Merchant password: ") if sys.stdin.isatty() else None)
        if not password:
            raise SeedError("set STOCKPING_SEED_PASSWORD or run interactively")
        session = http(args.demand_url.rstrip("/"), "POST", "/api/auth/login", {"email": args.email, "password": password})
        del password
        if session.get("merchantId") != args.merchant_id:
            raise SeedError("logged-in merchant does not match --merchant-id; nothing was changed")
        report = seed(Catalog(args.catalog_url, session["accessToken"]), data, apply=not args.dry_run, log=print)
    except SeedError as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 2
    mode = "DRY RUN (no changes made)" if args.dry_run else "APPLIED"
    print(f"{mode}: products created {report['products_created']}, adopted {report['products_adopted']}, reused {report['products_reused']}; "
          f"variants created {report['variants_created']}, existing {report['variants_existing']}; "
          f"initial stock set {report['stock_initialized']}, existing stock left unchanged {report['stock_left_unchanged']}; "
          f"stock review {len(report['stock_review'])}; drift {len(report['drift'])}; conflicts {len(report['conflicts'])}")
    for item in report["stock_review"]:
        print(f"REVIEW {item['sku']}: existing inventory is 0 but the dataset expects {item['datasetQuantity']}; "
              "left unchanged (merchant sale or interrupted run cannot be distinguished; set manually if intended)")
    for item in report["drift"]:
        print(f"DRIFT {item['sku']}: {', '.join(item['fields'])} differ from the dataset (not overwritten)")
    for item in report["coexisting_unmanaged_products"]:
        print(f"NOTE {item['model']}: {len(item['productIds'])} same-named product(s) with non-seed variants exist and were not modified")
    for item in report["conflicts"]:
        print(f"CONFLICT {item}", file=sys.stderr)
    if args.report:
        Path(args.report).write_text(json.dumps({"mode": "dry-run" if args.dry_run else "apply", **report}, indent=2))
    return 1 if report["conflicts"] else 0


if __name__ == "__main__":
    sys.exit(main())
