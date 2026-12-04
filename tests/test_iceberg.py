"""Unit test recsys.iceberg tanpa container (catalog tiruan). Semua nilai sintetis."""

from __future__ import annotations

import pytest
from pyiceberg.exceptions import NamespaceAlreadyExistsError, NoSuchNamespaceError

from recsys.config import Buckets, IcebergSettings
from recsys.iceberg import (
    NamespaceLocationError,
    catalog_properties,
    ensure_namespaces,
    namespace_locations,
    table_location,
)

BUCKETS = Buckets(bronze="bronze", silver="silver", gold="gold", datamart="datamart")
ICEBERG = IcebergSettings(rest_uri="http://iceberg-rest:8181", warehouse="s3://silver/warehouse")


class FakeCatalog:
    """Catalog tiruan: menyimpan namespace di dict, bisa disimulasikan race condition."""

    def __init__(self, existing: dict[str, dict[str, str]] | None = None) -> None:
        self.namespaces: dict[tuple[str, ...], dict[str, str]] = {
            (k,): dict(v) for k, v in (existing or {}).items()
        }
        self.created: list[tuple[str, ...]] = []
        self.race_on_create: dict[str, str] | None = None

    def load_namespace_properties(self, namespace: tuple[str, ...]) -> dict[str, str]:
        if namespace not in self.namespaces:
            raise NoSuchNamespaceError(str(namespace))
        return dict(self.namespaces[namespace])

    def create_namespace(self, namespace: tuple[str, ...], properties: dict[str, str]) -> None:
        if self.race_on_create is not None:
            # Proses lain membuat namespace yang sama tepat sebelum kita
            self.namespaces[namespace] = self.race_on_create
            raise NamespaceAlreadyExistsError(str(namespace))
        if namespace in self.namespaces:
            raise NamespaceAlreadyExistsError(str(namespace))
        self.namespaces[namespace] = dict(properties)
        self.created.append(namespace)


# --- namespace_locations ------------------------------------------------------------


def test_namespace_locations_point_to_own_buckets() -> None:
    assert namespace_locations(BUCKETS) == {
        "silver": "s3://silver/",
        "gold": "s3://gold/",
        "datamart": "s3://datamart/",
    }


def test_bronze_is_not_an_iceberg_namespace() -> None:
    # Bronze = raw Parquet/JSON, bukan tabel Iceberg
    assert "bronze" not in namespace_locations(BUCKETS)


def test_namespace_locations_follow_bucket_overrides() -> None:
    b = Buckets(bronze="rr-b", silver="rr-s", gold="rr-g", datamart="rr-d")
    assert namespace_locations(b)["gold"] == "s3://rr-g/"


# --- ensure_namespaces --------------------------------------------------------------


def test_creates_missing_namespaces_with_explicit_location() -> None:
    cat = FakeCatalog()
    report = ensure_namespaces(cat, namespace_locations(BUCKETS))
    assert cat.created == [("silver",), ("gold",), ("datamart",)]
    assert cat.namespaces[("gold",)] == {"location": "s3://gold/"}
    assert all(line.startswith("Dibuat") for line in report)


def test_idempotent_second_run_creates_nothing() -> None:
    cat = FakeCatalog()
    ensure_namespaces(cat, namespace_locations(BUCKETS))
    cat.created.clear()
    report = ensure_namespaces(cat, namespace_locations(BUCKETS))
    assert cat.created == []
    assert all(line.startswith("Sudah sesuai") for line in report)


@pytest.mark.parametrize("stored", ["s3://gold", "s3://gold/", "s3://gold//"])
def test_trailing_slash_differences_are_equal(stored: str) -> None:
    cat = FakeCatalog({"gold": {"location": stored}})
    ensure_namespaces(cat, {"gold": "s3://gold/"})
    assert cat.created == []


def test_existing_namespace_with_other_location_fails() -> None:
    cat = FakeCatalog({"gold": {"location": "s3://silver/warehouse/gold"}})
    with pytest.raises(NamespaceLocationError, match="gold"):
        ensure_namespaces(cat, {"gold": "s3://gold/"})
    # Tidak diubah diam-diam
    assert cat.namespaces[("gold",)] == {"location": "s3://silver/warehouse/gold"}


def test_existing_namespace_without_location_fails() -> None:
    cat = FakeCatalog({"silver": {"owner": "someone"}})
    with pytest.raises(NamespaceLocationError, match="None"):
        ensure_namespaces(cat, {"silver": "s3://silver/"})


def test_race_condition_create_conflict_is_verified() -> None:
    cat = FakeCatalog()
    cat.race_on_create = {"location": "s3://gold/"}
    report = ensure_namespaces(cat, {"gold": "s3://gold/"})
    assert report == ["Sudah sesuai: gold -> s3://gold/"]


def test_race_condition_with_wrong_location_fails() -> None:
    cat = FakeCatalog()
    cat.race_on_create = {"location": "s3://elsewhere/"}
    with pytest.raises(NamespaceLocationError):
        ensure_namespaces(cat, {"gold": "s3://gold/"})


def test_empty_mapping_is_noop() -> None:
    assert ensure_namespaces(FakeCatalog(), {}) == []


# --- table_location -----------------------------------------------------------------


@pytest.mark.parametrize("ns_location", ["s3://gold/", "s3://gold"])
def test_table_location_under_namespace(ns_location: str) -> None:
    assert table_location(ns_location, "user_features") == "s3://gold/user_features"


@pytest.mark.parametrize("table", ["", "a/b", ".", ".."])
def test_table_location_rejects_unsafe_names(table: str) -> None:
    with pytest.raises(ValueError, match="tidak valid"):
        table_location("s3://gold/", table)


# --- catalog_properties -------------------------------------------------------------


def test_catalog_properties_local_floci() -> None:
    env = {
        "AWS_ENDPOINT_URL": "http://floci:4566",
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_DEFAULT_REGION": "us-east-1",
    }
    props = catalog_properties(ICEBERG, env)
    assert props["type"] == "rest"
    assert props["uri"] == "http://iceberg-rest:8181"
    assert props["warehouse"] == "s3://silver/warehouse"
    assert props["s3.endpoint"] == "http://floci:4566"
    assert props["s3.path-style-access"] == "true"
    assert props["s3.access-key-id"] == "test"


def test_catalog_properties_aws_uses_credential_chain() -> None:
    # Tanpa endpoint & kredensial statis: tidak ada override, pakai IAM role/SSO
    props = catalog_properties(ICEBERG, {"AWS_DEFAULT_REGION": "ap-southeast-1"})
    assert props["s3.region"] == "ap-southeast-1"
    for key in ("s3.endpoint", "s3.path-style-access", "s3.access-key-id", "s3.secret-access-key"):
        assert key not in props


@pytest.mark.parametrize(
    "env",
    [
        {"AWS_ACCESS_KEY_ID": "test"},  # secret hilang
        {"AWS_SECRET_ACCESS_KEY": "test"},  # key id hilang
        {"AWS_ACCESS_KEY_ID": " ", "AWS_SECRET_ACCESS_KEY": "test"},  # key id kosong
    ],
)
def test_catalog_properties_partial_credentials_ignored(env: dict[str, str]) -> None:
    props = catalog_properties(ICEBERG, env)
    assert "s3.access-key-id" not in props
    assert "s3.secret-access-key" not in props


def test_catalog_properties_blank_endpoint_means_aws() -> None:
    assert "s3.endpoint" not in catalog_properties(ICEBERG, {"AWS_ENDPOINT_URL": "  "})
