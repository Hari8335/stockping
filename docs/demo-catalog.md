# Demo smartphone catalog (StockPing v2.0, Phase 0)

The demo merchant's catalog is a version-controlled dataset, [`scripts/data/demo-catalog.json`](../scripts/data/demo-catalog.json), applied through the authenticated Catalog REST API by [`scripts/seed-demo-catalog.py`](../scripts/seed-demo-catalog.py). The seeder is idempotent and safe to re-run.

> **Prices and stock quantities are illustrative demo data.** They are not real offers, retail prices or availability. Model names, storage options, RAM and official colour names follow manufacturer launch specifications.

## Dataset (`2026.11-v1`)

| Brand | Models | Variants |
|---|---|---|
| Samsung | Galaxy S25 Ultra, Galaxy S25+, Galaxy S25, Galaxy Z Fold6, Galaxy A56 5G | 18 |
| Apple | iPhone 17 Pro, iPhone 17, iPhone 16 Pro Max, iPhone 16 Pro, iPhone 16, iPhone 16e | 21 |
| Google | Pixel 9 Pro, Pixel 9, Pixel 9a | 10 |
| Xiaomi | Xiaomi 15 Ultra, Xiaomi 15, Xiaomi 14T Pro, Redmi Note 13 Pro 5G | 12 |
| OnePlus | OnePlus 13, OnePlus 13R, OnePlus Nord 4 | 8 |
| **Total** | **21 models** | **69 variants** |

Stock mix: 25 in stock (4 or more), 24 low stock (1–3), 20 out of stock (0). Category: `Smartphones`. Prices are illustrative LKR values.

### Variant attributes

| Attribute | Purpose | Example |
|---|---|---|
| `storage` | Exactly the format the AI extractor emits: `128GB`, `256GB`, `512GB`, `1TB` | `512GB` |
| `color` | Normalised colour **family** used for search and customer phrasing | `Black` |
| `finish` | Official manufacturer colour name | `Titanium Black` |
| `ram` | Manufacturer RAM for that configuration (omitted for Apple, which does not publish RAM) | `12GB` |

Catalog search matches attribute values by case-insensitive equality. Customers (and the rule-based extractor) say "black", not "Titanium Black", so `color` holds the family and `finish` keeps the official name. Within one model, `storage` + `color` is unique, so model + storage + colour resolves to one variant.

### SKUs

`DEMO-<BRAND>-<MODEL>-<STORAGE>-<FINISH>`, for example `DEMO-SAM-S25U-512-TBLK`. SKUs are deterministic and unique, and they start with `DEMO-<model key>-`. The seeder only ever writes `DEMO-` SKUs.

## Seeder behaviour and idempotency

- **Variant identity** is the SKU, which Catalog keeps unique per merchant.
- **Product identity:**
  1. Reuse the product that already holds this model's seed SKUs.
  2. Otherwise adopt an *empty* product with the exact same name, brand and category. This recovers from a run interrupted after the product was created.
  3. Otherwise create a new product.

  A product holding non-seed variants is never adopted or modified. It is reported as `NOTE … same-named product(s)`.
- **No overwrites:** existing products and variants are never PATCHed. Attribute, price or status differences are reported as `DRIFT` and left alone.
- **Stock:** initial stock is applied only to variants created by the current run, immediately after creation, and only for quantities above 0. The inventory of an existing variant is never written. If an existing seed variant is at 0 while the dataset expects stock, the seeder cannot tell a merchant sell-out from a run interrupted between creation and stock initialization, so it prints `REVIEW <sku>` and leaves it for manual resolution. A merchant's edits (including selling down to 0) are therefore never overwritten, and repeated runs create no stock or outbox events.
- **Safety:** `--merchant-id` must equal the logged-in merchant. Credentials come only from `--email`/`STOCKPING_SEED_EMAIL` plus `STOCKPING_SEED_PASSWORD`, or a hidden prompt. Nothing secret is printed.
- **Modes:** `--validate-only` (offline schema checks), `--dry-run` (authenticated reads only; prints the plan), and apply (the default). `--report FILE` writes a JSON summary containing only IDs and SKUs. Exit codes: 0 ok, 1 conflicts (those models skipped), 2 invalid input or authentication.

## Testing

`python3 scripts/validate-demo-seed.py` runs the real seeder CLI against a disposable `IsolatedStack` (Catalog and Demand only; no Messaging). It checks:

