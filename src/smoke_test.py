"""
Smoke test stack lokal: Kafka -> S3 (Floci) -> DuckDB.
Jalankan DI DALAM devcontainer:  python src/smoke_test.py
Data yang dipakai sintetis (dummy), bukan data asli.
"""
import io
import json
import os
import time
import uuid

import boto3
import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from botocore.config import Config
from confluent_kafka import Consumer, Producer

BOOTSTRAP = os.environ["KAFKA_BOOTSTRAP_SERVERS"]
BUCKET = os.environ.get("S3_BUCKET_RAW", "raw-data")
TOPIC = "smoke-test"
N = 5
# ID unik per run, supaya pesan dari run sebelumnya (topic tetap ada) tidak ikut terhitung
RUN_ID = uuid.uuid4().hex[:8]

# 1) Kafka: kirim lalu baca balik pesan dummy
print(f"[1/3] Kafka di {BOOTSTRAP} (run {RUN_ID}) ...")
producer = Producer({"bootstrap.servers": BOOTSTRAP})
for i in range(N):
    producer.produce(TOPIC, json.dumps({"run_id": RUN_ID, "id": i, "amount": i * 10}).encode())
remaining = producer.flush(15)
assert remaining == 0, f"{remaining} pesan gagal terkirim"

consumer = Consumer({
    "bootstrap.servers": BOOTSTRAP,
    "group.id": f"smoke-{RUN_ID}",
    "auto.offset.reset": "earliest",
})
consumer.subscribe([TOPIC])
rows, deadline = [], time.time() + 30
while len(rows) < N and time.time() < deadline:
    msg = consumer.poll(1.0)
    if msg is None or msg.error():
        continue
    record = json.loads(msg.value())
    if record.get("run_id") == RUN_ID:  # abaikan sisa run sebelumnya
        rows.append(record)
consumer.close()
assert len(rows) == N, f"Hanya menerima {len(rows)}/{N} pesan dari Kafka"
print(f"      OK, {len(rows)} pesan diterima")

# 2) S3 (Floci): tulis parquet
# boto3 otomatis membaca AWS_ENDPOINT_URL dari environment
key = f"smoke/{RUN_ID}.parquet"
print(f"[2/3] Upload parquet ke s3://{BUCKET}/{key} ...")
s3 = boto3.client("s3", config=Config(s3={"addressing_style": "path"}))
buf = io.BytesIO()
pq.write_table(pa.Table.from_pylist(rows), buf)
s3.put_object(Bucket=BUCKET, Key=key, Body=buf.getvalue())
print("      OK")

# 3) DuckDB: query parquet langsung dari S3
# Catatan: extension httpfs di-download otomatis saat pertama kali dipakai (butuh internet)
print("[3/3] Query dengan DuckDB ...")
con = duckdb.connect()
endpoint = os.environ.get("AWS_ENDPOINT_URL", "")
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
            REGION '{os.environ.get("AWS_DEFAULT_REGION", "us-east-1")}'
        )
    """)
n, total = con.execute(
    f"SELECT COUNT(*) AS n, SUM(amount) AS total FROM read_parquet('s3://{BUCKET}/{key}')"
).fetchone()
expected_total = sum(i * 10 for i in range(N))
assert (n, total) == (N, expected_total), f"Hasil tidak sesuai: n={n}, total={total}"
print(f"      OK, n={n}, total={total}")

print("\nSemua komponen tersambung: Kafka -> Floci S3 -> DuckDB")
