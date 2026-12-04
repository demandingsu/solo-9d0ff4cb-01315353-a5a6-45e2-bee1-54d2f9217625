"""Flask rework page for an embroidered panel."""
from __future__ import annotations

import os

from flask import Flask, flash, redirect, render_template, request, url_for

from . import database as db

DEMO_PANEL = db.DEMO_PANEL


def create_app(db_path: str | None = None, seed: bool = True) -> Flask:
    app = Flask(__name__)
    app.config["DATABASE"] = db_path or os.environ.get("REWORK_DB", db.DEFAULT_DB)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "rework-local-dev-key")

    def get_conn():
        return db.connect(app.config["DATABASE"])

    @app.route("/")
    def index():
        conn = get_conn()
        try:
            analysis, errors = db.analysis_for(conn)
            history = db.events(conn)
            return render_template(
                "index.html",
                analysis=analysis,
                errors=errors,
                history=history,
                demo=DEMO_PANEL,
                panel_text=None,
            )
        finally:
            conn.close()

    @app.post("/unstitch")
    def unstitch():
        code = (request.form.get("code") or "").strip()
        conn = get_conn()
        try:
            msg = db.unstitch(conn, code)
            flash(msg, "ok")
        except db.ActionError as exc:
            flash(str(exc), "error")
        finally:
            conn.close()
        return redirect(url_for("index") + "#steps")

    @app.post("/record-accidental")
    def record_accidental():
        code = (request.form.get("code") or "").strip()
        conn = get_conn()
        try:
            msg = db.unstitch(conn, code, accidental=True)
            flash(msg + "，已记为误拆，稍后按原色补回", "warn")
        except db.ActionError as exc:
            flash(str(exc), "error")
        finally:
            conn.close()
        return redirect(url_for("index") + "#accidental")

    @app.post("/restore")
    def restore():
        code = (request.form.get("code") or "").strip()
        conn = get_conn()
        try:
            msg = db.restore(conn, code)
            flash(msg, "ok")
        except db.ActionError as exc:
            flash(str(exc), "error")
        finally:
            conn.close()
        return redirect(url_for("index") + "#steps")

    @app.post("/import")
    def import_panel():
        text = request.form.get("panel") or ""
        conn = get_conn()
        try:
            count, errors, warnings = db.replace_panel(conn, text)
            if errors:
                analysis, analysis_errors = db.analysis_for(conn)
                return render_template(
                    "index.html",
                    analysis=analysis,
                    errors=errors + analysis_errors,
                    history=db.events(conn),
                    demo=DEMO_PANEL,
                    panel_text=text,
                )
            flash(f"已导入 {count} 段线", "ok")
            for warn in warnings:
                flash(warn, "warn")
            return redirect(url_for("index") + "#import")
        except db.ActionError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index") + "#import")
        finally:
            conn.close()

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    db.init_db(app.config["DATABASE"], seed=seed)
    return app