- dataset validation (good dataset accepted, 5 malformed datasets rejected) and the merchant guard;
- dry run makes no changes;
- first apply creates exactly the dataset (attributes, price, status, quantity, stock events);
- recovery from interrupted runs (an interrupted variant is completed without a stock write and reported as `REVIEW`), and coexistence with a historical non-seed variant;
- second apply is a no-op that preserves merchant stock and price edits;
- 7 REST searches and 8 AI-preview phrasings (English and Tanglish) resolve or disambiguate as expected.

## Development seeding procedure (requires approval)

1. Confirm that the backups are current and record the development database fingerprint.
2. Start only the services the seeder needs, with notifications off:
   `docker compose up -d --wait catalog-service demand-service`
   Do **not** start `messaging-service`. `STOCK_NOTIFICATIONS_ENABLED` and `WHATSAPP_STOCK_REAL_SEND_ENABLED` stay `false`. Restock events are still recorded and consumed by Demand, but the new variants have no waitlists, so no notification jobs are created.
3. Dry run:

   ```sh
   STOCKPING_SEED_EMAIL=<demo admin email> python3 scripts/seed-demo-catalog.py \
     --merchant-id 11111111-1111-1111-1111-111111111111 --dry-run
   ```

   The password is prompted (hidden) or read from `STOCKPING_SEED_PASSWORD`. Expect `products created 21 … variants created 69 … initial stock set 49`, plus a `NOTE` for the historical *Galaxy S25 Ultra* product.
4. Apply the same command without `--dry-run`. Then run the dry run again and confirm it reports zero writes.
5. Stop the two services and verify the preserved records and the fingerprint deltas (catalog only).

### Historical variants

The development database holds two preserved variants that are referenced by notification history:

| SKU | Product | Attributes | Effect if left active after seeding |
|---|---|---|---|
| `SAM-S25U-807e40f5ed41` | Galaxy S25 Ultra (category `Phones`) | color Black, storage 512GB, quantity 1 | "S25 Ultra black 512" becomes **AMBIGUOUS** between it and `DEMO-SAM-S25U-512-TBLK` |
| `SP-REAL-RESTOCK-20261113-1A591EC2` | StockPing Controlled Restock Test | test attribute | Not matched by model searches, but still listed as an active product |

Recommendation: after seeding, set both variants to `INACTIVE` (`PATCH /api/variants/{id}` with `{"status":"INACTIVE"}`). Customer resolution only considers `ACTIVE` variants and parents, so this removes the ambiguity. The rows, their inventory, and the waitlist and notification references stay intact, and `/api/variants/lookup` still resolves them for history. The change is reversible, and the isolated test demonstrates it on a copy. It was approved and applied to development on 2026-11-29 together with the seed. Only `status` and `updated_at` changed on those two rows.

## Assumptions and limitations

- Specifications reflect launch configurations as of the dataset version. Regional storage and colour availability varies, and the dataset should be re-verified before external demos.
- The rule-based extractor recognises only Galaxy S25 Ultra, Galaxy S25, iPhone 16 Pro, iPhone 16, iPhone 17 Pro and iPhone 17, and only the colour words black, silver, white, grey, titanium, blue, gold, green and purple. Other models are reachable by SKU, REST search and the merchant UI. They are a target for the v2.0 AI work.
- Product names are matched as substrings. "Galaxy S25" also matches S25+ and S25 Ultra, and "iPhone 16" also matches 16 Pro, 16 Pro Max and 16e. Queries such as "galaxy s25 256 blue" or "iphone 16 128 black" therefore return `AMBIGUOUS` with a clarification prompt. This is a documented v2.0 improvement area.
- Some families intentionally repeat within a model across storage sizes (for example, Galaxy S25 Navy 128GB and Icyblue 256GB are both `Blue`). A query without storage asks for clarification.
- Catalog has no product-level uniqueness. The seeder's product reuse and adoption rules prevent duplicates it would create itself, but it cannot merge pre-existing duplicates (reported as `CONFLICT`, and the model is skipped).
- A run interrupted between creating a variant and setting its stock leaves that variant at 0; later runs report it as `REVIEW` instead of guessing. Set it manually through the merchant UI or API if intended.
- Prices are illustrative LKR values. Catalog does not store a currency.
