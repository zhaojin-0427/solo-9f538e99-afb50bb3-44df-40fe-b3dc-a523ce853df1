from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store import (  # noqa: E402
    AlreadyClaimed,
    InvalidClaimToken,
    OrderNotFound,
    Store,
)


@pytest.fixture()
def store(tmp_path):
    return Store(str(tmp_path / "test.sqlite3"))


def issue(store, order_no=None, title=""):
    return store.issue(
        {"screen_w": 10, "screen_h": 10, "title": title},
        b"\x89PNG-preview",
        b"\x89PNG-left",
        b"\x89PNG-right",
        left_sha256="a" * 64,
        right_sha256="b" * 64,
        left_w=10,
        left_h=10,
        right_w=10,
        right_h=10,
        title=title,
        order_no=order_no,
    )


def test_issue_creates_unique_order_numbers(store):
    a = issue(store)
    b = issue(store)
    assert a["order_no"] != b["order_no"]
    assert a["order_no"].startswith("PRJ-")


def test_issue_persists_assets_verbatim(store):
    job = issue(store)
    loaded = store.get_job(job["order_no"])
    assert loaded["left_png"] == b"\x89PNG-left"
    assert loaded["right_png"] == b"\x89PNG-right"
    assert loaded["preview_png"] == b"\x89PNG-preview"


def test_assets_survive_reopening_database(tmp_path):
    path = str(tmp_path / "persist.sqlite3")
    first = Store(path)
    job = issue(first)
    again = Store(path)
    loaded = again.get_job(job["order_no"])
    assert loaded["left_png"] == b"\x89PNG-left"
    assert loaded["right_png"] == b"\x89PNG-right"


def test_claim_each_side_separately(store):
    job = issue(store)
    left = store.claim(job["order_no"], "left", "张三")
    right = store.claim(job["order_no"], "right", "李四")
    assert left["token"] != right["token"]
    claims = store.claims_for_job(job["id"])
    assert claims["left"]["claimed_by"] == "张三"
    assert claims["right"]["claimed_by"] == "李四"


def test_same_side_cannot_be_claimed_twice(store):
    job = issue(store)
    store.claim(job["order_no"], "left", "张三")
    with pytest.raises(AlreadyClaimed):
        store.claim(job["order_no"], "left", "王五")


def test_same_name_reopens_existing_claim(store):
    job = issue(store)
    first = store.claim(job["order_no"], "left", "张三")
    again = store.claim(job["order_no"], "left", "张三")
    assert again["reused"] is True
    assert again["token"] == first["token"]


def test_claim_requires_name(store):
    job = issue(store)
    with pytest.raises(Exception):
        store.claim(job["order_no"], "left", "   ")


def test_claim_unknown_order(store):
    with pytest.raises(OrderNotFound):
        store.claim("PRJ-NOPE-NOPE", "left", "张三")


def test_find_claim_validates_token(store):
    job = issue(store)
    claim = store.claim(job["order_no"], "left", "张三")
    found = store.find_claim(job["order_no"], "left", claim["token"])
    assert found["job"]["order_no"] == job["order_no"]
    with pytest.raises(InvalidClaimToken):
        store.find_claim(job["order_no"], "left", "wrong-token-123456")
    with pytest.raises(InvalidClaimToken):
        store.find_claim(job["order_no"], "right", claim["token"])


def test_download_counter_and_events(store):
    job = issue(store)
    claim = store.claim(job["order_no"], "left", "张三")
    store.record_download(job["id"], "left", claim["token"])
    store.record_download(job["id"], "left", claim["token"])
    claims = store.claims_for_job(job["id"])
    assert claims["left"]["downloads"] == 2
    kinds = [e["kind"] for e in store.events(job["id"])]
    assert kinds.count("download_left") == 2


def test_jobs_for_side_excludes_claimed(store):
    a = issue(store)
    b = issue(store)
    store.claim(a["order_no"], "left", "张三")
    pending = {j["order_no"] for j in store.jobs_for_side("left")}
    assert a["order_no"] not in pending
    assert b["order_no"] in pending


def test_draft_roundtrip(store):
    store.save_draft({"screen_w": 800, "screen_h": 600})
    assert store.get_draft() == {"screen_w": 800, "screen_h": 600}
    store.save_draft({"screen_w": 1024, "screen_h": 768})
    assert store.get_draft()["screen_w"] == 1024


def test_revision_conflict_detected(store):
    from store import RevisionConflict

    job = issue(store)
    with pytest.raises(RevisionConflict):
        store.claim(job["order_no"], "left", "张三", expected_revision=2)


def test_claim_token_must_be_safe(store):
    job = issue(store)
    with pytest.raises(InvalidClaimToken):
        store.claim(job["order_no"], "left", "张三", token="bad token!")


def test_recent_jobs_newest_first(store):
    a = issue(store)
    b = issue(store)
    rows = store.recent_jobs(limit=10)
    assert rows[0]["order_no"] == b["order_no"]
    assert rows[1]["order_no"] == a["order_no"]
