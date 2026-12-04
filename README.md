# recommendation-engine

Local development stack for the recommendation engine. Telemetry from the eSIM, Travel Planner
and e-Visa apps flows into Kafka. It then lands in an S3 medallion layout (Bronze → Silver →
Gold → Datamart), where the Silver and Gold layers are Iceberg tables, and is queried with DuckDB.
The stack mirrors the production architecture so code can move to AWS with configuration changes only.

| Concern        | Local (this repo)                         | Production                        |
| -------------- | ----------------------------------------- | --------------------------------- |
| Event stream   | Apache Kafka 3.9 (KRaft)                  | Confluent Cloud (+ Flink)         |
| Object storage | Floci (S3 emulator)                       | Amazon S3                         |
| Table catalog  | Iceberg REST catalog (SQLite)             | AWS Glue Data Catalog             |
| Query engine   | DuckDB                                    | Amazon Athena                     |
| Models         | —                                         | Amazon SageMaker                  |

> **Status:** Milestone 1 (local infrastructure) is complete. Data contracts, producers,
> consumers and medallion transforms are **not** implemented yet.

## Prerequisites

- Windows with WSL2 (or Linux), Docker Desktop
- VS Code with the **Dev Containers** extension

## Quickstart

1. Open the repo in VS Code and run **Dev Containers: Reopen in Container**.
   This starts every service and installs the tooling. The first build takes a few minutes.
2. In the container terminal, run the end-to-end check:

   ```bash
   python src/smoke_test.py
   ```

   It passes when it prints
   `Semua komponen tersambung: Kafka -> Floci S3 -> Iceberg catalog -> DuckDB`.
   That means all components are connected.

To wipe all local data and start from an empty state, run this **from WSL** (not inside the container):

```bash
scripts/reset.sh   # asks you to type 'reset' before deleting the data volumes
```

## What the stack provides

- **Kafka topics.** `telemetry.{esim,travel,visa}.v1`, each with a `.dlq` dead-letter topic.
  Topics are defined as code in [infra/kafka/topics.txt](infra/kafka/topics.txt) and auto-creation is disabled.
- **S3 buckets.** `bronze`, `silver`, `gold`, `datamart`.
- **Iceberg namespaces.** `silver`, `gold`, `datamart`, each stored in its own bucket.
- **Local endpoints** (bound to `127.0.0.1` only):
  - Kafka: `localhost:9094`
  - S3: `http://localhost:4566`
  - Iceberg REST: `http://localhost:8181`

Kafka, S3 and the catalog keep their data in Docker volumes, so it survives restarts.

## Development

Run these inside the container:

```bash
ruff check .              # lint
ruff format .             # format
mypy                      # strict type check
pytest -q                 # unit tests
uv run pre-commit install # optional: run the checks on every commit
```

Dependencies are managed with [uv](https://docs.astral.sh/uv/) (`pyproject.toml` + `uv.lock`).
After you change dependencies, the `Dockerfile` or `docker-compose.yml`, run **Dev Containers: Rebuild Container**.

Configuration comes from environment variables; see [.env.example](.env.example).
All data in this repo is synthetic. Never commit credentials or real data.

## Repository layout

```
src/recsys/        config, topic definitions, Iceberg catalog helpers
src/smoke_test.py  end-to-end check: Kafka -> S3 -> Iceberg -> DuckDB
infra/             Kafka topic setup, container helper scripts
scripts/           reset.sh, event registry builder
tests/             unit tests
```

## More detail

[ARSITEKTUR-LOKAL.txt](ARSITEKTUR-LOKAL.txt) covers the architecture, component details,
persistence rules, the local vs. production mapping and troubleshooting. It is written in Indonesian.
