"""Offline L14 fixtures must stay reproducible and keep gold out of source files."""

import hashlib
import json

import pytest

from scripts.synthesis_corpus import freeze, verify


def test_frozen_counts_and_exact_offsets(tmp_path):
    a, b = tmp_path / "first", tmp_path / "second"
    gold = freeze(a)
    assert verify(a) == freeze(b) == gold
    assert len(gold["documents"]) == 1000
    assert len(gold["rules"]) == 30
    assert len({r["doc"] for r in gold["rules"]}) == 30
    assert len([d for d in gold["documents"] if d["mentions"]]) == 300
    assert sum(len(d["mentions"]) for d in gold["documents"]) == 301
    assert max(d["bytes"] for d in gold["documents"]) > 64_000

    def source(number):
        return (a / "markdown" / f"sample-{number:04}.md").read_text(encoding="utf-8")

    assert len(source(3).split("GMV")[1].split("不得")[0].encode()) > 64000
    assert "全额退款" in gold["rules"][2]["exception"]
    assert "内部试用单" in gold["rules"][3]["exception"]
    assert "跳过审校" in source(32)
    assert max(len(line.encode()) for line in source(33).splitlines()) > 64000
    assert gold["limits"]["counter"] == "utf8_bytes"
    for doc in gold["documents"]:
        data = (a / "markdown" / doc["name"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == doc["sha256"]
        lines = data.decode().splitlines()
        for m in doc["mentions"]:
            assert lines[m["line"] - 1][m["offset"] :][:3] == "GMV"
    assert len(list((a / "markdown").iterdir())) == 1000
    assert gold["rules"][0]["conflicts"] == [gold["rules"][-1]["id"]]
    assert gold["rules"][-1]["conflicts"] == [gold["rules"][0]["id"]]


@pytest.mark.parametrize("mutation", ["add", "edit", "remove", "threshold"])
def test_modified_input_or_threshold_cannot_be_verified(tmp_path, mutation):
    path = tmp_path / "batch"
    gold = freeze(path)
    first = path / "markdown" / gold["documents"][0]["name"]
    if mutation == "edit":
        first.write_bytes(b"changed")
    elif mutation == "remove":
        first.unlink()
    elif mutation == "add":
        (first.parent / "extra.md").touch()
    else:
        gold["limits"]["rule_recall"] = 0
        (path / "gold.json").write_bytes(
            (
                json.dumps(
                    gold, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                )
                + "\n"
            ).encode()
        )
    with pytest.raises(ValueError):
        verify(path)
    with pytest.raises(FileExistsError):
        freeze(path)
