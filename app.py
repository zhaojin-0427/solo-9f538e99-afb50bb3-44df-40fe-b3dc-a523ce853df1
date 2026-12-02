"""Flask application for the dual-projector masking console."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    render_template,
    request,
    url_for,
)
from werkzeug.exceptions import HTTPException

from masking import (
    DEFAULT_FORM,
    ConfigError,
    ScreenConfig,
    coverage_stats,
    preview_png,
    render_projector_pngs,
    sample_pixel,
)
from store import (
    ORDER_RE,
    SIDE_LABELS,
    SIDES,
    AlreadyClaimed,
    InvalidClaimToken,
    OrderNotFound,
    RevisionConflict,
    Store,
    StoreError,
)

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))
DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "masking.sqlite3"))
MAX_BODY = 2 * 1024 * 1024


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY
    store = Store(db_path or DB_PATH)
    app.extensions["store"] = store

    # ------------------------------------------------------------- helpers
    def parse_payload() -> dict:
        if request.is_json:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                raise ConfigError("请求体必须是 JSON 对象")
            return data.get("form", data) if "form" in data else data
        return request.form.to_dict()

    def config_from_request() -> tuple[ScreenConfig, dict]:
        payload = parse_payload()
        cfg = ScreenConfig.from_form(payload)
        return cfg, payload

    def digest_of(cfg: ScreenConfig) -> str:
        canonical = json.dumps(cfg.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def base_context() -> dict:
        return {
            "default_form": DEFAULT_FORM,
            "draft": store.get_draft() or {},
            "recent": [
                store.job_summary(row)
                for row in store.recent_jobs(limit=12)
            ],
        }

    def error_response(message: str, status: int, **extra):
        payload = {"ok": False, "error": message}
        payload.update(extra)
        return jsonify(payload), status

    # --------------------------------------------------------------- pages
    @app.get("/")
    def index():
        return render_template("index.html", **base_context())

    @app.get("/pickup")
    def pickup():
        return render_template(
            "pickup.html",
            side_labels=SIDE_LABELS,
            sides=SIDES,
            jobs=[store.job_summary(row) for row in store.recent_jobs(limit=20)],
            preset_order=(request.args.get("order") or "").strip().upper(),
        )

    @app.get("/jobs/<order_no>")
    def job_detail(order_no: str):
        state = store.job_state(order_no)
        if state is None:
            abort(404)
        return render_template(
            "job.html",
            job=state["job"],
            claims=state["claims"],
            events=state["events"],
            side_labels=SIDE_LABELS,
            sides=SIDES,
        )

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    # --------------------------------------------------------------- draft
    @app.get("/api/draft")
    def get_draft():
        return jsonify({"ok": True, "form": store.get_draft() or dict(DEFAULT_FORM)})

    @app.put("/api/draft")
    def put_draft():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return error_response("草稿必须是 JSON 对象", 400)
        form = payload.get("form", payload)
        store.save_draft(form)
        return jsonify({"ok": True})

    # ------------------------------------------------------------- preview
    @app.post("/api/preview")
    def preview():
        try:
            cfg, _ = config_from_request()
            png = preview_png(cfg)
            stats = coverage_stats(cfg)
        except ConfigError as exc:
            return error_response(str(exc), 400)
        return jsonify(
            {
                "ok": True,
                "digest": digest_of(cfg),
                "image": "data:image/png;base64,"
                + base64.b64encode(png).decode("ascii"),
                "stats": stats,
                "form": cfg.to_dict(),
            }
        )

    @app.post("/api/sample")
    def sample():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", 400)
        try:
            cfg = ScreenConfig.from_form(payload.get("form", payload))
            x = int(payload.get("x", -1))
            y = int(payload.get("y", -1))
        except (ConfigError, TypeError, ValueError) as exc:
            return error_response(str(exc) or "坐标无效", 400)
        result = sample_pixel(cfg, x, y)
        result["ok"] = True
        result["digest"] = digest_of(cfg)
        return jsonify(result)

    # --------------------------------------------------------------- issue
    @app.post("/api/jobs")
    def create_job():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", 400)
        form = payload.get("form", payload)
        try:
            cfg = ScreenConfig.from_form(form)
        except ConfigError as exc:
            return error_response(str(exc), 400)
        expected = payload.get("preview_digest")
        actual = digest_of(cfg)
        if not expected:
            return error_response("请先预览当前配置再签发", 400)
        if expected != actual:
            return error_response("配置已变更，请重新预览后再签发", 409)
        try:
            left_png, right_png = render_projector_pngs(cfg)
        except Exception:  # pragma: no cover - defensive
            app.logger.exception("render failed")
            return error_response("生成图像失败", 500)
        preview = preview_png(cfg)
        job = store.issue(
            cfg.to_dict(),
            preview,
            left_png,
            right_png,
            left_sha256=hashlib.sha256(left_png).hexdigest(),
            right_sha256=hashlib.sha256(right_png).hexdigest(),
            left_w=cfg.left.w,
            left_h=cfg.left.h,
            right_w=cfg.right.w,
            right_h=cfg.right.h,
            title=cfg.title,
        )
        summary = store.job_summary(job, include_assets=True)
        summary["ok"] = True
        summary["claim_url"] = url_for("pickup", order=job["order_no"])
        return jsonify(summary), 201

    @app.get("/api/jobs")
    def list_jobs():
        return jsonify(
            {
                "ok": True,
                "jobs": [
                    store.job_summary(row, include_assets=True)
                    for row in store.recent_jobs(limit=50)
                ],
            }
        )

    @app.get("/api/jobs/<order_no>")
    def get_job_api(order_no: str):
        state = store.job_state(order_no)
        if state is None:
            return error_response("单号不存在", 404)
        summary = store.job_summary(
            state["job"], include_assets=True, claims=state["claims"]
        )
        summary["ok"] = True
        summary["events"] = state["events"]
        return jsonify(summary)

    @app.get("/api/jobs/<order_no>/preview.png")
    def job_preview_png(order_no: str):
        job = store.get_job(order_no)
        if job is None:
            abort(404)
        response = Response(job["preview_png"], mimetype="image/png")
        response.headers["Cache-Control"] = f"private, max-age=31536000, immutable"
        response.headers["ETag"] = hashlib.sha256(job["preview_png"]).hexdigest()
        return response

    # -------------------------------------------------------------- pickup
    @app.post("/pickup/claim")
    def claim():
        order_no = (request.form.get("order_no") or "").strip().upper()
        side = (request.form.get("side") or "").strip()
        name = (request.form.get("name") or "").strip()
        if side not in SIDES:
            return error_response("请选择领取左机或右机", 400)
        if not re.match(ORDER_RE, order_no):
            return error_response("单号格式不正确", 400)
        if not name:
            return error_response("请填写领取人姓名", 400)
        try:
            result = store.claim(order_no, side, name)
        except OrderNotFound:
            return error_response("单号不存在，请核对", 404)
        except AlreadyClaimed as exc:
            return error_response(
                f"{SIDE_LABELS[exc.side]}已由 {exc.claimed_by} 于 {exc.claimed_at} 领取",
                409,
                side=exc.side,
                side_label=SIDE_LABELS[exc.side],
                claimed_by=exc.claimed_by,
                claimed_at=exc.claimed_at,
            )
        except StoreError as exc:
            return error_response(str(exc), 400)
        actual_side = result["side"]
        token = result["token"]
        return jsonify(
            {
                "ok": True,
                "order_no": order_no,
                "side": actual_side,
                "side_label": SIDE_LABELS[actual_side],
                "claimed_by": result["claimed_by"],
                "claimed_at": result["claimed_at"],
                "reused": result["reused"],
                "download_url": url_for(
                    "download", order_no=order_no, side=actual_side, token=token
                ),
                "size": result["size"],
            }
        )

    @app.get("/pickup/<order_no>/<side>/download.png")
    def download(order_no: str, side: str):
        if side not in SIDES:
            abort(404)
        token = request.args.get("token", "")
        try:
            found = store.find_claim(order_no, side, token)
        except OrderNotFound:
            abort(404)
        except InvalidClaimToken:
            abort(403)
        job = found["job"]
        png = job[f"{side}_png"]
        # Only count a download that actually served the bytes: the token is
        # re-checked inside the same write transaction as the counter bump.
        store.record_download(job["id"], side, token)
        response = Response(png, mimetype="image/png")
        filename = (
            f"{order_no}_{side}_{job[f'{side}_w']}x{job[f'{side}_h']}.png"
        )
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-SHA256"] = job[f"{side}_sha256"]
        return response

    @app.get("/pickup/<order_no>/<side>/view.png")
    def download_inline(order_no: str, side: str):
        if side not in SIDES:
            abort(404)
        token = request.args.get("token", "")
        try:
            found = store.find_claim(order_no, side, token)
        except OrderNotFound:
            abort(404)
        except InvalidClaimToken:
            abort(403)
        job = found["job"]
        return Response(job[f"{side}_png"], mimetype="image/png")

    # ------------------------------------------------------------- errors
    @app.errorhandler(HTTPException)
    def http_error(exc: HTTPException):
        if request.path.startswith("/api/") or request.is_json:
            return error_response(exc.description or exc.name, exc.code or 500)
        return exc

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
