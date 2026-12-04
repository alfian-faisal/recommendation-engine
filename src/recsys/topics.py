"""
Nama topic Kafka (kontrak antara producer, consumer, dan infra).

Infra lokal membuat topic dari infra/kafka/topics.txt; tests/test_topics.py memastikan
daftar di sini sama persis dengan file itu. Di Confluent Cloud topic dibuat lewat IaC
(auto-create mati), jadi nama di sini juga acuan saat deploy.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

DLQ_SUFFIX = ".dlq"


class App(StrEnum):
    """Aplikasi sumber telemetry."""

    ESIM = "esim"
    TRAVEL = "travel"  # Travel Planner (OtterWay)
    VISA = "visa"  # e-Visa: schema masih ASUMSI SINTETIS (belum ada sumber telemetry asli)


@dataclass(frozen=True)
class TopicSpec:
    name: str
    partitions: int
    retention_ms: int


_DAY_MS = 24 * 60 * 60 * 1000
TELEMETRY_PARTITIONS = 3
TELEMETRY_RETENTION_MS = 7 * _DAY_MS
DLQ_PARTITIONS = 1
DLQ_RETENTION_MS = 30 * _DAY_MS

SMOKE_TEST = TopicSpec("smoke-test", partitions=1, retention_ms=60 * 60 * 1000)


def telemetry_topic(app: App) -> str:
    return f"telemetry.{app.value}.v1"


def dlq_topic(topic: str) -> str:
    if topic.endswith(DLQ_SUFFIX):
        raise ValueError(f"{topic!r} sudah merupakan DLQ; DLQ dari DLQ tidak didukung")
    return topic + DLQ_SUFFIX


def all_topics() -> list[TopicSpec]:
    """Semua topic yang harus ada, dalam urutan yang sama dengan infra/kafka/topics.txt."""
    specs: list[TopicSpec] = []
    for app in App:
        topic = telemetry_topic(app)
        specs.append(TopicSpec(topic, TELEMETRY_PARTITIONS, TELEMETRY_RETENTION_MS))
        specs.append(TopicSpec(dlq_topic(topic), DLQ_PARTITIONS, DLQ_RETENTION_MS))
    specs.append(SMOKE_TEST)
    return specs
