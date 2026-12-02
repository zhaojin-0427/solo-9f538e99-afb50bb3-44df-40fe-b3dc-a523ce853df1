from __future__ import annotations

import io
import os
import re
import sys

import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import masking  # noqa: E402
from app import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "api.sqlite3"))
    app.config.update(TESTING=True)
    return app.test_client()


def form(**overrides):
    base = dict(masking.DEFAULT_FORM)
    base.update(
        screen_w=400,
        screen_h=200,
        left_x=0,
        left_y=0,
        left_w=300,
        left_h=200,
        right_x=200,
        right_y=0,
        right_w=200,
        right_h=200,
    )
    base.update(overrides)
    return base


def preview(client, data):
    response = client.post("/api/preview", json={"form": data})
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def issue(client, data, digest=None):
    if digest is None:
        digest = preview(client, data)["digest"]
    return client.post("/api/jobs", json={"form": data, "preview_digest": digest})


def test_pages_render(client):
    for path in ("/", "/pickup", "/healthz"):
        assert client.get(path).status_code == 200


def test_preview_returns_png_and_stats(client):
    data = preview(client, form())
    assert data["image"].startswith("data:image/png;base64,")
    assert data["stats"]["screen_pixels"] == 80000
    assert data["stats"]["both_pixels"] == 20000
    assert len(data["digest"]) == 64


def test_preview_rejects_bad_geometry(client):
    response = client.post("/api/preview", json={"form": form(left_w=0)})
    assert response.status_code == 400
    assert response.get_json()["ok"] is False


def test_sample_pixel_endpoint(client):
    response = client.post("/api/sample", json={"form": form(), "x": 10, "y": 10})
    body = response.get_json()
    assert response.status_code == 200
    assert body["left"] == 255 and body["right"] == 0

    overlap = client.post("/api/sample", json={"form": form(), "x": 399, "y": 10}).get_json()
    assert overlap["left"] + overlap["right"] == 255


def test_issue_requires_matching_preview_digest(client):
    data = form()
    digest = preview(client, data)["digest"]
    # Changed form must be rejected.
    changed = dict(data, left_w=250)
    response = client.post("/api/jobs", json={"form": changed, "preview_digest": digest})
    assert response.status_code == 409

    response = client.post("/api/jobs", json={"form": changed})
    assert response.status_code == 400


def test_issue_and_fetch_pngs(client):
    data = form()
    response = issue(client, data)
    assert response.status_code == 201
    body = response.get_json()
    order_no = body["order_no"]
    assert body["pending"] == ["left", "right"]
    assert body["sizes"]["left"] == {"w": 300, "h": 200}
    assert body["sizes"]["right"] == {"w": 200, "h": 200}

    # Preview of the snapshot is available.
    shot = client.get(f"/api/jobs/{order_no}/preview.png")
    assert shot.status_code == 200 and shot.mimetype == "image/png"

    # Claims are required to download.
    assert client.get(f"/pickup/{order_no}/left/download.png?token=nope").status_code == 403


def test_claim_and_download_roundtrip(client):
    order_no = issue(client, form()).get_json()["order_no"]

    response = client.post(
        "/pickup/claim",
        data={"order_no": order_no, "side": "left", "name": "张三"},
    )
    assert response.status_code == 200
    body = response.get_json()
    assert body["side_label"] == "左机"
    assert body["size"] == {"w": 300, "h": 200}

    download = client.get(body["download_url"])
    assert download.status_code == 200
    assert download.mimetype == "image/png"
    assert "attachment" in download.headers["Content-Disposition"]
    img = Image.open(io.BytesIO(download.data))
    assert img.size == (300, 200)
    assert img.mode == "L"

    # Second claim on the same side is refused.
    again = client.post(
        "/pickup/claim",
        data={"order_no": order_no, "side": "left", "name": "王五"},
    )
    assert again.status_code == 409

    # The other projector can still be claimed.
    right = client.post(
        "/pickup/claim",
        data={"order_no": order_no, "side": "right", "name": "李四"},
    )
    assert right.status_code == 200
    rimg = Image.open(io.BytesIO(client.get(right.get_json()["download_url"]).data))
    assert rimg.size == (200, 200)


def test_thumbnail_endpoint_does_not_count_download(client):
    order_no = issue(client, form()).get_json()["order_no"]
    claim = client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "right", "name": "李四"}
    ).get_json()
    view_url = claim["download_url"].replace("/download.png", "/view.png")
    assert client.get(view_url).status_code == 200
    summary = client.get(f"/api/jobs/{order_no}").get_json()
    assert summary["claims"]["right"]["downloads"] == 0


def test_download_after_draft_edit_and_restart(tmp_path):
    """Snapshots must not change when the draft changes or the app restarts."""
    db = str(tmp_path / "restart.sqlite3")
    app1 = create_app(db)
    app1.config["TESTING"] = True
    c1 = app1.test_client()
    data = form()
    order_no = issue(c1, data).get_json()["order_no"]
    claim = c1.post(
        "/pickup/claim", data={"order_no": order_no, "side": "left", "name": "张三"}
    ).get_json()
    original = c1.get(claim["download_url"]).data

    # Edit the draft and issue a different job.
    c1.put("/api/draft", json={"form": form(left_w=120)})
    issue(c1, form(left_w=120))

    # "Restart": brand new app instance on the same database.
    app2 = create_app(db)
    app2.config["TESTING"] = True
    c2 = app2.test_client()
    again = c2.get(claim["download_url"])
    assert again.status_code == 200
    assert again.data == original
    assert again.headers["X-Content-SHA256"] == c1.get(
        f"/api/jobs/{order_no}"
    ).get_json()["sha256"]["left"]


