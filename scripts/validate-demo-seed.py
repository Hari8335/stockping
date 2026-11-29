#!/usr/bin/env python3
"""Isolated acceptance for scripts/seed-demo-catalog.py (dataset scripts/data/demo-catalog.json).

Runs the real seeder CLI against a disposable IsolatedStack (Catalog + Demand only; no Messaging) and proves:
dataset validation, dry-run makes no changes, first apply creates exactly the dataset, a second apply is a
no-op that preserves merchant inventory/price changes and creates no stock events, interrupted-run recovery
(stock is only initialized for variants the current run creates; ambiguous zero stock is reported as REVIEW),
coexistence with a pre-existing non-seed variant, and representative search/disambiguation via REST and the
AI preview (Demand -> Catalog gRPC). Nothing persists after the run.
"""
import json
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path
from validation_support import ROOT, IsolatedStack, request, scrubbed_env

SEEDER = ROOT / "scripts" / "seed-demo-catalog.py"
DATASET = json.loads((ROOT / "scripts" / "data" / "demo-catalog.json").read_text())
SEED = {v["sku"]: {**v, "model": m["name"], "brand": m["brand"]} for m in DATASET["models"] for v in m["variants"]}


def run_seeder(stack, *args, merchant=None, expect=0):
    env = scrubbed_env(STOCKPING_SEED_PASSWORD=stack.admin_password)
    result = subprocess.run([sys.executable, "-I", str(SEEDER), "--catalog-url", stack.url("catalog-service"),
                             "--demand-url", stack.url("demand-service"), "--email", stack.admin_email,
                             "--merchant-id", merchant or stack.merchant_id, *args],
                            capture_output=True, text=True, env=env, timeout=600)
    assert result.returncode == expect, f"seeder exit {result.returncode}: {result.stderr.strip()[-400:]}"
    assert stack.admin_password not in result.stdout + result.stderr, "seeder must never print credentials"
    return result.stdout


def validate_dataset_rules():
    base = json.loads((ROOT / "scripts" / "data" / "demo-catalog.json").read_text())
    mutations = {
        "duplicate SKU": lambda d: d["models"][1]["variants"].append(dict(d["models"][0]["variants"][0])),
        "unflagged illustrative data": lambda d: d.update(illustrative={"price": False, "quantity": True}),
        "invalid storage": lambda d: d["models"][0]["variants"][0].update(storage="300GB"),
        "storage+color collision": lambda d: d["models"][0]["variants"][1].update(storage="256GB", color="Black"),
        "non-DEMO SKU": lambda d: d["models"][0]["variants"][0].update(sku="SAM-S25U-807e40f5ed41"),
    }
    with tempfile.TemporaryDirectory() as tmp:
        for label, mutate in mutations.items():
            data = json.loads(json.dumps(base)); mutate(data)
            path = Path(tmp) / "dataset.json"; path.write_text(json.dumps(data))
            result = subprocess.run([sys.executable, "-I", str(SEEDER), "--validate-only", "--dataset", str(path)],
                                    capture_output=True, text=True, env=scrubbed_env(), timeout=60)
            assert result.returncode == 2 and "invalid dataset" in result.stderr, label
    ok = subprocess.run([sys.executable, "-I", str(SEEDER), "--validate-only"], capture_output=True, text=True, env=scrubbed_env(), timeout=60)
    assert ok.returncode == 0 and "21 models, 69 variants" in ok.stdout, ok.stdout
    print("PASS dataset validation: 21 models / 69 variants accepted; 5 malformed datasets rejected offline")


