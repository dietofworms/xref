<p align="center"><img src="docs/banner.png" alt="xref: product_a publishes dim_customers, product_b refs it" width="100%"></p>

# xref

Cross-project `ref('project', 'model')` for dbt v2, without a dbt platform plan.

A producer project publishes a slim copy of its manifest after each run. A
consumer project syncs it before `dbt deps`, and xref writes a local dbt package
with one ephemeral stub per public model:

```sql
-- .xref/core_platform/models/dim_customers.sql (generated)
{{ config(materialized='ephemeral', alias='core_platform__dim_customers_cea6218a') }}
select * from "analytics"."core"."dim_customers"
```

dbt then resolves `{{ ref('core_platform', 'dim_customers') }}` as an ordinary
package ref. It compiles to a CTE over the producer's table, lineage shows the
upstream model, and `dbt build` skips the stubs (`no-op`), so nothing upstream
is rebuilt. Tested on dbt v2.0.11, both `dbt-oss` and the proprietary `dbt`.

## Install

Install from PyPI, with the extra for your store:

```
pip install "xref[s3]"
```

Extras: `s3` (S3 and S3-compatible), `gcs` (Google Cloud Storage), `azure`
(Azure Blob / ADLS). A local or network directory needs no extra.

## Producer: publish after each run

1. Mark the models other projects may use as public:

   ```yaml
   models:
     - name: dim_customers
       config:
         access: public
   ```

2. Add a step after `dbt build` in the producer's job:

   ```
   dbt build
   xref publish --env prod --store s3://my-bucket/xref
   ```

   This reads `target/manifest.json` and writes
   `s3://my-bucket/xref/<project>/prod/manifest.json`. Only public models are
   published: their warehouse relation, description, columns and versions. SQL
   and private models stay in the producer.

Publish from every environment consumers should read, for example a staging
job with `--env staging`. Each publish also keeps a dated copy under
`<project>/<env>/history/`.

To avoid repeating `--store` in every command, put it in an `xref.yml` next to
the producer's `dbt_project.yml` (or set `$XREF_STORE`):

```yaml
store: s3://my-bucket/xref
```

## Producer: catch breaking changes in CI

In the producer's pull request job, compare the new build with what consumers
read now:

```
dbt parse
xref diff --env prod --store s3://my-bucket/xref
```

`xref diff` exits 1 when a change would break a consumer ref:

```
Comparing core_platform with s3://my-bucket/xref/core_platform/prod/manifest.json (built 3h ago)
Breaking:
  dim_customers: column email removed
    used by marketing (prod): exposure.marketing.churn_dashboard, model.marketing.customer_segments
Other changes:
  dim_customers: column email_address added
1 breaking change(s). Add a model version instead, or agree the change with the consumers listed.
```

Breaking means a model or pinned version disappears, a column disappears, or a
declared `data_type` changes. Adding models, versions and columns, editing
descriptions and moving a relation are not breaking. Refs by name and refs
pinned with `v=` are checked separately, so moving `latest_version` to a new
version breaks only unpinned refs, and removing a version after its
`deprecation_date` is not breaking. Column checks need the columns documented in
YAML; type checks need `data_type`. Pass `--allow-breaking` to report without
failing. `xref publish` prints the same breaking changes as warnings.

## Consumer: sync before deps

1. Add `xref.yml` next to `dbt_project.yml`:

   ```yaml
   store: s3://my-bucket/xref
   projects:
     - core_platform
   ```

2. Add `.xref/` to `.gitignore`.

3. Run sync before dbt, locally and in the job:

   ```
   xref sync --env prod
   dbt deps
   dbt build
   ```

   The first sync adds `- local: .xref/core_platform` to `packages.yml` (or to
   `dependencies.yml` if that is where your packages are), keeping your comments.

4. Reference upstream models:

   ```sql
   select * from {{ ref('core_platform', 'dim_customers') }}
   select * from {{ ref('core_platform', 'dim_customers', v=1) }}  -- versioned
   ```

5. Report what you use, after the build in the job:

   ```
   dbt build
   xref publish --env prod
   ```

   This writes one usage report per upstream to
   `<upstream>/<upstream env>/consumers/<project>/<env>.json`: which of your
   models, exposures, semantic models and metrics ref which upstream models,
   and whether the ref is pinned to a version. A project that is both
   consumer and producer gets both from the same command. A pure consumer
   publishes no manifest of its own.

