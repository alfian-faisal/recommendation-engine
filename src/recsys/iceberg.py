"""
Iceberg REST catalog: koneksi + namespace medallion.

Dijalankan sebagai init (service "init-iceberg" di docker-compose.yml):
    python -m recsys.iceberg

Aturan namespace:
- silver / gold / datamart WAJIB punya property "location" eksplisit ke bucket masing-masing
  (s3://<bucket>/). Jangan mengandalkan warehouse default: di production Glue memakai
  LocationUri per database, jadi lokal harus berperilaku sama.
- Namespace yang sudah ada dengan location BERBEDA -> gagal (tidak diubah diam-diam),
  karena tabel lama tetap menunjuk lokasi lama.
- Namespace "smoke" (khusus smoke test) boleh memakai warehouse default.
- Kode yang membuat tabel memakai table_location() supaya tabel pasti berada di bawah
  location namespace-nya, apa pun implementasi catalog-nya.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol

from recsys.config import Buckets, ConfigError, IcebergSettings

if TYPE_CHECKING:
    from pyiceberg.catalog import Catalog

SMOKE_NAMESPACE = "smoke"
LOCATION = "location"


class NamespaceCatalog(Protocol):
    """Bagian dari pyiceberg Catalog yang dipakai di sini (memudahkan unit test)."""

    def load_namespace_properties(self, namespace: tuple[str, ...]) -> dict[str, str]: ...

    def create_namespace(self, namespace: tuple[str, ...], properties: dict[str, str]) -> None: ...


class NamespaceLocationError(RuntimeError):
    """Namespace sudah ada tetapi location-nya tidak sesuai yang diharapkan."""


def namespace_locations(buckets: Buckets) -> dict[str, str]:
    """Namespace medallion -> location wajibnya."""
    return {
        "silver": f"s3://{buckets.silver}/",
        "gold": f"s3://{buckets.gold}/",
        "datamart": f"s3://{buckets.datamart}/",
    }


def _norm(location: str) -> str:
    return location.rstrip("/")


def table_location(namespace_location: str, table: str) -> str:
    """Lokasi tabel di bawah location namespace, mis. s3://gold/ + user_features."""
    if not table or "/" in table or table in {".", ".."}:
        raise ValueError(f"Nama tabel tidak valid untuk path S3: {table!r}")
    return f"{_norm(namespace_location)}/{table}"


def ensure_namespaces(catalog: NamespaceCatalog, locations: Mapping[str, str]) -> list[str]:
    """Buat namespace yang belum ada; verifikasi location yang sudah ada. Idempoten."""
    from pyiceberg.exceptions import NamespaceAlreadyExistsError, NoSuchNamespaceError

    report: list[str] = []
    for name, expected in locations.items():
        ident = (name,)
        try:
            props = catalog.load_namespace_properties(ident)
        except NoSuchNamespaceError:
            try:
                catalog.create_namespace(ident, {LOCATION: expected})
            except NamespaceAlreadyExistsError:
                # Dibuat proses lain di antara load dan create: verifikasi ulang di bawah
                props = catalog.load_namespace_properties(ident)
            else:
                report.append(f"Dibuat      : {name} -> {expected}")
                continue
        actual = props.get(LOCATION)
        if actual is None or _norm(actual) != _norm(expected):
            raise NamespaceLocationError(
                f"Namespace {name!r} sudah ada dengan location {actual!r}, "
                f"seharusnya {expected!r}. Jalankan scripts/reset.sh untuk mulai bersih."
            )
        report.append(f"Sudah sesuai: {name} -> {actual}")
    return report


def catalog_properties(iceberg: IcebergSettings, env: Mapping[str, str]) -> dict[str, str]:
    """Properti pyiceberg untuk REST catalog + akses S3 (Floci lokal / AWS)."""
    props = {"type": "rest", "uri": iceberg.rest_uri, "warehouse": iceberg.warehouse}
    region = env.get("AWS_DEFAULT_REGION", "").strip() or "us-east-1"
    props["s3.region"] = region
    endpoint = env.get("AWS_ENDPOINT_URL", "").strip()
    if endpoint:  # lokal (Floci): endpoint khusus + path-style
        props["s3.endpoint"] = endpoint
        props["s3.path-style-access"] = "true"
    key_id = env.get("AWS_ACCESS_KEY_ID", "").strip()
    secret = env.get("AWS_SECRET_ACCESS_KEY", "").strip()
    if key_id and secret:  # tanpa ini pyarrow memakai credential chain AWS (IAM role/SSO)
        props["s3.access-key-id"] = key_id
        props["s3.secret-access-key"] = secret
    return props


def load_catalog_from_env(env: Mapping[str, str] | None = None) -> Catalog:
    """Catalog pyiceberg dari environment (import pyiceberg ditunda: berat)."""
    from pyiceberg.catalog import load_catalog

    env = os.environ if env is None else env
    buckets = Buckets.from_env(env)
    iceberg = IcebergSettings.from_env(env, buckets)
    return load_catalog("lake", **catalog_properties(iceberg, env))


def main() -> int:
    try:
        buckets = Buckets.from_env(os.environ)
        catalog = load_catalog_from_env()
        for line in ensure_namespaces(catalog, namespace_locations(buckets)):
            print(line)
    except (ConfigError, NamespaceLocationError) as exc:
        print(f"GAGAL: {exc}", file=sys.stderr)
        return 1
    print("Namespace Iceberg siap.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
