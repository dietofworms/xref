#!/usr/bin/env bash
# Point dbt v2 at the DuckDB ADBC driver inside the `duckdb` Python package,
# for machines that cannot reach public.cdn.getdbt.com (sandboxes, air-gapped CI).
#
#   eval "$(scripts/duckdb-adbc-env.sh)"
#   uv run pytest -m dbt
#
# Works for dbt-oss. The proprietary `dbt` still needs the CDN to install.
set -euo pipefail
cd "$(dirname "$0")/.."
so=$(uv run --quiet python -c 'import _duckdb; print(_duckdb.__file__)')
version=$(uv run --quiet python -c 'import duckdb; print(duckdb.__version__)')
libpython=$(uv run --quiet python -c 'import sysconfig, os; print(os.path.join(sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("LDLIBRARY")))')
dir=${XREF_ADBC_DIR:-"$PWD/.adbc"}
mkdir -p "$dir"
cat > "$dir/duckdb.toml" <<TOML
manifest_version = 1
name = "DuckDB"
version = "$version"

[Driver]
entrypoint = "duckdb_adbc_init"

[Driver.shared]
linux_amd64 = "$so"
TOML
# The driver is a Python extension module, so libpython must already be loaded.
echo "export ADBC_DRIVER_PATH='$dir'"
echo "export LD_PRELOAD='$libpython'"