def test_reissued_job_keeps_separate_assets(client):
    first = issue(client, form()).get_json()["order_no"]
    second = issue(client, form(left_w=250)).get_json()["order_no"]
    assert first != second
    a = client.get(f"/api/jobs/{first}").get_json()
    b = client.get(f"/api/jobs/{second}").get_json()
    assert a["sha256"]["left"] != b["sha256"]["left"]
    assert a["sizes"]["left"]["w"] == 300
    assert b["sizes"]["left"]["w"] == 250


def test_claim_validation(client):
    order_no = issue(client, form()).get_json()["order_no"]
    assert client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "middle", "name": "张三"}
    ).status_code == 400
    assert client.post(
        "/pickup/claim", data={"order_no": "bad order", "side": "left", "name": "张三"}
    ).status_code == 400
    assert client.post(
        "/pickup/claim", data={"order_no": "PRJ-XXXX-XXXX", "side": "left", "name": "张三"}
    ).status_code == 404
    assert client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "left", "name": "  "}
    ).status_code == 400


def test_job_page_and_missing_order(client):
    order_no = issue(client, form()).get_json()["order_no"]
    assert client.get(f"/jobs/{order_no}").status_code == 200
    assert client.get("/jobs/PRJ-NONE-NONE").status_code == 404


def test_draft_api(client):
    assert client.get("/api/draft").status_code == 200
    response = client.put("/api/draft", json={"form": {"screen_w": 800}})
    assert response.status_code == 200
    assert client.get("/api/draft").get_json()["form"]["screen_w"] == 800


def test_images_have_no_unlit_overlap_holes(client):
    data = form(
        left_mask_enabled=True,
        left_mask_x=20,
        left_mask_y=10,
        left_mask_w=80,
        left_mask_h=50,
    )
    order_no = issue(client, data).get_json()["order_no"]
    left = client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "left", "name": "张三"}
    ).get_json()
    png = client.get(left["download_url"]).data
    img = Image.open(io.BytesIO(png))
    px = img.load()
    # Left mask is at image (20..99, 10..59).
    assert px[30, 20] == 0
    assert px[10, 5] == 255


def test_conflict_response_names_actual_claimant(client):
    order_no = issue(client, form()).get_json()["order_no"]
    first = client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "left", "name": "张三"}
    ).get_json()
    conflict = client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "left", "name": "王五"}
    )
    assert conflict.status_code == 409
    body = conflict.get_json()
    assert body["claimed_by"] == "张三"
    assert body["side"] == "left"
    assert body["side_label"] == "左机"
    # A same-name retry still gets the original link back.
    retry = client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "left", "name": "张三"}
    ).get_json()
    assert retry["reused"] is True
    assert retry["download_url"] == first["download_url"]


def test_detail_page_matches_api_snapshot(client):
    order_no = issue(client, form()).get_json()["order_no"]
    claim = client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "left", "name": "张三"}
    ).get_json()
    client.get(claim["download_url"])
    page = client.get(f"/jobs/{order_no}").get_data(as_text=True)
    api = client.get(f"/api/jobs/{order_no}").get_json()
    # The table, the download count and the timeline are rendered from one
    # snapshot, so the page agrees with the API read.
    assert "张三" in page
    assert api["claims"]["left"]["downloads"] == 1
    assert [e["kind"] for e in api["events"]].count("download_left") == 1
    assert page.count("download_left") == 1


def test_detail_snapshot_consistent_under_concurrent_download(client):
    """While downloads commit, every detail load must agree with itself."""
    from urllib.parse import parse_qs, urlparse

    order_no = issue(client, form()).get_json()["order_no"]
    claim = client.post(
        "/pickup/claim", data={"order_no": order_no, "side": "left", "name": "张三"}
    ).get_json()
    store = client.application.extensions["store"]
    job = store.get_job(order_no)
    token = parse_qs(urlparse(claim["download_url"]).query)["token"][0]

    import threading

    stop = threading.Event()

    def downloads():
        while not stop.is_set():
            store.record_download(job["id"], "left", token)

    thread = threading.Thread(target=downloads)
    thread.start()
    try:
        for _ in range(60):
            body = client.get(f"/api/jobs/{order_no}").get_json()
            counted = body["claims"]["left"]["downloads"]
            events = [e["kind"] for e in body["events"]].count("download_left")
            assert counted == events
            # Within one rendered page, the downloads cell and the timeline
            # must also agree (separate requests may straddle a commit).
            page = client.get(f"/jobs/{order_no}").get_data(as_text=True)
            cell = int(re.search(
                r"<td>(\d+)</td>\s*</tr>", page
            ).group(1))
            assert cell == page.count("download_left")
    finally:
        stop.set()
        thread.join()
