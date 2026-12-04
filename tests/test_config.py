"""Edge case untuk recsys.config. Semua nilai sintetis (tidak ada kredensial asli)."""

from __future__ import annotations

import pytest

from recsys.config import Buckets, ConfigError, IcebergSettings, Settings, parse_bool

BASE = {"KAFKA_BOOTSTRAP_SERVERS": "kafka:9092"}
FAKE_KEY = "fake-key-for-tests"


def settings(**overrides: str) -> Settings:
    return Settings.from_env({**BASE, **overrides})


# --- parse_bool -------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " True ", "yes", "on"])
def test_parse_bool_true_variants(raw: str) -> None:
    assert parse_bool("X", raw, default=False) is True


@pytest.mark.parametrize("raw", ["0", "false", "False", "no", "OFF"])
def test_parse_bool_false_variants(raw: str) -> None:
    assert parse_bool("X", raw, default=True) is False


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_parse_bool_missing_or_blank_uses_default(raw: str | None) -> None:
    assert parse_bool("X", raw, default=True) is True
    assert parse_bool("X", raw, default=False) is False


@pytest.mark.parametrize("raw", ["ture", "2", "y", "enabled", "-1"])
def test_parse_bool_rejects_unknown_values(raw: str) -> None:
    # Typo tidak boleh diam-diam dianggap False (mis. mematikan mock lalu memanggil API asli)
    with pytest.raises(ConfigError, match="X"):
        parse_bool("X", raw, default=True)


# --- Settings.from_env ------------------------------------------------------------


def test_defaults_mock_gemini_on_without_api_key() -> None:
    s = settings()
    assert s.mock_gemini is True
    assert s.gemini_api_key is None
    assert s.aws_region == "us-east-1"
    assert s.buckets == Buckets(bronze="bronze", silver="silver", gold="gold", datamart="datamart")


def test_missing_bootstrap_servers_is_error() -> None:
    with pytest.raises(ConfigError, match="KAFKA_BOOTSTRAP_SERVERS"):
        Settings.from_env({})


def test_blank_bootstrap_servers_is_error() -> None:
    with pytest.raises(ConfigError, match="KAFKA_BOOTSTRAP_SERVERS"):
        Settings.from_env({"KAFKA_BOOTSTRAP_SERVERS": "   "})


def test_real_gemini_requires_api_key() -> None:
    with pytest.raises(ConfigError, match="GEMINI_API_KEY"):
        settings(MOCK_GEMINI="false")


def test_real_gemini_blank_api_key_is_error() -> None:
    with pytest.raises(ConfigError, match="GEMINI_API_KEY"):
        settings(MOCK_GEMINI="false", GEMINI_API_KEY="  ")


def test_real_gemini_with_api_key() -> None:
    s = settings(MOCK_GEMINI="false", GEMINI_API_KEY=FAKE_KEY)
    assert s.mock_gemini is False
    assert s.gemini_api_key == FAKE_KEY


def test_api_key_not_in_repr() -> None:
    s = settings(GEMINI_API_KEY=FAKE_KEY)
    assert FAKE_KEY not in repr(s)


@pytest.mark.parametrize(
    ("endpoint", "is_local"),
    [("http://floci:4566", True), ("", False), ("   ", False), (None, False)],
)
def test_is_local_follows_endpoint(endpoint: str | None, is_local: bool) -> None:
    env = dict(BASE)
    if endpoint is not None:
        env["AWS_ENDPOINT_URL"] = endpoint
    assert Settings.from_env(env).is_local is is_local


def test_settings_are_immutable() -> None:
    s = settings()
    with pytest.raises(AttributeError):
        s.mock_gemini = False  # type: ignore[misc]


# --- Buckets ----------------------------------------------------------------------


def test_bucket_override_from_env() -> None:
    s = settings(S3_BUCKET_BRONZE="rr-dev-bronze", S3_BUCKET_GOLD="rr-dev-gold")
    assert s.buckets.bronze == "rr-dev-bronze"
    assert s.buckets.gold == "rr-dev-gold"
    assert s.buckets.silver == "silver"


def test_blank_bucket_falls_back_to_default() -> None:
    assert settings(S3_BUCKET_SILVER="  ").buckets.silver == "silver"


@pytest.mark.parametrize(
    "name",
    [
        "ab",  # terlalu pendek (<3)
        "a" * 64,  # terlalu panjang (>63)
        "Bronze",  # huruf besar
        "bronze_raw",  # underscore
        "-bronze",  # diawali strip
        "bronze.",  # diakhiri titik
        "bro..nze",  # titik ganda
        "s3://bronze",  # skema/URL, bukan nama bucket
    ],
)
def test_invalid_bucket_name_is_error(name: str) -> None:
    with pytest.raises(ConfigError, match="S3_BUCKET_BRONZE"):
        settings(S3_BUCKET_BRONZE=name)


@pytest.mark.parametrize("name", ["abc", "a" * 63, "rr-dev.bronze-01"])
def test_valid_bucket_name_boundaries(name: str) -> None:
    assert settings(S3_BUCKET_BRONZE=name).buckets.bronze == name


def test_duplicate_bucket_names_are_error() -> None:
    # Silver dan gold menunjuk bucket yang sama -> data antar layer tercampur
    with pytest.raises(ConfigError, match="berbeda"):
        settings(S3_BUCKET_SILVER="lake", S3_BUCKET_GOLD="lake")


# --- Iceberg ----------------------------------------------------------------------


def test_iceberg_defaults() -> None:
    assert settings().iceberg == IcebergSettings(
        rest_uri="http://iceberg-rest:8181", warehouse="s3://silver/warehouse"
    )


def test_iceberg_default_warehouse_follows_silver_bucket() -> None:
    s = settings(S3_BUCKET_SILVER="rr-dev-silver")
    assert s.iceberg.warehouse == "s3://rr-dev-silver/warehouse"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("s3://silver/warehouse", "s3://silver/warehouse"),
        ("s3://silver/warehouse/", "s3://silver/warehouse"),  # garis miring akhir dibuang
        ("s3://lake", "s3://lake"),  # root bucket
        ("s3://lake/a/b", "s3://lake/a/b"),
    ],
)
def test_iceberg_warehouse_from_env(raw: str, expected: str) -> None:
    assert settings(ICEBERG_WAREHOUSE=raw).iceberg.warehouse == expected


@pytest.mark.parametrize(
    "raw",
    [
        "silver/warehouse",  # tanpa skema
        "s3a://silver/warehouse",  # skema Hadoop, bukan s3://
        "https://silver/warehouse",
        "s3:///warehouse",  # bucket kosong
        "s3://Silver/warehouse",  # bucket huruf besar
        "s3://silver//warehouse",  # segmen path kosong
    ],
)
def test_iceberg_invalid_warehouse_is_error(raw: str) -> None:
    with pytest.raises(ConfigError, match="ICEBERG_WAREHOUSE"):
        settings(ICEBERG_WAREHOUSE=raw)


def test_iceberg_rest_uri_trailing_slash_removed() -> None:
    assert settings(ICEBERG_REST_URI="http://localhost:8181/").iceberg.rest_uri == (
        "http://localhost:8181"
    )


@pytest.mark.parametrize("raw", ["iceberg-rest:8181", "ftp://x", "localhost"])
def test_iceberg_invalid_rest_uri_is_error(raw: str) -> None:
    with pytest.raises(ConfigError, match="ICEBERG_REST_URI"):
        settings(ICEBERG_REST_URI=raw)