def main():
    validate_dataset_rules()
    with IsolatedStack("demoseed", services=("catalog-service", "demand-service")) as stack:
        token = stack.login()["accessToken"]
        catalog, demand = stack.url("catalog-service"), stack.url("demand-service")

        def api(method, path, body=None, expected=200):
            return request(catalog, method, path, body, token, expected)

        def counts():
            row = stack.sql("catalog", "SELECT (SELECT count(*) FROM products)||','||(SELECT count(*) FROM product_variants)||','||"
                                       "(SELECT count(*) FROM inventory)||','||(SELECT count(*) FROM stock_events)||','||(SELECT count(*) FROM event_outbox);")
            return dict(zip(("products", "variants", "inventory", "stock_events", "outbox"), map(int, row.split(","))))

        def seed_state():
            rows = stack.sql("catalog", "SELECT coalesce(json_agg(json_build_object('sku',v.sku,'product',v.product_id,'status',v.status,"
                                        "'attrs',v.attributes_json,'price',v.price,'qty',i.quantity)),'[]') FROM product_variants v "
                                        "JOIN inventory i ON i.variant_id=v.id WHERE v.sku LIKE 'DEMO-%';")
            return {r["sku"]: r for r in json.loads(rows)}

        def variant(product_id, sku, attrs, price=None):
            return api("POST", f"/api/products/{product_id}/variants", {"sku": sku, "attributes": attrs, "price": price}, 201)

        def seed_variant(product_id, sku):
            # What an interrupted seeder run leaves behind: the exact dataset variant, but no stock applied yet.
            s = SEED[sku]
            return variant(product_id, sku, {"storage": s["storage"], "color": s["color"], "finish": s["finish"], "ram": s["ram"]}, s["price"])

        # ---- Fixtures mirroring the development database and interrupted runs ----
        historical_product = api("POST", "/api/products", {"name": "Galaxy S25 Ultra", "brand": "Samsung", "category": "Phones"}, 201)
        historical = variant(historical_product["id"], "SAM-S25U-HISTORICAL", {"color": "Black", "storage": "512GB"})
        api("PATCH", f"/api/variants/{historical['id']}/inventory", {"quantity": 1})
        empty_pixel9 = api("POST", "/api/products", {"name": "Pixel 9", "brand": "Google", "category": DATASET["category"]}, 201)
        partial = api("POST", "/api/products", {"name": "Pixel 9a", "brand": "Google", "category": DATASET["category"]}, 201)
        seed_variant(partial["id"], "DEMO-GOO-P9A-128-OBSD")
        touched_product = api("POST", "/api/products", {"name": "Xiaomi 15", "brand": "Xiaomi", "category": DATASET["category"]}, 201)
        touched = seed_variant(touched_product["id"], "DEMO-XIA-15-256-BLCK")
        # A merchant sells through immediately after creation (no delay: no timing heuristic is relied on).
        api("PATCH", f"/api/variants/{touched['id']}/inventory", {"quantity": 5})
        api("PATCH", f"/api/variants/{touched['id']}/inventory", {"quantity": 0})
        before = counts()
        print("PASS fixtures: historical non-seed variant, empty product, interrupted seed variant, merchant-depleted seed variant")

        # ---- Wrong merchant guard ----
        run_seeder(stack, "--dry-run", merchant="11111111-1111-1111-1111-111111111111", expect=2)
        assert counts() == before
        print("PASS merchant guard: mismatched --merchant-id refused before any read or write")

        # ---- Run A: dry run ----
        out = run_seeder(stack, "--dry-run")
        assert counts() == before, "dry run must not change anything"
        assert "DRY RUN (no changes made): products created 18, adopted 1, reused 2; variants created 67, existing 2; initial stock set 47, " \
               "existing stock left unchanged 2; stock review 2;" in out, out
        assert "REVIEW DEMO-GOO-P9A-128-OBSD: existing inventory is 0 but the dataset expects 10" in out
        assert "REVIEW DEMO-XIA-15-256-BLCK: existing inventory is 0 but the dataset expects 6" in out
        assert "NOTE Galaxy S25 Ultra: 1 same-named product(s) with non-seed variants exist and were not modified" in out
        print("PASS dry run: plan reported (18 create, 1 adopt, 2 reuse; 67 variants; 47 initial stock sets; 2 REVIEW); zero changes")

        # ---- Run B: first apply ----
        run_seeder(stack)
        after_first, state = counts(), seed_state()
        nonzero = sum(1 for v in SEED.values() if v["quantity"] > 0)
        assert set(state) == set(SEED) and len(state) == 69
        assert after_first["products"] == before["products"] + 18 and after_first["variants"] == before["variants"] + 67
        # Only the 47 variants created by this run get stock; the 2 pre-existing seed variants are left at 0.
        assert after_first["stock_events"] == before["stock_events"] + nonzero - 2
        assert after_first["outbox"] == before["outbox"] + nonzero - 2
        for sku, row in state.items():
            want = SEED[sku]
            attrs = {"storage": want["storage"], "color": want["color"], "finish": want["finish"], **({"ram": want["ram"]} if "ram" in want else {})}
            assert row["status"] == "ACTIVE" and row["attrs"] == attrs and float(row["price"]) == want["price"], sku
            expected_qty = 0 if sku in ("DEMO-XIA-15-256-BLCK", "DEMO-GOO-P9A-128-OBSD") else want["quantity"]
            assert row["qty"] == expected_qty, f"{sku}: {row['qty']} != {expected_qty}"
        assert state["DEMO-GOO-P9-128-OBSD"]["product"] == empty_pixel9["id"] and state["DEMO-GOO-P9A-128-OBSD"]["product"] == partial["id"]
        hist = api("GET", f"/api/products/{historical_product['id']}")
        assert [v["sku"] for v in hist["variants"]] == ["SAM-S25U-HISTORICAL"] and hist["variants"][0]["status"] == "ACTIVE"
        assert api("GET", f"/api/variants/{historical['id']}/inventory")["quantity"] == 1
        print(f"PASS first apply: 69 seed variants exact (attributes, price, ACTIVE, quantity); {nonzero - 2} stock events; "
              "empty product adopted, interrupted variant completed without stock overwrite (REVIEW), merchant-depleted stock preserved, "
              "historical product untouched")

        # ---- Merchant edits after seeding ----
        sold = state["DEMO-SAM-S25U-256-TBLK"]
        sold_id = api("GET", "/api/variants/search?" + urllib.parse.urlencode({"sku": "DEMO-SAM-S25U-256-TBLK"}))["candidates"][0]["id"]
        api("PATCH", f"/api/variants/{sold_id}/inventory", {"quantity": 3})
        out_id = api("GET", "/api/variants/search?sku=DEMO-APL-IP16-128-BLCK")["candidates"][0]["id"]
        api("PATCH", f"/api/variants/{out_id}/inventory", {"quantity": 0})
        priced_id = api("GET", "/api/variants/search?sku=DEMO-GOO-P9-128-OBSD")["candidates"][0]["id"]
        api("PATCH", f"/api/variants/{priced_id}", {"price": 219999})
        edited = counts()
        assert sold["qty"] == 8

        # ---- Run C: second apply (idempotency) ----
        out = run_seeder(stack)
        assert "APPLIED: products created 0, adopted 0, reused 21; variants created 0, existing 69; initial stock set 0, " \
               "existing stock left unchanged 69; stock review 3;" in out, out
        assert "REVIEW DEMO-APL-IP16-128-BLCK" in out  # merchant sold out after seeding: reported, never restocked
        assert "DRIFT DEMO-GOO-P9-128-OBSD: price differ" in out
        assert counts() == edited, "second apply must create no products, variants, stock events or outbox rows"
        final = seed_state()
        assert final["DEMO-SAM-S25U-256-TBLK"]["qty"] == 3 and final["DEMO-APL-IP16-128-BLCK"]["qty"] == 0
        assert float(final["DEMO-GOO-P9-128-OBSD"]["price"]) == 219999 and final["DEMO-XIA-15-256-BLCK"]["qty"] == 0
        assert final["DEMO-GOO-P9A-128-OBSD"]["qty"] == 0
        print("PASS second apply: no new products/variants/stock events/outbox rows; merchant stock (8->3, 12->0) and price edits preserved; drift and 3 REVIEW items reported")

        # ---- Run D: dry run after convergence ----
        out = run_seeder(stack, "--dry-run")
        assert "products created 0, adopted 0, reused 21; variants created 0, existing 69; initial stock set 0" in out and counts() == edited
        print("PASS converged dry run: zero planned writes")

        # ---- Representative searches (REST, ACTIVE only, as customer resolution uses) ----
        def search(**params):
            return api("GET", "/api/variants/search?" + urllib.parse.urlencode({"status": "ACTIVE", **params}))
        cases = [
            ({"productName": "Pixel 9", "brand": "Google", "storage": "128GB", "color": "Black"}, "AMBIGUOUS", {"DEMO-GOO-P9P-128-OBSD", "DEMO-GOO-P9-128-OBSD", "DEMO-GOO-P9A-128-OBSD"}),
            ({"productName": "Pixel 9a", "storage": "128GB", "color": "Purple"}, "MATCHED", {"DEMO-GOO-P9A-128-IRIS"}),
            ({"productName": "Redmi Note 13 Pro", "brand": "Xiaomi", "storage": "256GB", "color": "Purple"}, "MATCHED", {"DEMO-XIA-RN13P5G-256-APRP"}),
            ({"brand": "OnePlus", "color": "Black"}, "AMBIGUOUS", {"DEMO-ONE-13-256-BECL", "DEMO-ONE-13R-256-NBNR", "DEMO-ONE-NORD4-256-OBMN"}),
            ({"productName": "Galaxy S25 Ultra", "attribute.finish": "Titanium Gray"}, "MATCHED", {"DEMO-SAM-S25U-512-TGRY"}),
            ({"sku": "DEMO-XIA-RN13P5G-512-OTEL"}, "MATCHED", {"DEMO-XIA-RN13P5G-512-OTEL"}),
            ({"productName": "Galaxy Z Fold6", "storage": "1TB"}, "NOT_FOUND", set()),
        ]
        for params, status, skus in cases:
            result = search(**params)
            assert result["resolutionStatus"] == status and {c["sku"] for c in result["candidates"]} == skus, (params, result["resolutionStatus"])
        print(f"PASS REST search: {len(cases)} representative queries (brand, model substring, storage, colour family, official finish, SKU, not found)")

        # ---- AI preview: Demand extraction -> Catalog gRPC resolution -> inventory ----
        def preview(query):
            return request(demand, "POST", "/api/ai/query-preview", {"query": query}, token)
        ambiguous_before = preview("s25 ultra 512 black")
        assert ambiguous_before["catalogStatus"] == "AMBIGUOUS" and "SAM-S25U-HISTORICAL" in ambiguous_before["suggestedReply"]
        ai_cases = [
            ("s25 ultra 256 black", "MATCHED", "DEMO-SAM-S25U-256-TBLK", True),
            ("galaxy s25 128 blue", "MATCHED", "DEMO-SAM-S25-128-NAVY", True),
            ("galaxy s25 256 blue", "AMBIGUOUS", None, None),
            ("iphone 16 pro 128 black", "MATCHED", "DEMO-APL-IP16P-128-BKTI", True),
            ("iphone 16 128 black", "AMBIGUOUS", None, None),
            ("iphone 17 256 black", "MATCHED", "DEMO-APL-IP17-256-BLCK", True),
            ("iphone 17 pro 512 silver available?", "MATCHED", "DEMO-APL-IP17P-512-SLVR", True),
            ("machan iphone 17 pro 256 blue irukka?", "MATCHED", "DEMO-APL-IP17P-256-DBLU", False),
        ]
        for query, status, sku, available in ai_cases:
            result = preview(query)
            assert result["catalogStatus"] == status, (query, result["catalogStatus"])
            # The mock provider is the local RuleBasedAiExtractor, which reports itself as "rule-based".
            assert result["provider"] == "rule-based", (query, result["provider"])
            if sku:
                assert result["matchedVariant"]["sku"] == sku and result["matchedVariant"]["available"] is available, query
        print(f"PASS AI preview: {len(ai_cases)} customer phrasings (English, Tanglish) resolve or disambiguate as expected via the rule-based provider; "
              "historical variant makes 's25 ultra 512 black' AMBIGUOUS")

        # ---- Proposal check (isolated only): deactivating the historical variant ----
        api("PATCH", f"/api/variants/{historical['id']}", {"status": "INACTIVE"})
        resolved = preview("s25 ultra 512 black")
        assert resolved["catalogStatus"] == "MATCHED" and resolved["matchedVariant"]["sku"] == "DEMO-SAM-S25U-512-TBLK"
        assert resolved["purpose"] == "STOCK_WAITLIST_OFFER"  # Seed variant is illustratively out of stock.
        lookup = api("GET", f"/api/variants/lookup?ids={historical['id']}")
        assert lookup and lookup[0]["sku"] == "SAM-S25U-HISTORICAL" and lookup[0]["quantity"] == 1
        print("PASS proposal (isolated copy only): INACTIVE historical variant removes the ambiguity; history lookup and inventory unchanged")
    print("PASS demo catalog seeding acceptance; isolated project removed")


if __name__ == "__main__":
    main()
