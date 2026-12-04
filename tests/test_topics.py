"""Kontrak topic: kode (recsys.topics) dan infra (infra/kafka/topics.txt) tidak boleh beda."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from recsys.topics import (
    DLQ_SUFFIX,
    App,
    TopicSpec,
    all_topics,
    dlq_topic,
    telemetry_topic,
)

TOPICS_FILE = Path(__file__).resolve().parents[1] / "infra" / "kafka" / "topics.txt"
# Karakter yang diizinkan Kafka untuk nama topic, maks. 249 karakter
KAFKA_TOPIC_RE = re.compile(r"^[a-zA-Z0-9._-]{1,249}$")


def parse_topics_file(text: str) -> list[TopicSpec]:
    specs = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 3:
            raise ValueError(f"baris {lineno}: butuh 3 kolom, dapat {len(parts)}: {raw!r}")
        name, partitions, retention = parts
        specs.append(TopicSpec(name, int(partitions), int(retention)))
    return specs


def test_infra_file_matches_code() -> None:
    assert parse_topics_file(TOPICS_FILE.read_text(encoding="utf-8")) == all_topics()


def test_topic_names_are_valid_and_unique() -> None:
    names = [t.name for t in all_topics()]
    assert len(names) == len(set(names))
    for name in names:
        assert KAFKA_TOPIC_RE.fullmatch(name), name
        assert name not in {".", ".."}


def test_partitions_and_retention_positive() -> None:
    for t in all_topics():
        assert t.partitions >= 1, t
        assert t.retention_ms > 0, t


def test_every_app_has_topic_and_dlq() -> None:
    names = {t.name for t in all_topics()}
    for app in App:
        topic = telemetry_topic(app)
        assert topic in names
        assert dlq_topic(topic) in names


def test_dlq_retention_not_shorter_than_source() -> None:
    # Event invalid harus tetap ada setidaknya selama event aslinya, supaya bisa di-replay
    by_name = {t.name: t for t in all_topics()}
    for app in App:
        topic = telemetry_topic(app)
        assert by_name[dlq_topic(topic)].retention_ms >= by_name[topic].retention_ms


def test_dlq_of_dlq_is_rejected() -> None:
    with pytest.raises(ValueError, match="DLQ"):
        dlq_topic("telemetry.esim.v1" + DLQ_SUFFIX)


# --- Parser file infra (edge case) ------------------------------------------------


def test_parser_ignores_comments_and_blank_lines() -> None:
    text = "# komentar\n\n  a.b 3 100  # komentar di ujung\n"
    assert parse_topics_file(text) == [TopicSpec("a.b", 3, 100)]


@pytest.mark.parametrize("line", ["a.b 3", "a.b 3 100 extra"])
def test_parser_rejects_wrong_column_count(line: str) -> None:
    with pytest.raises(ValueError, match="3 kolom"):
        parse_topics_file(line)


def test_parser_rejects_non_numeric() -> None:
    with pytest.raises(ValueError):
        parse_topics_file("a.b tiga 100")
