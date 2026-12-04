"""
Smoke test stack lokal: Kafka -> S3 (Floci) -> Iceberg REST catalog -> DuckDB.

Jalankan DI DALAM devcontainer:  python src/smoke_test.py
(butuh PYTHONPATH=/workspace/src, sudah diset di image). Exit code 0 = lulus.

Alur (semua data sintetis):
  [0/4] Infra   : semua topic (topics.txt), 4 bucket medallion, namespace Iceberg + location
  [1/4] Kafka   : kirim N event uji lalu baca balik
  [2/4] S3      : tulis event sebagai Parquet ke s3://<bronze>/smoke/
  [3/4] DuckDB  : agregasi Parquet langsung dari S3
  [4/4] Iceberg : tulis 1 baris hasil agregasi via PyIceberg -> baca via DuckDB ATTACH
  Bersih-bersih (selalu, juga saat gagal): purge tabel uji (catalog + file data/metadata),
  hapus prefix smoke/ di bronze & di warehouse, lalu pastikan kedua prefix kosong.
  Floci & Kafka persisten, jadi test tidak boleh meninggalkan sisa.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import uuid
from typing import TYPE_CHECKING, Any

import boto3
import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from botocore.config import Config
from confluent_kafka import Consumer, KafkaError, Message, Producer
from confluent_kafka.admin import AdminClient

from recsys.config import Settings
from recsys.iceberg import SMOKE_NAMESPACE, load_catalog_from_env, namespace_locations
from recsys.topics import SMOKE_TEST, all_topics

if TYPE_CHECKING:
    from pyiceberg.catalog import Catalog

N = 5
# ID unik per run, supaya pesan dari run sebelumnya (topic tetap ada) tidak ikut terhitung
RUN_ID = uuid.uuid4().hex[:8]
SMOKE_PREFIX = "smoke/"
TABLE_NAME_RE = re.compile(r"t_[0-9a-f]{8}")


def sql_literal(value: str) -> str:
    """String literal SQL dengan escape kutip tunggal."""
    return "'" + value.replace("'", "''") + "'"


def split_s3_uri(uri: str) -> tuple[str, str]:
    """'s3://bucket/a/b' -> ('bucket', 'a/b')."""
    if not uri.startswith("s3://"):
        raise ValueError(f"Bukan URI S3: {uri!r}")
    bucket, _, key = uri[len("s3://") :].partition("/")
    return bucket, key


def list_keys(s3: Any, bucket: str, prefix: str) -> list[str]:
    keys: list[str] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys.extend(obj["Key"] for obj in page.get("Contents", []))
    return keys


def delete_prefix(s3: Any, bucket: str, prefix: str) -> int:
    """Hapus semua objek di bawah prefix (satu per satu: sedikit objek, kompatibel emulator)."""
    if not prefix.endswith("/"):
        raise ValueError(
            f"Prefix harus diakhiri '/', supaya tidak menghapus terlalu luas: {prefix!r}"
        )
    keys = list_keys(s3, bucket, prefix)
    for key in keys:
        s3.delete_object(Bucket=bucket, Key=key)
    return len(keys)


# --- Langkah --------------------------------------------------------------------------


def check_infra(settings: Settings, s3: Any, catalog: Catalog) -> None:
    print("[0/4] Infra: topic, bucket, namespace Iceberg ...")
    admin = AdminClient({"bootstrap.servers": settings.kafka_bootstrap_servers})
    existing = set(admin.list_topics(timeout=15).topics)
    missing_topics = sorted({t.name for t in all_topics()} - existing)
    assert not missing_topics, f"Topic belum dibuat init-kafka: {missing_topics}"

    b = settings.buckets
    for bucket in (b.bronze, b.silver, b.gold, b.datamart):
        s3.head_bucket(Bucket=bucket)  # ClientError (404) jika belum dibuat init-s3

    for name, expected in namespace_locations(b).items():
        props = catalog.load_namespace_properties((name,))
        actual = props.get("location", "")
        assert actual.rstrip("/") == expected.rstrip("/"), (
            f"Namespace {name!r}: location {actual!r}, seharusnya {expected!r}"
        )
    print(f"      OK, {len(all_topics())} topic, 4 bucket, {len(namespace_locations(b))} namespace")


def kafka_roundtrip(settings: Settings) -> list[dict[str, Any]]:
    topic = SMOKE_TEST.name
    print(f"[1/4] Kafka di {settings.kafka_bootstrap_servers} (run {RUN_ID}) ...")
    producer = Producer({"bootstrap.servers": settings.kafka_bootstrap_servers})
    delivery_errors: list[str] = []

    def on_delivery(err: KafkaError | None, _msg: Message) -> None:
        # Auto-create topic dimatikan: topic yang belum dibuat init-kafka muncul di sini
        if err is not None:
            delivery_errors.append(str(err))

    for i in range(N):
        producer.produce(
            topic,
            json.dumps({"run_id": RUN_ID, "id": i, "amount": i * 10}).encode(),
            on_delivery=on_delivery,
        )
    remaining = producer.flush(15)
    assert remaining == 0, f"{remaining} pesan gagal terkirim"
    assert not delivery_errors, f"Gagal kirim ke topic {topic!r}: {delivery_errors[0]}"

    consumer = Consumer(
        {
            "bootstrap.servers": settings.kafka_bootstrap_servers,
            "group.id": f"smoke-{RUN_ID}",
            "auto.offset.reset": "earliest",
        }
    )
    consumer.subscribe([topic])
    rows: list[dict[str, Any]] = []
    deadline = time.time() + 30
    try:
        while len(rows) < N and time.time() < deadline:
            msg = consumer.poll(1.0)
            if msg is None or msg.error():
                continue
            value = msg.value()
            if value is None:  # tombstone / pesan kosong
                continue
            record = json.loads(value)
            if record.get("run_id") == RUN_ID:  # abaikan sisa run sebelumnya
                rows.append(record)
    finally:
        consumer.close()
    assert len(rows) == N, f"Hanya menerima {len(rows)}/{N} pesan dari Kafka"
    print(f"      OK, {len(rows)} pesan diterima")
    return rows


def write_bronze(settings: Settings, s3: Any, rows: list[dict[str, Any]]) -> str:
    key = f"{SMOKE_PREFIX}{RUN_ID}.parquet"
    uri = f"s3://{settings.buckets.bronze}/{key}"
    print(f"[2/4] Upload parquet ke {uri} ...")
    buf = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), buf)
    s3.put_object(Bucket=settings.buckets.bronze, Key=key, Body=buf.getvalue())
    print("      OK")
    return uri


def duckdb_connect(settings: Settings) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    endpoint = settings.aws_endpoint_url or ""
    if endpoint:  # mode lokal (Floci)
        host = endpoint.split("://", 1)[-1]
        con.execute(f"""
            CREATE SECRET floci (
                TYPE s3,
                KEY_ID '{os.environ["AWS_ACCESS_KEY_ID"]}',
                SECRET '{os.environ["AWS_SECRET_ACCESS_KEY"]}',
                ENDPOINT '{host}',
                URL_STYLE 'path',
                USE_SSL {str(endpoint.startswith("https")).lower()},
                REGION '{settings.aws_region}'
            )
        """)
    return con


def duckdb_aggregate(con: duckdb.DuckDBPyConnection, uri: str) -> tuple[int, int]:
    print("[3/4] Query Parquet dengan DuckDB ...")
    # Path dikirim sebagai parameter (bukan disusun ke string SQL)
    result = con.execute(
        "SELECT COUNT(*) AS n, SUM(amount) AS total FROM read_parquet(?)", [uri]
    ).fetchone()
    assert result is not None, "Query DuckDB tidak mengembalikan baris"
    n, total = int(result[0]), int(result[1])
    expected_total = sum(i * 10 for i in range(N))
    assert (n, total) == (N, expected_total), f"Hasil tidak sesuai: n={n}, total={total}"
    print(f"      OK, n={n}, total={total}")
    return n, total


def iceberg_roundtrip(
    settings: Settings,
    catalog: Catalog,
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    n: int,
    total: int,
) -> str:
    """Buat tabel uji, tulis 1 baris (PyIceberg), baca via DuckDB ATTACH. Return lokasi tabel."""
    identifier = f"{SMOKE_NAMESPACE}.{table_name}"
    print(f"[4/4] Iceberg: tulis {identifier} via PyIceberg, baca via DuckDB ATTACH ...")
    # Namespace smoke boleh di bawah warehouse default (tanpa location eksplisit)
    catalog.create_namespace_if_not_exists((SMOKE_NAMESPACE,))
    row = pa.Table.from_pylist(
        [{"run_id": RUN_ID, "n_events": n, "total_amount": total}],
        schema=pa.schema(
            [("run_id", pa.string()), ("n_events", pa.int64()), ("total_amount", pa.int64())]
        ),
    )
    table = catalog.create_table(identifier, schema=row.schema)
    location = str(table.location())
    table.append(row)

    # ATTACH tidak menerima parameter prepared statement: nilai berasal dari config yang sudah
    # divalidasi (IcebergSettings) dan di-escape sebagai literal.
    con.execute(
        f"ATTACH {sql_literal(settings.iceberg.warehouse)} AS lake "
        f"(TYPE iceberg, ENDPOINT {sql_literal(settings.iceberg.rest_uri)}, "
        "AUTHORIZATION_TYPE 'none')"
    )
    # Identifier SQL tidak bisa diparameterkan: nama tabel divalidasi ketat lebih dulu.
    assert TABLE_NAME_RE.fullmatch(table_name), f"Nama tabel uji tidak valid: {table_name!r}"
    query = f'SELECT run_id, n_events, total_amount FROM lake."{SMOKE_NAMESPACE}"."{table_name}"'  # noqa: S608
    result = con.execute(query).fetchall()
    con.execute("DETACH lake")
    assert result == [(RUN_ID, n, total)], f"Isi tabel Iceberg tidak sesuai: {result}"
    print(f"      OK, 1 baris terbaca dari {location}")
    return location


def cleanup(
    settings: Settings,
    s3: Any,
    catalog: Catalog | None,
    table_name: str,
    table_location: str | None,
) -> list[str]:
    """Hapus semua jejak smoke test. Return daftar masalah (kosong = bersih)."""
    from pyiceberg.exceptions import NamespaceNotEmptyError, NoSuchNamespaceError, NoSuchTableError

    problems: list[str] = []
    if catalog is not None:
        # Purge semua tabel di namespace smoke (termasuk sisa run lama yang gagal):
        # purgeRequested=true -> catalog menghapus entri DAN file data/metadata di S3.
        try:
            identifiers = catalog.list_tables((SMOKE_NAMESPACE,))
        except NoSuchNamespaceError:
            identifiers = []
        for ident in identifiers:
            try:
                catalog.purge_table(ident)
            except NoSuchTableError:
                pass
            except Exception as exc:  # lanjut: file tetap dihapus lewat prefix di bawah
                problems.append(f"purge {'.'.join(ident)} gagal: {exc}")
        try:
            catalog.drop_namespace((SMOKE_NAMESPACE,))
        except NoSuchNamespaceError:
            pass
        except NamespaceNotEmptyError as exc:
            problems.append(f"namespace {SMOKE_NAMESPACE!r} tidak kosong: {exc}")

    # Prefix smoke/ di warehouse: induk dari lokasi tabel (atau tebakan dari warehouse default
    # jika tabel belum sempat dibuat), plus prefix smoke/ di bronze.
    if table_location:
        wh_bucket, table_key = split_s3_uri(table_location.rstrip("/"))
        wh_prefix = table_key.rsplit("/", 1)[0] + "/"
    else:
        wh_bucket, wh_path = split_s3_uri(settings.iceberg.warehouse)
        wh_prefix = (f"{wh_path}/" if wh_path else "") + SMOKE_PREFIX
    targets = [(settings.buckets.bronze, SMOKE_PREFIX), (wh_bucket, wh_prefix)]
    for bucket, prefix in targets:
        try:
            delete_prefix(s3, bucket, prefix)
            leftover = list_keys(s3, bucket, prefix)
        except Exception as exc:
            problems.append(f"bersih-bersih s3://{bucket}/{prefix} gagal: {exc}")
            continue
        if leftover:
            problems.append(f"s3://{bucket}/{prefix} belum kosong: {leftover[:5]}")
    return problems


def main() -> int:
    settings = Settings.from_env()
    # boto3 otomatis membaca AWS_ENDPOINT_URL dari environment
    s3 = boto3.client("s3", config=Config(s3={"addressing_style": "path"}))
    table_name = f"t_{RUN_ID}"
    catalog: Catalog | None = None
    table_location: str | None = None
    ok = False
    try:
        catalog = load_catalog_from_env()
        check_infra(settings, s3, catalog)
        rows = kafka_roundtrip(settings)
        uri = write_bronze(settings, s3, rows)
        con = duckdb_connect(settings)
        n, total = duckdb_aggregate(con, uri)
        table_location = iceberg_roundtrip(settings, catalog, con, table_name, n, total)
        ok = True
    finally:
        print("Bersih-bersih: purge tabel uji + hapus prefix smoke/ ...")
        problems = cleanup(settings, s3, catalog, table_name, table_location)
        for p in problems:
            print(f"      MASALAH: {p}", file=sys.stderr)
        if not problems:
            print("      OK, prefix smoke/ kosong di bronze & warehouse")
    if ok and not problems:
        print("\nSemua komponen tersambung: Kafka -> Floci S3 -> Iceberg catalog -> DuckDB")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
