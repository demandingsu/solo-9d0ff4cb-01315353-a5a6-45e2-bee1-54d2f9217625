"""Flask rework page for an embroidered panel."""
from __future__ import annotations

import os
import sqlite3

from flask import Flask, flash, redirect, render_template, request, url_for

from . import correction as correction_svc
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
            history = db.history_view(conn)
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
                    history=db.history_view(conn),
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

    @app.get("/corrections/<int:event_id>")
    def correction_review(event_id: int):
        """Read-only review of one selected record and its cascade."""
        conn = get_conn()
        try:
            plan = correction_svc.plan_correction(conn, event_id)
            if plan.blocked:
                flash(plan.block_reason, "error")
                return redirect(url_for("index") + "#history")
            return render_template(
                "correction.html",
                plan=plan,
                action_labels=correction_svc.ACTION_LABELS,
            )
        finally:
            conn.close()

    @app.post("/corrections/<int:event_id>/confirm")
    def correction_confirm(event_id: int):
        """Confirm the reviewed list; re-check against the latest records."""
        fingerprint = (request.form.get("fingerprint") or "").strip()
        conn = get_conn()
        try:
            outcome = correction_svc.apply_correction(conn, event_id, fingerprint)
            if outcome[0] == "changed":
                flash(
                    "核对期间操作记录有新增或作废，名单已按最新记录重新核对；"
                    "账面尚未改动，请查看新名单后再次确认。",
                    "warn",
                )
                return redirect(url_for("correction_review", event_id=event_id))
            _status, plan, _summary = outcome
            progress = plan.result.progress()  # type: ignore[union-attr]
            flash(
                f"更正成功：记录 #{event_id} 等 {len(plan.void_ids)} 笔已作废留查"
                f"（连带 {plan.cascade_count} 笔）；线段状态已同步，"
                f"余下步骤 {progress['steps_left']}（拆 {progress['unstitch_left']}"
                f" / 补 {progress['restore_left']}）。",
                "ok",
            )
            return redirect(url_for("index") + "#history")
        except db.ActionError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index") + "#history")
        except sqlite3.Error as exc:
            flash(f"更正写入失败，原账已保留：{exc}", "error")
            return redirect(url_for("index") + "#history")
        finally:
            conn.close()

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    db.init_db(app.config["DATABASE"], seed=seed)
    return app