The consumer's warehouse credentials need read access to the producer's tables.

## Impact: who uses my models

```
xref impact dim_customers --env prod --store s3://my-bucket/xref
```

lists every consumer project that reported using `dim_customers` from the
producer's `prod` manifest, with the resources that ref it and when each
consumer last reported. Omit the model to list everything consumers use, and
pass `--project` to ask about another producer. `xref diff` uses the same
reports to name the consumers each breaking change hits.

Usage is model-level: xref knows `customer_segments` refs `dim_customers`, not
which columns it selects. A consumer that never runs `xref publish` is
invisible to impact and diff.

## Environments

`--env` (or `$XREF_ENV`, default `prod`) names the environment you are running
in. By default `prod` reads the producer's `prod` manifest, and any other
environment reads its own name first, then falls back to `prod`. So `xref sync
--env dev` uses the producer's `dev` manifest if one is published, otherwise
production. Override per environment or pin a project:

```yaml
store: s3://my-bucket/xref
projects:
  - core_platform
  - name: finance
    environment: prod          # always read finance's production tables
environments:
  dev: [staging, prod]         # dev reads staging, then prod
  ci: [staging, prod]
```

## Configuration reference

| Setting | Where | Default |
|---|---|---|
| Store URL | `--store`, `$XREF_STORE`, `store:` in `xref.yml` (first wins) | none, required |
| Environment | `--env`, `$XREF_ENV` | `prod` |
| Upstream projects | `projects:` in `xref.yml` | none |
| Environment routing | `environments:` in `xref.yml` | see above |
| Stub package folder | `mesh_dir:` in `xref.yml` | `.xref` |
| Manifest path (publish, diff) | `--manifest` | `target/manifest.json` |

A store is a URL (`s3://`, `gs://`, `az://`, or any fsspec URL) or a directory
path. Relative paths resolve against `--project-dir`. Publishing needs write
access (on S3, `s3:PutObject`) and read access to compare with the previous
manifest, syncing needs read access (`s3:GetObject`), and `xref impact` and the
consumer list in `xref diff` need list access (`s3:ListBucket`).
Cloud credentials come from the usual places: on S3, the standard AWS
environment variables, profile or instance role.

## Limitations

- **Contracts are not enforced across projects.** dbt does not enforce
  contracts on ephemeral models, so if the producer renames a column, the
  consumer fails when the query runs. On the proprietary `dbt`, run
  `dbt compile --static-analysis strict` in CI to catch it at compile time; it
  checks against the live warehouse schema.
- **Data tests stay with the producer.** Stubs carry no tests, so producer
  tests do not rerun in every consumer.
- **`projects:` in `dependencies.yml` does nothing** without the dbt platform.
  xref uses a `local:` package entry instead.
- Only dbt manifest schema v12 is supported (dbt v2 and recent dbt 1.x write it).
- **Tested so far:** dbt v2.0.11 (`dbt-oss` and `dbt`) with DuckDB, and the S3
  store against a local S3 server (moto). Stubs use the `relation_name` the
  producer's own manifest records, so quoting follows the warehouse, but
  Snowflake, BigQuery, Databricks and Redshift have not been run end to end.
  GCS and Azure go through the same fsspec code as S3 and are untested.

## License

Apache 2.0. See [LICENSE](LICENSE).

## Development

```
uv sync
uv run pytest -m "not dbt"   # unit tests
uv run pytest -m dbt         # end to end against dbt and DuckDB
XREF_DBT="uvx --from dbt==2.0.11 dbt" uv run pytest -m dbt   # proprietary dbt
uv run ruff format --check . && uv run ruff check . && uv run pyright
```

dbt v2 downloads its DuckDB driver from public.cdn.getdbt.com on first use.
Without access to that CDN, run `eval "$(scripts/duckdb-adbc-env.sh)"` first to
use the driver in the `duckdb` Python package (dbt-oss only).

[docs/dbt-behaviour.md](docs/dbt-behaviour.md) records the dbt behaviour the design
relies on.

To release, set `version` in `pyproject.toml`, merge to `master`, then push a
matching tag (`v0.1.0` for version `0.1.0`). The Publish workflow uploads to
PyPI through trusted publishing, in the `pypi` GitHub environment.
