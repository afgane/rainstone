# GCP pricing publisher

Publishes the price catalog Rainstone consumes: USD compute list prices for
T2D standard, N2 standard/highmem/highcpu, G2 standard, A2 highgpu/megagpu
and N1 standard/highmem/highcpu, on-demand, Spot and flex-start wherever
Google offers them, in `us-central1` and `us-east4`. G2 and A2 prices include
the GPUs that come with the machine (NVIDIA L4, NVIDIA A100 40GB). N1 is
priced bare and with 1, 2 or 4 attached NVIDIA T4 GPUs. It is a release-side
maintainer tool, not part of a customer deployment, and needs no server,
database or Galaxy connection.

- `scripts/publish_gcp_catalog.py`: fetch, normalize, validate, sign, write.
- `scripts/gcp_pricing/`: the fetch/mapping/output helpers it's built from.
- `scripts/verify_published_catalog.py`: re-verify a local or published
  artifact against a trusted key; used by the workflow and by hand.
- `catalog/gcp-machine-shapes.json`: the supported machine shapes, with the
  GPUs a shape always comes with (`gpu_count`, `gpu_model`,
  `gpu_accelerator_type`), and `attached_gpus`: the GPU types that can be
  attached, the families they attach to and the counts priced. No regional
  price lives here; reverify it against the official specifications for
  [general-purpose](https://docs.cloud.google.com/compute/docs/general-purpose-machines)
  and
  [accelerator-optimized](https://docs.cloud.google.com/compute/docs/accelerator-optimized-machines)
  machines and [GPUs](https://docs.cloud.google.com/compute/docs/gpus) when
  adding shapes.
- `.github/workflows/publish-prices.yml`: runs the above daily.

Excluded from this scope: other regions, custom machines, other families,
GPUs and providers, legacy preemptible VMs, DWS Calendar Mode
(reservations), sustained-use and committed-use discounts, premium OS
licenses, NVIDIA RTX Virtual Workstation GPUs, disk and network. Unknown
combinations stay unpriced rather than guessed.

## How matching works

The [Cloud Billing Catalog
API](https://docs.cloud.google.com/billing/v1/how-tos/catalog-api) is queried
for Compute Engine's complete USD SKU listing. A SKU is selected as a CPU,
RAM or GPU component for a purchase model only when its category says
`resourceFamily: Compute` and the model's usage type, its description
carries none of a short excluded-terms list (`Custom`, `Sole Tenancy`,
`Premium`, `Spot`, `Preemptible`, `DWS`, `Calendar`, `Commitment`,
`Reserved`, `Extreme`, `Virtual Workstation`) other than the terms that
name the model itself, and its description matches an anchored prefix:

- `on_demand`, usage type `OnDemand`: `<F> Core running in` and
  `<G> running in`.
- `spot`, usage type `Preemptible`: `Spot Preemptible <F> Core running in`
  and `<G> attached to Spot Preemptible VMs running in`.
- `flex_start`, usage type `OnDemand`: `DWS Defined Duration <D> Core
  running in` and `<G> attached to DWS Defined Duration VMs running in`.

`Ram` takes the place of `Core` for memory, and:

- `<F>`: `T2D AMD Instance`, `N2 Instance`, `G2 Instance`, `A2 Instance`,
  `N1 Predefined Instance`.
- `<D>`: `G2`, `A2`, `N1 Predefined`. Google has no flex-start T2D or N2.
- `<G>`: `Nvidia L4 GPU`, `Nvidia Tesla A100 GPU`, `Nvidia Tesla T4 GPU`.
  The anchor keeps out `Nvidia Tesla A100 80GB GPU`.

Flex-start VMs are billed under Google's "DWS Defined Duration" SKUs. The
checks are deliberately layered, because categories alone group lookalike
families (N2D, T2A, N2 Custom) together with the real ones.

Each family's CPU and RAM rate is shared by every variant (standard,
highmem, highcpu): GCP prices by provisioned vCPU and GiB, not by variant
name. A VM configuration's rate is

```text
vcpu × core rate + memory GiB × RAM rate
  + bundled GPU count × bundled GPU rate     (G2, A2)
  + attached GPU count × attached GPU rate   (N1 with T4s)
```

all at the same purchase model's rates. A configuration is only priced in a
region when exactly one SKU matches there for each of its components; an
ambiguous or missing component blocks that configuration and is logged,
never filled from another region's or purchase model's rate. A G2 or A2
rate without its GPU is never published, since it would understate the
machine's cost; an N1 machine whose T4 has no price is published only bare.
Every N1 shape is published with every T4 count, including combinations
Google does not allow (1 T4 with 96 vCPUs): they are never observed, so they
do no harm, and the registry stays free of Google's per-count vCPU limits.

## Regions

Only the regions in `PRICED_REGIONS` (`scripts/gcp_pricing/mapping.py`) are
priced: `us-central1`, where AnVIL runs Galaxy and its Batch work, and
`us-east4`. The catalog's `coverage.regions` declares exactly that list,
even when a region produced no rates in a run.

Every family and the T4 must resolve in `us-central1` for every purchase
model Google offers them under, or the run fails outright. `us-east4` is
priced wherever Google lists the price; it has no flex-start A100, so
flex-start A2 there stays unpriced. The required set is `REQUIRED_REGIONS`
in `scripts/gcp_pricing/output.py`.

Losing a previously published (family or attached GPU, purchase model,
region) combination also fails the run, unless explicitly acknowledged with
`--acknowledge-regression kind:purchase_model:region` (repeatable), for
example `n2:spot:us-east4` or `nvidia-tesla-t4:on_demand:us-east4`. The T4
is checked on its own because bare N1 prices without it. A region in a
previous catalog that is not in `PRICED_REGIONS` is out of scope, not lost.

To add a region, add it to `PRICED_REGIONS`, and to `REQUIRED_REGIONS` if a
missing price there should block publishing. The SKU patterns are
region-independent. The next daily run publishes the region, and
deployments pick it up at their next catalog refresh with no release.
Prices are dated from up to 12 months of history, so jobs that already ran
there are priced at the next recalculation.

## How prices are dated

The application never applies a price to work that ran before the price's
`effective_from`. The latest-pricing listing dates every price to midnight
Pacific on the day it is read, so a catalog built from it alone could price
nothing that had already run. Each price is therefore dated from the SKU's
price history instead.

The Catalog API returns pricing versions for a time range only within one
Pacific calendar month, so the publisher lists each month back from the
current one, up to `--history-months` (default 12), and for every CPU, RAM
and GPU SKU it uses, attached GPUs included, walks back while the SKU kept
its current price:

- A month whose only price is the current one, already in effect when the
  month began, counts in full, and the walk goes on.
- A current price that began inside a month is dated from when it began.
  Otherwise, a month with a different price dates it from the start of the
  following month.
- A month that no longer lists the SKU, cannot be read, or lists a version
  dated after the month ends the walk at the last month that could; the last
  case means the answer was not that month's history. An unreadable month is
  logged.

A price is never dated earlier than this evidence shows, and one with no
readable history keeps the listing's date. A configuration's rate is dated
by its latest component, CPU, RAM or GPU, so it applies to work since all
of its prices were in effect. Work older than the horizon stays unpriced
unless an earlier catalog covers it. A price change Google has announced
for a future date ends the walk in the current month, so the current price
keeps the date it was read: earlier work stays unpriced, never wrongly
priced.

## Catalog format

Schema version 3, written as compact JSON. Shared fields are given once at
the top (`mapping_version`, `retrieved_at`, `coverage`), and each SKU a rate
is built from is listed once in `skus`:

```json
"skus": {
  "88B8-C3ED-03F0": {
    "description": "Nvidia Tesla T4 GPU running in Americas",
    "usage_unit": "h", "unit_rate": "0.35",
    "effective_time": "2026-01-01T00:00:00Z"
  }
}
```

Each rate gives its key, `hourly_rate`, `effective_from` (null when a
component's time is unknown) and the `components` it is built from, so the
rate can be recomputed and traced to its SKUs. `quantity` is vCPUs, GiB or
GPUs; `role` says which, since CPU and GPU SKUs share the usage unit `h`.
A rate with attached GPUs also gives `accelerator_type` and
`accelerator_count`; bundled GPUs are part of the machine type and have a
`gpu` component only.

```json
{
  "provider": "gcp", "region": "us-central1", "purchase_model": "spot",
  "machine_type": "n1-standard-4",
  "accelerator_type": "nvidia-tesla-t4", "accelerator_count": 1,
  "hourly_rate": "0.306935", "effective_from": "2026-01-01T00:00:00Z",
  "components": [
    {"role": "cpu", "sku_id": "D498-1ECA-87C1", "quantity": "4"},
    {"role": "ram", "sku_id": "5451-0A15-0123", "quantity": "15"},
    {"role": "gpu", "sku_id": "1A25-07A3-AB6D", "quantity": "1"}
  ]
}
```

The publisher refuses to write a catalog over 2 MB; a full catalog is about
750 rates and 0.3 MB.

## Running locally

Fixture-only, no network access needed for the test suite (see `make
test-unit`, and `make test-integration` for the DB-backed import + costing
round trip). Fixtures live under `scripts/fixtures/gcp_billing/`.

Against the live API, from inside the `backend` dev container (or any
environment with `requirements.lock` installed and `rainstone` importable):

```console
export GCP_CATALOG_API_KEY=...
export GCP_CATALOG_SIGNING_KEY=...   # base64, 32-byte Ed25519 seed
python scripts/publish_gcp_catalog.py --key-id local-test --dry-run
```

Drop `--dry-run` and add `--output-dir gcp-catalog-output` (the default) to
write `gcp/versions/<catalog_id>.json` and `gcp/latest.json` locally; nothing
here publishes anything. `--previous-catalog <path-or-url>` runs the
regression check against a prior artifact and compares the new prices with
it: when no price changed, the run writes nothing and prints
`changed=false`.

## One-time maintainer setup

1. A Google Cloud project used only for Catalog API access (never a customer
   project): enable the Cloud Billing API there, and create an API key
   restricted to it.
2. An Ed25519 signing keypair:

   ```console
   python - <<'PY'
   import base64
   from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
   from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, PublicFormat, NoEncryption
   key = Ed25519PrivateKey.generate()
   print("signing key (secret): ", base64.b64encode(key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())).decode())
   print("public key (not secret):", base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode())
   PY
   ```

   Pick a `key_id` for it (e.g. `release-2026`). The public key and `key_id`
   are bundled with Rainstone (`RAINSTONE_CATALOG_TRUSTED_KEYS`,
   `backend/rainstone/config.py`) so installations need not configure either.

   **Status (2026-09-22):** done. The live key is `release-202609`, feed
   `https://afgane.github.io/rainstone/gcp/latest.json`, both bundled as
   `backend/rainstone/config.py` defaults. Rotating the key later means
   publishing with the new key while the old one is still listed in
   `RAINSTONE_CATALOG_TRUSTED_KEYS` (comma-separated), then dropping the old
   one from the bundled default once installations have picked up a build
   signed with the new key.
3. In the repository's GitHub settings:
   - An environment named `gcp-pricing-publisher`, holding secrets
     `GCP_CATALOG_API_KEY` and `GCP_CATALOG_SIGNING_KEY`, and variables
     `CATALOG_KEY_ID` and `CATALOG_PUBLIC_KEY` (the values from step 2).
     Restrict it to the default branch.
   - Enable Pages, source "GitHub Actions".
   - The application's `RAINSTONE_CATALOG_FEED_URL` should point at
     `https://<owner>.github.io/<repo>/gcp/latest.json` (the workflow assumes
     the same URL by default for its own regression check; set the
     `CATALOG_FEED_URL` repository variable to override it, e.g. for a custom
     domain).

No new VM, subscription service, or user-side account is needed. These are
the credentials that operate the daily workflow; the script itself is
implemented and tested against fixtures without any of them.

## Daily workflow

`.github/workflows/publish-prices.yml` runs on `17 6 * * *` UTC and on manual
dispatch, in one concurrency group. Daily, because Google may change Spot
prices up to once a day, and a price that is never published is never
applied. It never runs on a pull request, so the `gcp-pricing-publisher`
environment's secrets are never exposed to PR-triggered code.

A run publishes only when a price changed since the live `latest.json`: a
new configuration, a different rate, an earlier date for the same rate
(the history walk found more evidence), a removed rate, or a different
schema, mapping version or coverage. The same rate found again with a later
date changes nothing. These are the rules a deployment uses to decide which
prices to store. An unchanged run signs nothing, writes nothing, and sets
the `changed` output to `false`, which skips everything below. Two jobs:

1. **publish** (the `gcp-pricing-publisher` environment): fetch, sign, write
   locally, re-verify the signed output with
   `scripts/verify_published_catalog.py` against the bundled public key, then
   merge the new `gcp/versions/<catalog_id>.json` and `gcp/latest.json` into
   the `gcp-pricing-archive` branch (created as an orphan branch on first
   run). A rerun that reproduces identical bytes for the same `catalog_id` is
   a no-op commit, so an interrupted publish can simply be rerun. The step
   warns when the archive's `gcp/` tree passes 750 MB, of the 1 GB GitHub
   Pages limit.
2. **deploy** (the standard `github-pages` environment): checks out
   `gcp-pricing-archive` and deploys it to Pages as-is, so prior versions stay
   reachable under `gcp/versions/`.

Any failure in step 1 (fetch, mapping, required-region check, regression
check, size limit, or signature re-verification) stops the workflow before
step 2 ever runs, so a failed or partial run never replaces the live
`latest.json`.

## First live acceptance

Implementation and fixture tests are not evidence the SKU mapping is correct
against the *live* catalog. Before trusting a real run:

1. Run the publisher with the maintainer credential (`--dry-run` first),
   and note the rate count and byte size it prints.
2. Review the SKU descriptions in the catalog's `skus`: one CPU, RAM and,
   where needed, GPU SKU per family, purchase model and region.
3. Compare representative T2D and N2 variants, in both `us-central1` and
   `us-east4`, against the [official pricing
   page](https://cloud.google.com/products/compute/pricing/general-purpose),
   for on-demand and Spot. Compare G2 shapes with one, two and several GPUs
   (`g2-standard-4`, `-24`, `-48`), A2 shapes (`a2-highgpu-1g`, `-8g`) and N1
   with 1 and 4 T4s against the [GPU pricing
   page](https://cloud.google.com/compute/gpus-pricing), for each purchase
   model.
4. Archive that evidence (outside version control; see `ea-no-commit/`
   conventions), then run the workflow for real and confirm
   `scripts/verify_published_catalog.py <feed-url> --key-id ... --public-key
   ...` against an anonymous (unauthenticated) download of the published
   `latest.json`.

## What this does not change

The consumer side — periodic refresh, overdue-startup and manual checks,
last-known-good fallback, the 45-day missed-update indicator, and signature
enforcement on any downloaded artifact — already exists in
`backend/rainstone/catalog.py` and is covered by the existing unit and
integration suites (`test_catalog_signature.py`, `test_catalog_import.py`).
This publisher produces the artifact those tests already know how to consume;
it does not change job costing, which continues to use the existing qualified
fallback for jobs older than any retained snapshot.
