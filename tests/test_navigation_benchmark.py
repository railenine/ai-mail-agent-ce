"""The offline API benchmark runs real routes with an isolated synthetic peer."""

import json
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_workspace_api.py"


def test_navigation_benchmark_ignores_local_config_and_records_lazy_imap(tmp_path, monkeypatch):
    marker = "must-not-appear-in-benchmark"
    database = tmp_path / "user.db"
    storage = tmp_path / "storage"
    env = tmp_path / ".env"
    env.write_text(f"IMAP_ENABLED=invalid\nIMAP_PASSWORD={marker}\n", encoding="utf-8")
    monkeypatch.setenv("IMAP_ENABLED", "invalid")
    monkeypatch.setenv("IMAP_HOST", "external.invalid")
    monkeypatch.setenv("IMAP_PASSWORD", marker)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database.as_posix()}")
    monkeypatch.setenv("MAIL_STORAGE_PATH", str(storage))

    run = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--folder-size", "8", "--folder-size", "60",
         "--thread-size", "3", "--thread-size", "24", "--latency-ms", "0",
         "--warmup", "0", "--repeats", "1"],
        cwd=tmp_path, capture_output=True, text=True, timeout=20, check=True,
    )
    assert list(tmp_path.iterdir()) == [env]
    assert not run.stderr
    for value in (marker, "external.invalid", "fixture.invalid", "Synthetic readable text:",
                  "body_binding", "SELECT ", "benchmark-only"):
        assert value not in run.stdout
    data = json.loads(run.stdout)
    assert data["counts"] == "deferred"
    assert [(row["folder_size"], row["thread_size"]) for row in data["cases"]] == [
        (8, 3), (8, 24), (60, 3), (60, 24),
    ]
    for case in data["cases"]:
        scenarios = case["scenarios"]
        assert {"catalog", "list", "detail", "expand"} <= scenarios.keys()
        assert 0 <= case["partial_detail_responses"] <= data["repeats"]
        assert 0 < case["first_text_api_ms"]["p50"] <= case["first_text_api_ms"]["p95"]
        assert "peek" not in scenarios["list"]["phases"]
        assert "peek" in scenarios.get("hydrate_first", scenarios["detail"])["phases"]
        assert "peek" in scenarios["expand"]["phases"]
        recorded = {name for scenario in scenarios.values() for name in scenario["phases"]}
        assert {"login", "list", "examine", "headers", "logout", "sql_cursor"} <= recorded
        for scenario in scenarios.values():
            for phase in scenario["phases"].values():
                minimum, maximum = phase["calls_per_request"]
                assert 0 <= minimum <= maximum
                assert 0 <= phase["total_ms_per_request"]["p50"] <= phase["total_ms_per_request"]["p95"]


# Inject a bad parsed response without bypassing the real FastAPI routes or the
# process/configuration isolation used by the benchmark CLI.
SUBSTITUTE_RESPONSE = """
import runpy
import sys
from unittest.mock import patch
import httpx

script, length, target, field = sys.argv[1:]
bench = runpy.run_path(script)
original_json = httpx.Response.json
boxes = bench["fixture"](8, int(length))

def substitute(response, *args, **kwargs):
    data = original_json(response, *args, **kwargs)
    card = None
    path = response.request.url.path
    if path.endswith("/messages") and target == "first" and data["messages"][0]["body_text"]:
        card = data["messages"][0]
    elif path.endswith("/message-body") and data["folder"] == ("INBOX" if target == "first" else "Filed"):
        card = data
    if card is not None:
        other_uid = 7 if target == "first" else 4
        if field == "body_text":
            card["body_text"] = boxes[card["folder"]][other_uid].text
        else:
            for location in card["mailbox_locations"]:
                if location["folder"] == card["folder"] and location["uid"] == card["uid"]:
                    location["uid"] = other_uid
            card["uid"] = other_uid
    return data

sys.argv = [script, "--folder-size", "8", "--thread-size", length, "--latency-ms", "0",
            "--warmup", "0", "--repeats", "1"]
with patch.object(httpx.Response, "json", substitute):
    try:
        bench["main"]()
    except bench["BenchmarkError"] as exc:
        raise SystemExit(f"Benchmark rejected: {exc}") from None
raise SystemExit("benchmark accepted substituted payload")
"""


@pytest.mark.parametrize(("length", "target"), [(3, "first"), (24, "first"), (3, "expand")])
@pytest.mark.parametrize(("field", "reason"), [("body_text", "text"), ("uid", "location")])
def test_navigation_benchmark_rejects_substituted_body_or_uid(tmp_path, length, target, field, reason):
    run = subprocess.run(
        [sys.executable, "-I", "-c", SUBSTITUTE_RESPONSE, str(SCRIPT), str(length), target, field],
        cwd=tmp_path, capture_output=True, text=True, timeout=20, check=False,
    )
    assert run.returncode == 1
    assert not run.stdout
    assert "Benchmark rejected:" in run.stderr and f"returned unexpected fixture {reason}" in run.stderr


@pytest.mark.parametrize("option", [("--folder-size", "0"), ("--thread-size", "31"), ("--latency-ms", "-1")])
def test_benchmark_rejects_out_of_range_profiles(option):
    run = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *option],
        capture_output=True, text=True, timeout=5, check=False,
    )
    assert run.returncode == 2
    assert "expected an integer" in run.stderr
