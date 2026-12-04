"""
Konfigurasi aplikasi dari environment variable.

Lokal vs AWS hanya dibedakan lewat env (lihat .env.example):
- AWS_ENDPOINT_URL diisi  -> emulator lokal (Floci); kosong/tidak ada -> AWS asli.
- KAFKA_BOOTSTRAP_SERVERS -> kafka:9092 (lokal) atau bootstrap Confluent Cloud.
- MOCK_GEMINI=true        -> pipeline jalan tanpa GEMINI_API_KEY (respons tiruan).

Nilai rahasia (kredensial, API key) tidak pernah punya default di kode.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

# Aturan nama bucket S3 (disederhanakan): 3-63 karakter, huruf kecil/angka/titik/strip,
# diawali dan diakhiri huruf/angka.
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


class ConfigError(ValueError):
    """Environment variable hilang atau nilainya tidak valid."""


def parse_bool(name: str, raw: str | None, *, default: bool) -> bool:
    """Parse boolean secara ketat: nilai yang tidak dikenal dianggap error, bukan False."""
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} harus salah satu dari {sorted(_TRUE | _FALSE)}, bukan {raw!r}")


def _optional(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def _required(env: Mapping[str, str], name: str) -> str:
    value = _optional(env, name)
    if value is None:
        raise ConfigError(f"Environment variable {name} wajib diisi")
    return value


def _bucket(env: Mapping[str, str], name: str, default: str) -> str:
    value = _optional(env, name) or default
    if not _BUCKET_RE.fullmatch(value) or ".." in value:
        raise ConfigError(f"{name}={value!r} bukan nama bucket S3 yang valid")
    return value


@dataclass(frozen=True)
class Buckets:
    """Bucket medallion. Nama bisa beda per environment (nama bucket S3 unik global)."""

    bronze: str  # raw: Parquet/JSON apa adanya dari Kafka
    silver: str  # Iceberg: tervalidasi, dedup, bertipe
    gold: str  # Iceberg: fitur per user (join CIF / customer dimension)
    datamart: str  # snapshot training yang dipin

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Buckets:
        buckets = cls(
            bronze=_bucket(env, "S3_BUCKET_BRONZE", "bronze"),
            silver=_bucket(env, "S3_BUCKET_SILVER", "silver"),
            gold=_bucket(env, "S3_BUCKET_GOLD", "gold"),
            datamart=_bucket(env, "S3_BUCKET_DATAMART", "datamart"),
        )
        names = [buckets.bronze, buckets.silver, buckets.gold, buckets.datamart]
        if len(set(names)) != len(names):
            raise ConfigError(f"Bucket medallion harus berbeda satu sama lain, bukan {names}")
        return buckets


_WAREHOUSE_RE = re.compile(r"^s3://(?P<bucket>[^/]+)(?P<path>(/[^/]+)*)$")


@dataclass(frozen=True)
class IcebergSettings:
    """
    Iceberg REST catalog. Lokal: container iceberg-rest; production: endpoint Iceberg REST
    milik AWS Glue Data Catalog (ganti URI + auth lewat env).
    """

    rest_uri: str
    # Lokasi default tabel yang namespace-nya tidak punya "location" (hanya namespace smoke).
    # Namespace silver/gold/datamart WAJIB punya location eksplisit (lihat recsys.iceberg_init).
    warehouse: str

    @classmethod
    def from_env(cls, env: Mapping[str, str], buckets: Buckets) -> IcebergSettings:
        rest_uri = (_optional(env, "ICEBERG_REST_URI") or "http://iceberg-rest:8181").rstrip("/")
        if not rest_uri.startswith(("http://", "https://")):
            raise ConfigError(
                f"ICEBERG_REST_URI harus diawali http:// atau https://, bukan {rest_uri!r}"
            )
        warehouse = (
            _optional(env, "ICEBERG_WAREHOUSE") or f"s3://{buckets.silver}/warehouse"
        ).rstrip("/")
        match = _WAREHOUSE_RE.fullmatch(warehouse)
        if match is None or not _BUCKET_RE.fullmatch(match["bucket"]) or ".." in match["bucket"]:
            raise ConfigError(
                f"ICEBERG_WAREHOUSE harus berbentuk s3://<bucket>[/path], bukan {warehouse!r}"
            )
        return cls(rest_uri=rest_uri, warehouse=warehouse)


@dataclass(frozen=True)
class Settings:
    kafka_bootstrap_servers: str
    aws_region: str
    aws_endpoint_url: str | None
    buckets: Buckets
    iceberg: IcebergSettings
    mock_gemini: bool
    # repr=False: API key tidak ikut tercetak di log/traceback
    gemini_api_key: str | None = field(default=None, repr=False)

    @property
    def is_local(self) -> bool:
        """True jika memakai emulator S3 lokal (Floci)."""
        return self.aws_endpoint_url is not None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        mock_gemini = parse_bool("MOCK_GEMINI", env.get("MOCK_GEMINI"), default=True)
        gemini_api_key = _optional(env, "GEMINI_API_KEY")
        if not mock_gemini and gemini_api_key is None:
            raise ConfigError("GEMINI_API_KEY wajib diisi jika MOCK_GEMINI=false")
        buckets = Buckets.from_env(env)
        return cls(
            kafka_bootstrap_servers=_required(env, "KAFKA_BOOTSTRAP_SERVERS"),
            aws_region=_optional(env, "AWS_DEFAULT_REGION") or "us-east-1",
            aws_endpoint_url=_optional(env, "AWS_ENDPOINT_URL"),
            buckets=buckets,
            iceberg=IcebergSettings.from_env(env, buckets),
            mock_gemini=mock_gemini,
            gemini_api_key=gemini_api_key,
        )
