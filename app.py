import hmac
import io
import json
import os
import re
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import Flask, Response, flash, jsonify, redirect, render_template, request, url_for
from jinja2 import Undefined
from werkzeug.exceptions import HTTPException

import analyzer
import brain
import desglose
import charts
import creator
import db
import generator
import guia
import insights
import predictor
import study

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or os.environ.get("ADMIN_PASSWORD") or "sin-clave"
app.config["MAX_CONTENT_LENGTH"] = 60 * 1024 * 1024
TZ = ZoneInfo("Europe/Andorra")
MAX_IMAGES = 6

if os.environ.get("DATABASE_URL"):
    db.init()


# ---------- filtros ----------
def _missing(v):
    return v is None or isinstance(v, Undefined)


@app.template_filter("local")
def local(dt):
    return dt.astimezone(TZ).strftime("%d/%m %H:%M") if dt else "—"


@app.template_filter("num")
def num(v, nd=0):
    if _missing(v):
        return "—"
    return f"{v:,.{nd}f}".replace(",", ".") if nd == 0 else f"{v:.{nd}f}"


@app.template_filter("unit")
def unit(v, nd=0, suffix=""):
    return "—" if _missing(v) else f"{num(v, nd)} {suffix}".strip()


@app.context_processor
def inject():
    return {"current": request.endpoint or "",
            "tt": lambda e: f"https://www.tiktok.com/@escribirconpinti/video/{e['tiktok_id']}" if e.get("tiktok_id") else None}


# ---------- acceso y errores ----------
@app.before_request
def auth():
    if request.path == "/health":
        return None
    pw = os.environ.get("ADMIN_PASSWORD")
    if not pw:
        return Response("Falta la variable ADMIN_PASSWORD", 503)
    a = request.authorization
    if not a or not hmac.compare_digest((a.password or "").encode(), pw.encode()):
        return Response("Acceso", 401, {"WWW-Authenticate": 'Basic realm="guion-scanner"'})


@app.errorhandler(413)
def too_big(_):
    return Response("Archivo demasiado grande (máximo 25 MB). Sube capturas, no el vídeo.", 413,
                    mimetype="text/plain; charset=utf-8")


@app.errorhandler(Exception)
def fail(exc):
    if isinstance(exc, HTTPException):
        return exc
    app.logger.exception("Error interno")
    return Response(f"Error interno: {type(exc).__name__}: {exc}", 500, mimetype="text/plain; charset=utf-8")


def _save_cover(eid, file):
    """Guarda la portada subida a mano (reducida a JPEG). Devuelve True si había imagen válida."""
    if not file or not file.filename:
        return False
    try:
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(file.stream)).convert("RGB")
        img.thumbnail((720, 1280))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=86)
    except Exception:
        flash("No pude leer la imagen de la portada.")
        return False
    db.query("UPDATE episodes SET cover = %s, cover_type = 'image/jpeg' WHERE id = %s", (buf.getvalue(), eid))
    return True


@app.get("/cover/<int:eid>")
def cover(eid):
    row = db.query("SELECT cover, cover_type FROM episodes WHERE id = %s", (eid,), one=True)
    if not row or not row["cover"]:
        return "", 404
    return Response(bytes(row["cover"]), mimetype=row["cover_type"] or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


@app.get("/health")
def health():
    return "ok"


# ---------- utilidades ----------
def _refresh_rules():
    try:
        insights.refresh_auto_rules()
    except Exception:
        app.logger.exception("No pude recalcular las reglas")


def _series_names():
    return [r["name"] for r in db.query("SELECT name FROM series ORDER BY name")]


def _series_id(name):
    return db.query(
        "INSERT INTO series(name) VALUES (%s) ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id",
        (name,), one=True)["id"]


def _analyze(script, duration_s):
    lines = analyzer.parse_script(script)
    if not lines and not script.strip():
        return {}, 0
    ai = None
    if lines:
        try:
            ai = analyzer.classify_script(lines)
        except Exception as exc:
            flash(f"No pude clasificar el guion con Claude: {exc}")
    return analyzer.build_features(lines, duration_s, ai), len(lines)


def _rebuild(eid, reclassify=False):
    ep = db.query("SELECT script, duration_s, features FROM episodes WHERE id = %s", (eid,), one=True)
    if reclassify:
        features, _ = _analyze(ep["script"], ep["duration_s"])
    else:
        features = analyzer.build_features(
            analyzer.parse_script(ep["script"]), ep["duration_s"], (ep["features"] or {}).get("ai"))
    db.query("UPDATE episodes SET features = %s WHERE id = %s", (db.json_(features), eid))


def _float(v):
    try:
        return float(str(v).replace(",", ".")) if str(v).strip() else None
    except ValueError:
        return None


# ---------- panel ----------
@app.get("/")
def panel():
    data = insights.rows()
    with_data = [r for r in data if r["views"] is not None]
    tot_views = sum(r["views"] for r in with_data)
    tot_likes = sum(r["likes"] or 0 for r in with_data)
    ret14 = [r["m"]["ret14"] for r in with_data if r["m"]["ret14"] is not None]
    full = [r["m"]["full_watch_pct"] for r in with_data if r["m"]["full_watch_pct"] is not None]
    fyp = [r["fyp_pct"] for r in with_data if r["fyp_pct"] is not None]
    revs = [r["revenue"] for r in with_data if r["revenue"] is not None]
    by_views = sorted(with_data, key=lambda r: -r["views"])
    chrono = sorted(with_data, key=lambda r: r["published_at"] or r["created_at"])
    kpi = {
        "episodes": len(data), "with_data": len(with_data), "views": tot_views,
        "avg_views": tot_views / len(with_data) if with_data else None,
        "like_rate": tot_likes / tot_views * 100 if tot_views else None,
        "ret14": sum(ret14) / len(ret14) if ret14 else None,
        "full": sum(full) / len(full) if full else None,
        "fyp": sum(fyp) / len(fyp) if fyp else None, "fyp_n": len(fyp),
        "revenue": sum(revs) if revs else None, "revenue_n": len(revs),
        "best": by_views[0] if by_views else None,
        "last": chrono[-1] if chrono else None,
    }
    if kpi["last"] and kpi["avg_views"]:
        kpi["last_vs_avg"] = (kpi["last"]["views"] / kpi["avg_views"] - 1) * 100
    orden = request.args.get("orden", "recientes")
    gallery = {"vistas": by_views, "interaccion": sorted(with_data, key=lambda r: -(r["m"]["like_rate"] or 0)),
               "parati": sorted([r for r in with_data if r["fyp_pct"] is not None], key=lambda r: -r["fyp_pct"])}.get(orden, chrono[::-1])[:12]
    evol = charts.columns([((r["published_at"] or r["created_at"]).astimezone(TZ).strftime("%d/%m"), r["views"]) for r in chrono], " vistas")
    def top_rate(key, nd, n=6):
        rows_ = sorted((r for r in with_data if r["m"].get(key) is not None), key=lambda r: -r["m"][key])[:n]
        return charts.bars([(r["title"][:20], r["m"][key]) for r in rows_], "", nd)
    curve = insights.avg_curve(with_data)
    pts = [(r["features"]["timing"]["reveal_t"], r["m"]["ret14"], r["title"]) for r in with_data
           if r["m"]["ret14"] is not None and ((r["features"] or {}).get("timing") or {}).get("reveal_t") is not None]
    full_items = [(r["title"][:22], r["m"]["full_watch_pct"]) for r in with_data if r["m"]["full_watch_pct"] is not None][:10]
    rules = db.query("""SELECT text, confidence, evidence_n FROM rules WHERE active
                        ORDER BY (source = 'manual') DESC, evidence_n DESC LIMIT 4""")
    summary = db.get_settings().get("study_summary") or {}
    fyp_bars = charts.bars([(r["title"][:20], r["fyp_pct"]) for r in sorted((r for r in with_data if r["fyp_pct"] is not None), key=lambda r: -r["fyp_pct"])[:8]], "%", 0)
    src_rows = [r["sources"] for r in with_data if r["sources"]]
    src_bars = charts.bars(sorted(((("⭐ " if k == "for_you" else "") + lab, sum(s.get(k) or 0 for s in src_rows) / len(src_rows))
                                   for k, lab in insights.SOURCE_LABELS.items() if any(s.get(k) is not None for s in src_rows)),
                                  key=lambda t: -t[1]), "%", 0) if src_rows else None
    rev_bars = charts.bars([(r["title"][:20], r["revenue"]) for r in sorted((r for r in with_data if r["revenue"]), key=lambda r: -r["revenue"])[:8]], "", 2)
    by_series = charts.bars([(f"{g[:18]} ({n})", m) for g, m, n in insights.group_median(with_data, "series")[:8]], "", 0)
    by_hour = charts.bars([(f"{g.split(' ')[0]} ({n})", m) for g, m, n in insights.group_median(with_data, "franja")], "", 0)
    by_dur = charts.bars([(f"{g} ({n})", m) for g, m, n in sorted(insights.group_median(with_data, "dur_tramo"), key=lambda t: ["hasta 45 s", "45-70 s", "70-100 s", "más de 100 s"].index(t[0]))], "", 0)
    return render_template(
        "panel.html", fatiga=brain.fatigue(data), summary=summary, kpi=kpi, gallery=gallery, orden=orden, evol=evol, cov=insights.coverage(data),
        by_series=by_series, by_hour=by_hour, by_dur=by_dur, fyp_bars=fyp_bars, src_bars=src_bars, rev_bars=rev_bars, n_src=len(src_rows),
        likes_bars=top_rate("like_rate", 1), comment_bars=top_rate("comment_rate", 2), share_bars=top_rate("share_rate", 2),
        avg_chart=charts.retention_chart([{"label": "Media", "points": curve}], 60) if curve else None,
        scatter=charts.scatter(pts, "momento del giro (s)", "retención a los 14 s"),
        full_bars=charts.bars(full_items), rules=rules, n_ret=len(curve) and max(c["n"] for c in curve))


# ---------- episodios ----------
@app.get("/episodios")
def episodios():
    data = insights.rows()
    q, serie, orden = request.args.get("q", "").strip().lower(), request.args.get("serie", ""), request.args.get("orden", "reciente")
    if q:
        data = [r for r in data if q in r["title"].lower() or q in r["script"].lower()]
    if serie:
        data = [r for r in data if r["series"] == serie]
    keys = {"vistas": lambda r: r["views"] or -1, "completo": lambda r: r["m"]["full_watch_pct"] or -1, "parati": lambda r: r["fyp_pct"] or -1,
            "retencion": lambda r: r["m"]["ret14"] or -1}
    if orden in keys:
        data.sort(key=keys[orden], reverse=True)
    return render_template("episodios.html", eps=data, series=_series_names(), q=q, serie=serie, orden=orden)


@app.route("/nuevo", methods=["GET", "POST"])
def nuevo():
    if request.method == "GET":
        return render_template("nuevo.html", series=_series_names(), form=request.args)
    f = request.form
    series, title, script = f.get("series", "").strip(), f.get("title", "").strip(), f.get("script", "").strip()
    if not (series and title and script):
        flash("Faltan serie, título o guion.")
        return render_template("nuevo.html", series=_series_names(), form=f), 400
    duration = _float(f.get("duration_s"))
    features, n_lines = _analyze(script, duration)
    if not n_lines:
        flash("No encuentro líneas con el formato «L01 Personaje: texto».")
        return render_template("nuevo.html", series=_series_names(), form=f), 400
    row = db.query(
        """INSERT INTO episodes(series_id, title, script, duration_s, published_at, features)
           VALUES (%s, %s, %s, %s, (%s)::timestamp AT TIME ZONE 'Europe/Andorra', %s) RETURNING id""",
        (_series_id(series), title, script, duration, f.get("published_at") or None, db.json_(features)), one=True)
    _save_cover(row["id"], request.files.get("portada"))
    return redirect(url_for("episodio", eid=row["id"]))


def _get_episode(eid):
    ep = db.query(insights.ROWS_SQL + " WHERE e.id = %s", (eid,), one=True)
    if not ep:
        return None
    ep["m"] = insights.metrics(ep)
    ep["snapshots"] = db.query("SELECT * FROM snapshots WHERE episode_id = %s ORDER BY taken_at", (eid,))
    return ep


@app.get("/e/<int:eid>")
def episodio(eid):
    ep = _get_episode(eid)
    if not ep:
        return "No existe ese episodio", 404
    f = ep["features"] or {}
    dur = ep["ep_duration"] or f.get("duration_s")
    cands = [s for s in ep["snapshots"] if s["retention"]]
    lines = []
    if cands:
        best = max(cands, key=lambda s: (len(s["retention"]), s["taken_at"]))
        lines.append({"label": f"Esta captura ({len(best['retention'])} puntos)", "points": best["retention"]})
    for s in ep["snapshots"]:
        pts = s["retention"] or []
        s["ret_txt"] = " · ".join(f"{t}s={insights.ret_at(pts, t):.0f}%" for t in (5, 14, 27, 46, 60) if insights.ret_at(pts, t) is not None) if pts else ""
        s["n_pts"] = len(pts)
    others = [r for r in insights.rows() if r["views"] is not None and r["id"] != eid]
    mean = insights.avg_curve(others) if len(others) >= 2 else []
    if mean:
        lines.append({"label": "Media de los demás", "points": mean, "dashed": True, "color": "#8b93a5"})
    t, ai = f.get("timing") or {}, f.get("ai") or {}
    markers = [{"t": t[k], "label": lab} for k, lab in (("reveal_t", "giro"), ("dilema_t", "dilema")) if t.get(k) is not None]
    bands = []
    ll = ai.get("lesson_lines")
    if ll and dur:
        span = analyzer.span_times(analyzer.parse_script(ep["script"]), dur, ll[0], ll[1])
        if span:
            bands.append({"a": span[0], "b": span[1], "label": "lección"})
    chart = charts.retention_chart(lines, dur, markers, bands) if lines else None
    src = ep.get("sources") or {}
    src_chart = charts.bars(sorted(((("⭐ " if k == "for_you" else "") + lab, src[k]) for k, lab in insights.SOURCE_LABELS.items() if src.get(k) is not None),
                                   key=lambda t: -t[1]), "%", 0) if src else None
    dg = desglose.get(eid)
    if dg and dg["status"] == "ok":
        ep["real_lines"] = (dg["data"] or {}).get("lines") or []
    try:
        aut = brain.autopsy(ep)
    except Exception:
        aut = None
    if dg and dg["status"] == "ok" and cands:      # público al empezar y al acabar cada línea, con el tiempo real
        pts = max(cands, key=lambda s: (len(s["retention"]), s["taken_at"]))["retention"]
        for l in (dg["data"] or {}).get("lines_all") or []:
            ra, rb = insights.ret_at(pts, l["a"]), insights.ret_at(pts, l["b"])
            l["ra"], l["rb"] = ra, rb
    return render_template("episodio.html", dg=dg, aut=aut, src_chart=src_chart, ep=ep, pred=ep.get("pred"), f=f, t=t, ai=ai, chart=chart, legend=charts.legend(lines) if lines else None,
                           series=_series_names(), ep_missing=insights.missing(next((r for r in insights.rows() if r["id"] == eid), {})), sc=study.counts())


@app.get("/desgloses")
def desgloses():
    st, job = desglose.pkg_state(), db.get_settings().get("desg_job") or {}
    pk = [{**p, **st.get(p["slug"], {})} for p in desglose.packages()]
    eps = sorted(insights.rows(), key=lambda e: (e["series"], e["title"]))
    hechos = {b["episode_id"] for b in db.query("SELECT episode_id FROM breakdowns WHERE status = 'ok'")}
    return render_template("desgloses.html", pk=pk, job=job, pend=len(desglose.pending_packages()), fallidos=len(set(desglose.sin_analisis()) | set(desglose.sin_quietud())), eps=[e for e in eps if e["id"] not in hechos], series=db.query("SELECT id, name FROM series ORDER BY name"),
                           clave=bool(os.environ.get("ELEVENLABS_API_KEY")))


@app.post("/desgloses/procesar")
def desgloses_procesar():
    slugs = desglose.pending_packages()
    if (db.get_settings().get("desg_job") or {}).get("running"):
        flash("Ya hay un lote en marcha.")
    elif not os.environ.get("ELEVENLABS_API_KEY"):
        flash("Falta la variable ELEVENLABS_API_KEY en Railway.")
    elif not slugs:
        flash("No queda ningún vídeo por desglosar.")
    else:
        n = request.form.get("n", type=int)
        threading.Thread(target=desglose.run_packages, args=(slugs[:n] if n else slugs,), daemon=True).start()
        flash(f"Desglosando {len(slugs[:n] if n else slugs)} vídeos. Tarda 1-2 minutos por vídeo; no sincronices ni redespliegues mientras tanto.")
    return redirect(url_for("desgloses"))


@app.post("/desgloses/reanalizar")
def desgloses_reanalizar():
    eids = sorted(set(desglose.sin_analisis()) | set(desglose.sin_quietud()))
    if (db.get_settings().get("desg_job") or {}).get("running"):
        flash("Ya hay un lote en marcha.")
    elif not eids:
        flash("Todos los desgloses tienen ya su análisis.")
    else:
        threading.Thread(target=desglose.reanalyse, args=(eids,), daemon=True).start()
        flash(f"Rehaciendo el análisis de {len(eids)} vídeos (solo Claude, sin volver a transcribir). Tarda unos 20 s por vídeo.")
    return redirect(url_for("desgloses"))


@app.post("/desgloses/asignar")
def desgloses_asignar():
    slug, eid = request.form.get("slug") or "", request.form.get("eid", type=int)
    if not eid or not any(p["slug"] == slug for p in desglose.packages()):
        flash("Elige un episodio.")
    else:
        threading.Thread(target=_desg_bg, args=(slug, eid, bool(request.form.get("guion"))), daemon=True).start()
        flash("Asignado. El desglose de ese vídeo tarda 1-2 minutos.")
    return redirect(url_for("desgloses"))


def _desg_bg(slug, eid, guion):
    desglose.process_package(slug, eid, guion)
    try:
        _rebuild(eid)      # si el guion salió de la transcripción, recalcula sus medidas
    except Exception:
        pass


@app.post("/desgloses/crear")
def desgloses_crear():
    """Crea un episodio nuevo a partir de un vídeo preparado: el guion sale de la transcripción."""
    slug, title, sid = request.form.get("slug") or "", (request.form.get("title") or "").strip(), request.form.get("series_id", type=int)
    meta = next((p for p in desglose.packages() if p["slug"] == slug), None)
    if not meta or not title or not sid:
        flash("Pon el título y elige la serie.")
        return redirect(url_for("desgloses"))
    eid = db.query("INSERT INTO episodes(series_id, title, script, duration_s) VALUES (%s, %s, '', %s) RETURNING id",
                   (sid, title[:300], int(round(meta["dur"]))), one=True)["id"]
    threading.Thread(target=_desg_bg, args=(slug, eid, True), daemon=True).start()
    flash("Episodio creado. El guion sale de la transcripción y el desglose tarda 1-2 minutos. Después asígnale su curva en «Curvas exactas» si la tiene pendiente.")
    return redirect(url_for("desgloses"))


@app.post("/e/<int:eid>/desglose")
def desglose_subir(eid):
    ep = db.query("SELECT id, script FROM episodes WHERE id = %s", (eid,), one=True)
    f = request.files.get("video")
    if not ep:
        return "No existe ese episodio", 404
    if not f or not f.filename:
        flash("Elige el archivo de vídeo (mp4).")
    elif not (ep["script"] or "").strip():
        flash("Este episodio no tiene guion: súbelo antes, para poder colocar cada línea en su segundo.")
    elif (desglose.get(eid) or {}).get("status") == "proceso" and (datetime.now(timezone.utc) - desglose.get(eid)["updated_at"]).total_seconds() < 600:
        flash("Ya hay un desglose en marcha para este vídeo.")
    else:
        desglose.start(eid, f.read())
        flash("Vídeo recibido. El desglose tarda 1-3 minutos; esta página se actualiza sola.")
    return redirect(url_for("episodio", eid=eid) + "#desglose")


@app.get("/e/<int:eid>/desglose/estado")
def desglose_estado(eid):
    d = desglose.get(eid) or {}
    return jsonify({"status": d.get("status"), "paso": d.get("paso"), "error": d.get("error")})


@app.post("/e/<int:eid>/editar")
def editar(eid):
    ep = db.query("SELECT script FROM episodes WHERE id = %s", (eid,), one=True)
    if not ep:
        return "No existe ese episodio", 404
    f = request.form
    script = f.get("script", "").strip()
    if not (f.get("title", "").strip() and script and f.get("series", "").strip()):
        flash("Faltan serie, título o guion.")
        return redirect(url_for("episodio", eid=eid))
    db.query("""UPDATE episodes SET series_id = %s, title = %s, script = %s, duration_s = %s,
                published_at = (%s)::timestamp AT TIME ZONE 'Europe/Andorra' WHERE id = %s""",
             (_series_id(f["series"].strip()), f["title"].strip(), script, _float(f.get("duration_s")),
              f.get("published_at") or None, eid))
    _save_cover(eid, request.files.get("portada"))
    _rebuild(eid, reclassify=script != ep["script"])
    _refresh_rules()
    return redirect(url_for("episodio", eid=eid))


@app.post("/e/<int:eid>/borrar")
def borrar(eid):
    db.query("DELETE FROM episodes WHERE id = %s", (eid,))
    _refresh_rules()
    return redirect(url_for("episodios"))


@app.post("/e/<int:eid>/reanalizar")
def reanalizar(eid):
    ep = db.query("SELECT script FROM episodes WHERE id = %s", (eid,), one=True)
    if not ep:
        return "No existe ese episodio", 404
    if not ep["script"].strip():
        flash("Este episodio no tiene guion: pégalo en «Editar» para analizarlo.")
        return redirect(url_for("episodio", eid=eid))
    _rebuild(eid, reclassify=True)
    _refresh_rules()
    return redirect(url_for("episodio", eid=eid))


def _insert_snapshot(eid, label, d):
    prev = db.query("SELECT views, likes, comments, shares, saves FROM snapshots WHERE episode_id = %s ORDER BY taken_at DESC LIMIT 1",
                    (eid,), one=True) or {}
    for k in ("views", "likes", "comments", "shares", "saves"):
        old, new = prev.get(k), d.get(k)
        if new is None or (old and abs(new - old) <= 0.06 * max(old, 1)):
            d[k] = old if old is not None else new
    db.query(
        """INSERT INTO snapshots(episode_id, label, views, likes, comments, shares, saves,
               avg_watch_s, full_watch_pct, new_followers, fyp_pct, retention, raw, revenue, sources)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (eid, label or "otro", d.get("views"), d.get("likes"), d.get("comments"), d.get("shares"), d.get("saves"),
         d.get("avg_watch_s"), d.get("full_watch_pct"), d.get("new_followers"), d.get("fyp_pct"),
         db.json_(d.get("retention") or []), db.json_(d), d.get("revenue"),
         db.json_(d["sources"]) if d.get("sources") else None))
    if d.get("duration_s"):
        ep = db.query("SELECT duration_s FROM episodes WHERE id = %s", (eid,), one=True)
        if ep and not ep["duration_s"]:
            db.query("UPDATE episodes SET duration_s = %s WHERE id = %s", (d["duration_s"], eid))
            _rebuild(eid)
    _refresh_rules()


def _save_captures(eid, blobs):
    """Guarda las capturas (las 6 últimas por vídeo) para poder releer la curva sin volver a subirlas."""
    try:
        for b in blobs[:MAX_IMAGES]:
            db.query("INSERT INTO captures(episode_id, img) VALUES (%s, %s)", (eid, b))
        db.query("DELETE FROM captures WHERE episode_id = %s AND id NOT IN (SELECT id FROM captures WHERE episode_id = %s ORDER BY id DESC LIMIT 6)", (eid, eid))
    except Exception:
        pass


def _relec_status():
    return db.get_settings().get("relec_job") or {}


def _releer_bg(ids):
    st = {"running": True, "total": len(ids), "done": 0, "ok": 0}
    db.save_settings({"relec_job": st})
    for eid in ids:
        try:
            imgs = [bytes(x["img"]) for x in db.query("SELECT img FROM captures WHERE episode_id = %s ORDER BY id", (eid,))]
            dur = db.query("SELECT duration_s FROM episodes WHERE id = %s", (eid,), one=True)["duration_s"]
            data = analyzer.extract_analytics(imgs, duration_hint=dur)
            if data.get("retention"):
                _insert_snapshot(eid, "relectura", data)
                st["ok"] += 1
        except Exception:
            pass
        st["done"] += 1
        db.save_settings({"relec_job": st})
    st["running"] = False
    db.save_settings({"relec_job": st})


def _limpiar_exactas():
    """Quita curvas exactas que quedaron en un episodio que no es el suyo (el id de TikTok no coincide)."""
    db.query("""DELETE FROM snapshots s USING episodes e WHERE s.episode_id = e.id AND s.label = 'tiktok-studio'
                AND COALESCE(s.raw ->> 'tiktok_id', '') <> '' AND e.tiktok_id IS NOT NULL AND s.raw ->> 'tiktok_id' <> e.tiktok_id""")


def _exacta_guardar(ep, it, ret):
    d = {k: it.get(k) for k in ("views", "likes", "comments", "shares", "saves", "avg_watch_s", "full_watch_pct", "new_followers", "duration_s")}
    d.update({"retention": ret, "retention_src": "tiktok", "tiktok_id": str(it.get("tiktok_id") or "")})
    _insert_snapshot(ep["id"], "tiktok-studio", d)
    if it.get("tiktok_id"):
        db.query("UPDATE episodes SET tiktok_id = %s WHERE id = %s AND tiktok_id IS NULL", (str(it["tiktok_id"]), ep["id"]))


def _exacta_match(it, libres):
    """Solo título casi idéntico y mismo «Día/Parte N»; ante la duda, no empareja (se asigna a mano)."""
    cap = set(_norm(re.split(r"[\n(]", it.get("caption") or "")[0]))
    tag = _num_tag(it.get("caption"))
    best, score = None, 0.0
    if len(cap) >= 4:
        for e in libres:
            tw = set(_norm(re.split(r"[\n(]", e["title"])[0]))
            if len(tw) < 4 or (tag and _num_tag(e["title"]) and _num_tag(e["title"]) != tag):
                continue
            sc = len(cap & tw) / max(len(cap), len(tw))
            if sc > score:
                best, score = e, sc
    return best if score >= 0.85 else None


def _exactas_view(done=None):
    pend = db.get_settings().get("exactas_pend") or []
    libres = [e for e in insights.rows() if not e.get("tiktok_id")]
    libres.sort(key=lambda e: (e["series"], e["title"]))
    return render_template("exactas.html", done=done, pend=pend, libres=libres)


@app.route("/curvas/exactas", methods=["GET", "POST"])
def curvas_exactas():
    """Carga curvas exactas (segundo a segundo) sacadas de TikTok Studio web. Entrada: lista JSON de vídeos."""
    if request.method == "GET":
        return _exactas_view()
    try:
        items = json.loads(request.form.get("datos") or "[]")
        assert isinstance(items, list)
    except Exception:
        flash("Ese texto no es una lista JSON válida.")
        return redirect(url_for("curvas_exactas"))
    _limpiar_exactas()
    eps = insights.rows()
    by_tt = {str(e["tiktok_id"]): e for e in eps if e.get("tiktok_id")}
    libres = [e for e in eps if not e.get("tiktok_id")]
    pend = {str(x.get("tiktok_id")): x for x in db.get_settings().get("exactas_pend") or []}
    done = []
    for it in items:
        if not isinstance(it, dict) or not it.get("tiktok_id"):
            continue
        ret = [{"t": int(p["t"]), "pct": float(p["pct"])} for p in it.get("retention") or [] if isinstance(p, dict) and "t" in p and "pct" in p]
        if len(ret) < 5:
            continue
        tid = str(it["tiktok_id"])
        ep = by_tt.get(tid) or _exacta_match(it, libres)
        if ep is None:
            pend[tid] = {**{k: it.get(k) for k in ("tiktok_id", "caption", "avg_watch_s", "full_watch_pct", "duration_s")}, "retention": ret}
            continue
        _exacta_guardar(ep, it, ret)
        pend.pop(tid, None)
        libres = [e for e in libres if e["id"] != ep["id"]]
        done.append({"title": ep["title"], "n": len(ret), "id": ep["id"], "caption": (it.get("caption") or "")[:70]})
    db.save_settings({"exactas_pend": list(pend.values())})
    return _exactas_view(done)


@app.post("/curvas/exactas/asignar")
def curvas_exactas_asignar():
    tid, eid = request.form.get("tiktok_id") or "", request.form.get("eid", type=int)
    pend = db.get_settings().get("exactas_pend") or []
    it = next((x for x in pend if str(x.get("tiktok_id")) == tid), None)
    ep = db.query("SELECT id, title, tiktok_id FROM episodes WHERE id = %s", (eid,), one=True) if eid else None
    if not it or not ep:
        flash("Elige un episodio.")
        return redirect(url_for("curvas_exactas"))
    if ep["tiktok_id"] and ep["tiktok_id"] != tid:
        db.query("UPDATE episodes SET tiktok_id = NULL WHERE id = %s", (eid,))
    _exacta_guardar(ep, it, it["retention"])
    db.save_settings({"exactas_pend": [x for x in pend if str(x.get("tiktok_id")) != tid]})
    flash(f"Curva asignada a «{ep['title'][:50]}».")
    return redirect(url_for("curvas_exactas"))


@app.post("/pendientes/releer")
def pendientes_releer():
    if _relec_status().get("running"):
        flash("Ya hay una relectura en marcha.")
        return redirect(url_for("pendientes", f="dudosa"))
    ids = [r["id"] for r in insights.rows() if insights.curve_issues(r) and r.get("n_captures")]
    if not ids:
        flash("No hay capturas guardadas de los vídeos con curva dudosa: hay que subirlas de nuevo.")
        return redirect(url_for("pendientes", f="dudosa"))
    threading.Thread(target=_releer_bg, args=(ids,), daemon=True).start()
    flash(f"Releyendo la curva de {len(ids)} vídeos; recarga en un par de minutos.")
    return redirect(url_for("pendientes", f="dudosa"))


def _back(eid):
    if request.form.get("next") == "pendientes":
        return redirect(url_for("pendientes", f=request.form.get("f", "")) + f"#e{eid}")
    return redirect(url_for("episodio", eid=eid))


@app.post("/e/<int:eid>/analitica")
def analitica(eid):
    if not db.query("SELECT 1 FROM episodes WHERE id = %s", (eid,), one=True):
        return "No existe ese episodio", 404
    files = [f for f in request.files.getlist("capturas") if f.filename][:MAX_IMAGES]
    if not files:
        flash("Sube al menos una captura.")
        return _back(eid)
    blobs = [f.read() for f in files]
    try:
        data = analyzer.extract_analytics(blobs, duration_hint=db.query(
            "SELECT duration_s FROM episodes WHERE id = %s", (eid,), one=True)["duration_s"])
    except Exception as exc:
        flash(f"No pude leer las capturas: {exc}")
        return _back(eid)
    found = [lab for k, lab in (("views", "vistas"), ("avg_watch_s", "media vista"), ("full_watch_pct", "% completo"), ("fyp_pct", "% Para ti"), ("revenue", "$")) if data.get(k) is not None]
    if data.get("retention"):
        found.append(f"curva de {len(data['retention'])} puntos" + (" (leída del gráfico)" if data.get("retention_src") == "pixeles" else " (estimada)"))
    if not found and not any(data.get(k) is not None for k in ("likes", "comments", "shares", "saves", "new_followers", "fyp_pct")):
        flash("No distingo datos en esas capturas. Prueba con la pantalla de analíticas del vídeo (resumen y retención).")
        return _back(eid)
    _insert_snapshot(eid, request.form.get("label"), data)
    _save_captures(eid, blobs)
    flash("Leído: " + (", ".join(found) or "métricas sueltas") + ".")
    return _back(eid)


RET_RE = re.compile(r"(\d+(?::\d{1,2})?)\s*[=\s]\s*(\d+(?:[.,]\d+)?)\s*%?")


@app.post("/e/<int:eid>/fotograma")
def fotograma(eid):
    f = request.files.get("imagen")
    if not f or not f.filename:
        flash("Sube una captura del primer fotograma del vídeo.")
        return _back(eid)
    try:
        res = brain.analyze_frame(f.read())
    except Exception as exc:
        flash(f"No pude analizar el fotograma: {exc}")
        return _back(eid)
    db.query("UPDATE episodes SET frame0 = %s WHERE id = %s", (db.json_(res), eid))
    flash(f"Fotograma 0 analizado: nota {res['nota']}/10.")
    return _back(eid)


TONOS = ["Drama tierno y familiar", "Misterio que se va destapando", "Superación (alguien que lucha por algo)", "Reencuentro y perdón", "Comedia tierna con fondo emotivo"]


@app.route("/crear-serie", methods=["GET", "POST"])
def crear_serie():
    if request.method == "POST":
        if creator.is_running():
            flash("Ya hay una serie creándose; espera a que termine.")
            return redirect(url_for("crear_serie"))
        f = request.form
        n = min(max(f.get("n", type=int) or 10, 3), 30)
        tono = f.get("tono") if f.get("tono") in TONOS else TONOS[0]
        creator.start(f.get("name", "").strip(), f.get("idea", ""), n, tono)
        return redirect(url_for("crear_serie"))
    job = creator.status()
    return render_template("crear_serie.html", job=job, running=creator.is_running(), tonos=TONOS,
                           interrupted=bool(job.get("running")) and not creator.is_running())


@app.post("/guia/<int:sid>/rehacer")
def guia_rehacer(sid):
    if creator.is_running():
        flash("Ya hay un trabajo de series en marcha; espera a que termine.")
    else:
        creator.start_rebuild(sid, max(1, request.form.get("desde", type=int) or 1))
    return redirect(url_for("crear_serie"))


@app.get("/crear-serie/estado")
def crear_serie_estado():
    job = creator.status()
    return jsonify({"running": creator.is_running(), "step": job.get("step"), "done": job.get("done"), "total": job.get("total")})


@app.route("/experimentos", methods=["GET", "POST"])
def experimentos():
    if request.method == "POST":
        f = request.form
        name, a, b = f.get("name", "").strip(), f.get("a", "").strip(), f.get("b", "").strip()
        if not (name and a and b):
            flash("Pon nombre, opción A y opción B.")
            return redirect(url_for("experimentos"))
        db.query("UPDATE experiments SET active = false WHERE active")
        db.query("INSERT INTO experiments(name, a, b, metric) VALUES (%s, %s, %s, %s)",
                 (name, a, b, f.get("metric") if f.get("metric") in brain.EXP_METRICS else "ret5"))
        flash("Experimento activo. Márcalo al generar: el scanner alterna A y B.")
        return redirect(url_for("experimentos"))
    exps = db.query("SELECT * FROM experiments ORDER BY active DESC, id DESC")
    for e in exps:
        e["res"] = brain.experiment_results(e)
    return render_template("experimentos.html", exps=exps, metrics=brain.EXP_METRICS)


@app.post("/experimentos/<int:xid>/cerrar")
def experimento_cerrar(xid):
    db.query("UPDATE experiments SET active = false WHERE id = %s", (xid,))
    return redirect(url_for("experimentos"))


@app.post("/e/<int:eid>/manual")
def manual(eid):
    if not db.query("SELECT 1 FROM episodes WHERE id = %s", (eid,), one=True):
        return "No existe ese episodio", 404
    f = request.form
    ret = []
    for t, pct in RET_RE.findall(f.get("retention", "")):
        sec, val = analyzer.to_seconds(t), analyzer.to_num(pct)
        if sec is not None and val is not None:
            ret.append({"t": int(round(sec)), "pct": val})
    d = {k: analyzer.to_int(f.get(k)) for k in ("views", "likes", "comments", "shares", "saves", "new_followers")}
    d.update({k: analyzer.to_num(f.get(k)) for k in ("full_watch_pct", "fyp_pct", "revenue")})
    src = {k: analyzer.to_num(f.get("src_" + k)) for k in ("for_you", "following", "profile", "search", "sound", "other")}
    d["sources"] = {k: v for k, v in src.items() if v is not None} or None
    if d["fyp_pct"] is None and d["sources"] and "for_you" in d["sources"]:
        d["fyp_pct"] = d["sources"]["for_you"]
    d.update({k: analyzer.to_seconds(f.get(k)) for k in ("avg_watch_s", "duration_s")})
    d["retention"] = sorted({p["t"]: p for p in ret}.values(), key=lambda p: p["t"])
    if not any(v for k, v in d.items() if k not in ("retention", "sources")) and not d["retention"] and not d["sources"]:
        flash("Rellena al menos un dato.")
        return redirect(url_for("episodio", eid=eid))
    _insert_snapshot(eid, f.get("label"), d)
    return redirect(url_for("episodio", eid=eid))


@app.post("/s/<int:sid>/borrar")
def borrar_snapshot(sid):
    row = db.query("DELETE FROM snapshots WHERE id = %s RETURNING episode_id", (sid,), one=True)
    _refresh_rules()
    return redirect(url_for("episodio", eid=row["episode_id"]) if row else url_for("episodios"))


# ---------- comparar ----------
@app.get("/comparar")
def comparar():
    ids = [int(x) for x in request.args.getlist("ids") if x.isdigit()][:5]
    chosen = [r for r in insights.rows() if r["id"] in ids]
    if len(chosen) < 2:
        flash("Elige al menos 2 episodios para comparar.")
        return redirect(url_for("episodios"))
    lines = [{"label": r["title"][:28], "points": r["retention"]} for r in chosen if r["retention"]]
    chart = charts.retention_chart(lines, 60) if lines else None
    return render_template("comparar.html", eps=chosen, chart=chart, legend=charts.legend(lines) if lines else None)


# ---------- vídeos incompletos ----------
PEND_FILTERS = [("falta", "Falta algo"), ("dudosa", "Curva dudosa"), ("sinverif", "Curva sin verificar"), ("guion", "Sin guion"), ("curva", "Sin curva"), ("media", "Sin media vista"),
                ("completo", "Sin % completo"), ("publico", "Sin «Para ti»"), ("hechos", "Completos")]


@app.get("/pendientes")
def pendientes():
    data = insights.rows()
    f = request.args.get("f", "falta")
    for r in data:
        r["miss"] = insights.missing(r)
        r["n_points"] = len(r.get("retention") or [])
        r["dudas"] = insights.curve_issues(r)
        r["cstate"] = insights.curve_state(r)
    shown = {"hechos": [r for r in data if not r["miss"]], "falta": [r for r in data if r["miss"]], "dudosa": [r for r in data if r["dudas"]],
             "sinverif": [r for r in data if r["cstate"] == "sin_verificar"]}.get(
        f, [r for r in data if f in r["miss"]])
    shown.sort(key=lambda r: -(r["views"] or 0))
    return render_template("pendientes.html", items=shown, cov=insights.coverage(data), f=f, filters=PEND_FILTERS,
                           n_dudosas=len([r for r in data if r["dudas"]]), n_verif=len([r for r in data if r["cstate"] == "verificada"]), n_sinverif=len([r for r in data if r["cstate"] == "sin_verificar"]), n_releer=len([r for r in data if r["dudas"] and r.get("n_captures")]), relec=_relec_status(),
                           por_analizar=len(study.pending('solo')), n_incomplete=study.incomplete(), running=study.is_running(), job=study.status())


# ---------- subida en lote ----------
LOTE_MAX = 24


def _norm(t):
    return re.sub(r"[^a-z0-9áéíóúñü ]+", " ", (t or "").lower()).split()


def _pub(d):
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})", str(d.get("published") or ""))
    if not m:
        return None
    try:
        return datetime(*map(int, m.groups()))
    except ValueError:
        return None


def _num_tag(text):
    m = re.search(r"(parte|día|dia)\s*(\d+)", (text or "").lower())
    return (("dia" if m.group(1) in ("día", "dia") else "parte"), m.group(2)) if m else None


def _match(d, eps):
    """Episodio de una captura: 1) fecha y hora de publicación, 2) texto de la portada o título, 3) vistas."""
    when = _pub(d)
    if when:
        near = [e for e in eps if e["published_at"] and
                abs((e["published_at"].astimezone(TZ).replace(tzinfo=None) - when).total_seconds()) <= 150]
        dur = d.get("duration_s")
        if len(near) > 1 and dur:
            near = [e for e in near if e["ep_duration"] and abs(e["ep_duration"] - dur) <= 3] or near
        if len(near) == 1:
            return near[0]
    tag = _num_tag(d.get("cover_text") or d.get("caption"))
    if tag:
        hits = [e for e in eps if _num_tag(e["title"]) == tag]
        if len(hits) == 1:
            return hits[0]
    cap = set(_norm(d.get("caption") or d.get("cover_text")))
    best, score = None, 0.0
    if len(cap) >= 3:
        for e in eps:
            tw = set(_norm(e["title"]))
            s = len(cap & tw) / max(1, min(len(cap), len(tw)))
            if s > score:
                best, score = e, s
    if best and score >= 0.6:
        return best
    v = d.get("views")
    if v:
        near = [e for e in eps if e["views"] and abs(e["views"] - v) <= 0.04 * max(e["views"], v)]
        if len(near) == 1:
            return near[0]
    return None


def _merge(group):
    out = {"retention": []}
    pts = {}
    for d in group:
        for k, v in d.items():
            if k == "retention":
                for p in v:
                    pts.setdefault(p["t"], p)
            elif out.get(k) is None and v is not None:
                out[k] = v
    out["retention"] = sorted(pts.values(), key=lambda p: p["t"])
    return out


def _group_results(results, eps):
    groups = []
    for d in results:
        ep = _match(d, eps)
        has_id = ep is not None or d.get("caption") or d.get("views")
        cur = groups[-1] if groups else None
        if ep is not None:
            if not (cur and cur["ep"] and cur["ep"]["id"] == ep["id"]):
                cur = None
            if cur is None:
                cur = {"ep": ep, "items": [], "caption": d.get("caption")}
                groups.append(cur)
        elif has_id or cur is None:
            if not (cur and not cur["ep"] and not has_id):
                cur = {"ep": None, "items": [], "caption": d.get("caption")}
                groups.append(cur)
        cur["items"].append(d)
    return groups


@app.post("/pendientes/lote")
def pendientes_lote():
    files = [f for f in request.files.getlist("capturas") if f.filename]
    if not files:
        flash("Elige las capturas.")
        return redirect(url_for("pendientes"))
    skipped = max(0, len(files) - LOTE_MAX)
    blobs = [f.read() for f in files[:LOTE_MAX]]

    def one(ib):
        try:
            d = analyzer.extract_analytics([ib[1]])
            d["_i"] = ib[0]
            return d, None
        except Exception as exc:
            return None, str(exc)
    with ThreadPoolExecutor(max_workers=4) as pool:
        res = list(pool.map(one, list(enumerate(blobs))))
    errors = [e for _, e in res if e]
    eps = insights.rows()
    done, lost = [], []
    for g in _group_results([d for d, _ in res if d], eps):
        merged = _merge(g["items"])
        if g["ep"] is None:
            lost.append({"caption": g["caption"], "n": len(g["items"]), "views": merged.get("views")})
            continue
        found = [lab for k, lab in (("views", "vistas"), ("avg_watch_s", "media vista"), ("full_watch_pct", "% completo"), ("fyp_pct", "% Para ti"), ("revenue", "$")) if merged.get(k) is not None]
        if merged["retention"]:
            found.append(f"curva de {len(merged['retention'])} puntos")
        if not found:
            lost.append({"caption": g["ep"]["title"], "n": len(g["items"]), "views": None})
            continue
        _insert_snapshot(g["ep"]["id"], "captura", merged)
        _save_captures(g["ep"]["id"], [blobs[d["_i"]] for d in g["items"] if d.get("_i") is not None])
        done.append({"ep": g["ep"], "found": found, "n": len(g["items"])})
    return render_template("lote.html", done=done, lost=lost, errors=errors, skipped=skipped, total=len(blobs))


# ---------- playbook ----------
@app.get("/playbook")
def playbook():
    data = insights.rows()
    if data and not db.query("SELECT 1 FROM rules LIMIT 1", one=True):
        _refresh_rules()
    rules = db.query("SELECT * FROM rules ORDER BY active DESC, (source = 'manual') DESC, (source = 'claude') DESC, evidence_n DESC, id")
    with_data = [r for r in data if r["views"]]
    ranked = sorted(with_data, key=lambda r: -r["views"])
    cov = insights.coverage(data)
    cov["views"] = len(with_data)
    sc = study.counts(data)
    try:
        receta = brain.recipe(request.args.get("serie", type=int))
    except Exception:
        receta = {"n": 0, "segments": []}
    try:
        patrones = desglose.patterns()
    except Exception:
        patrones = {"n": 0, "items": []}
    return render_template("playbook.html", patrones=patrones, receta=receta, rseries=db.query("SELECT id, name FROM series ORDER BY name"), rsel=request.args.get("serie", type=int), rules=rules, cov=cov, top=ranked[:5], summary=db.get_settings().get("study_summary") or {}, account=db.get_settings().get("study_account") or {},
                           job=study.status(), running=study.is_running(), sc=sc,
                           bottom=ranked[-5:][::-1] if len(ranked) > 10 else [])


@app.post("/playbook/recalcular")
def playbook_recalcular():
    flash(f"Recalculado: {insights.refresh_auto_rules()} patrones detectados.")
    return redirect(url_for("playbook"))


@app.post("/playbook/claude")
def playbook_claude():
    try:
        if sum(1 for r in insights.rows() if (r.get("study") or {}).get("veredicto") and not insights.missing(r)) >= 3:
            flash(f"Resumen actualizado y {study.summarize()[1]} reglas redactadas.")
        else:
            flash(f"Claude redactó {generator.write_rules()} reglas.")
    except Exception as exc:
        flash(f"No pude redactar las reglas: {exc}")
    return redirect(url_for("playbook"))


ETAPAS = {"solo": "① Estudio de cada vídeo", "comparacion": "② Comparación con los otros vídeos", "final": "③ Estudio final de cada vídeo", "scan": "SCAN de la cuenta y final"}


@app.post("/estudio/lanzar")
def estudio_lanzar():
    etapa = request.form.get("etapa", "solo")
    back = url_for("pendientes") if request.form.get("next") == "pendientes" else url_for("playbook")
    if etapa not in ETAPAS:
        return redirect(back)
    sc = study.counts()
    if etapa != "solo" and not sc["enabled"]:
        flash("Las fases ②, ③ y el SCAN están desactivadas por ahora. Solo funciona la ①.")
    elif etapa != "solo" and not sc["unlocked"]:
        flash(f"Esta etapa se activa con {sc['min']} vídeos completos (hay {sc['complete']}).")
    elif etapa == "scan" and sc["final"] < 3:
        flash("El scan necesita al menos 3 vídeos con los 3 estudios hechos.")
    elif study.start(etapa):
        flash(f"{ETAPAS[etapa]} en marcha. Puedes cerrar la página, sigue sola.")
    else:
        flash("Ya hay un estudio en marcha.")
    return redirect(back)


@app.get("/estudio/estado")
def estudio_estado():
    st = study.status()
    return jsonify({"running": study.is_running(), "total": st.get("total", 0), "done": st.get("done", 0),
                    "errors": st.get("errors", 0), "error": st.get("error"), "phase": st.get("phase")})


@app.post("/estudio/resumen")
def estudio_resumen():
    try:
        flash(f"Estudio final actualizado y {study.summarize()[1]} reglas redactadas.")
    except Exception as exc:
        flash(f"No pude hacer el estudio final: {exc}")
    return redirect(url_for("playbook"))


@app.post("/estudio/cuenta")
def estudio_cuenta():
    try:
        r = study.account_study()
        flash(f"Estudio de cuenta hecho con {r['n']} vídeos completos.")
    except Exception as exc:
        flash(f"No pude estudiar la cuenta: {exc}")
    return redirect(url_for("playbook"))


@app.post("/e/<int:eid>/estudiar")
def estudiar(eid):
    if not db.query("SELECT 1 FROM episodes WHERE id = %s", (eid,), one=True):
        return "No existe ese episodio", 404
    try:
        study.study_episode(eid, request.form.get("etapa", "solo"))
    except Exception as exc:
        flash(f"No se estudia hasta tener todo completo — {exc}" if str(exc).startswith("faltan") else f"No pude estudiar el vídeo: {exc}")
    return redirect(url_for("episodio", eid=eid))


@app.post("/playbook/regla")
def playbook_regla():
    text = request.form.get("text", "").strip()
    if text:
        db.query("INSERT INTO rules(text, source, evidence_n, confidence) VALUES (%s, 'manual', 0, 'mía')", (text,))
    return redirect(url_for("playbook"))


@app.post("/playbook/<int:rid>/toggle")
def playbook_toggle(rid):
    db.query("UPDATE rules SET active = NOT active WHERE id = %s", (rid,))
    return redirect(url_for("playbook"))


@app.post("/playbook/<int:rid>/borrar")
def playbook_borrar(rid):
    db.query("DELETE FROM rules WHERE id = %s", (rid,))
    return redirect(url_for("playbook"))


# ---------- generar ----------
@app.route("/generar", methods=["GET", "POST"])
def generar():
    st = db.get_settings()
    series = db.query("SELECT id, name, (guide <> '') AS has_guide FROM series ORDER BY name")
    if request.method == "POST":
        sid = request.form.get("series_id", type=int)
        idea = request.form.get("idea", "")
        suelto = sid == -1
        if suelto:
            sid = db.query("INSERT INTO series(name) VALUES ('Vídeos sueltos') ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id", one=True)["id"]
            cierre = request.form.get("cierre", "dilema")
            st = {**st, "suelto": True, "cierre": cierre if cierre in ("dilema", "pregunta", "nada") else "dilema"}
        if not suelto and request.form.get("dia", type=int):
            idea = f"[Episodio {request.form.get('dia', type=int)}] {idea}".strip()
        n = min(max(request.form.get("n", type=int) or int(st["variants"]), 1), 5)
        if not sid:
            flash("Elige una serie (créala en Series si no existe).")
            return redirect(url_for("generar"))
        dia_n, gan = (None if suelto else request.form.get("dia", type=int)), request.form.get("ganadora", "").strip()
        if dia_n and dia_n > 1 and gan:
            w = (db.query("SELECT guide_winners FROM series WHERE id = %s", (sid,), one=True) or {}).get("guide_winners") or {}
            w[str(dia_n - 1)] = gan
            db.query("UPDATE series SET guide_winners = %s WHERE id = %s", (db.json_(w), sid))
        exp = brain.active_experiment() if request.form.get("usar_exp") else None
        if exp:
            arm = brain.next_arm(exp)
            st = {**st, "exp": {k: exp[k] for k in ("id", "name", "a", "b")}, "exp_arm": arm}
        gid = db.query("INSERT INTO generations(series_id, idea, variants, status, exp) VALUES (%s, %s, '[]', 'running', %s) RETURNING id",
                       (sid, idea, db.json_({"id": exp["id"], "arm": arm, "name": exp["name"], "texto": exp[arm]}) if exp else None), one=True)["id"]
        threading.Thread(target=_generar_bg, args=(gid, sid, idea, n, st, None if suelto else request.form.get("dia", type=int)), daemon=True).start()
        return redirect(url_for("generacion", gid=gid))
    guides = {}
    for r in db.query("SELECT id, name, guide, guide_review, guide_at, guide_rules FROM series WHERE guide <> ''"):
        rules, days = guia.parse(r["guide"])
        if (r["guide_rules"] or "").strip():
            rules = [l.strip() for l in r["guide_rules"].splitlines() if l.strip()]
        est = {d["dia"]: d.get("estado") for d in ((r["guide_review"] or {}).get("dias") or [])}
        for d in days:
            d["estado"] = est.get(d["dia"])
        guides[r["id"]] = {"name": r["name"], "rules": rules, "days": days, "at": r["guide_at"]}
    history = db.query("""SELECT g.id, g.idea, g.created_at, s.name AS series,
                                 jsonb_array_length(g.variants) AS n FROM generations g
                          LEFT JOIN series s ON s.id = g.series_id ORDER BY g.created_at DESC LIMIT 10""")
    exp = brain.active_experiment()
    exp_next = (brain.next_arm(exp), ) if exp else None
    ult = db.query("SELECT series_id FROM generations ORDER BY id DESC LIMIT 1", one=True)
    return render_template("generar.html", last_sid=ult["series_id"] if ult else None, exp=exp, exp_arm=exp_next[0] if exp else None, series=series, st=st, history=history, guides=guides)


def _generar_bg(gid, sid, idea, n, st, dia):
    try:
        variants = generator.generate(sid, idea, n, st, dia)
        db.query("UPDATE generations SET variants = %s, status = 'done', error = '' WHERE id = %s", (db.json_(variants), gid))
    except Exception as exc:
        db.query("UPDATE generations SET status = 'error', error = %s WHERE id = %s", (str(exc)[:1200], gid))


def _gen_state(g):
    if g["status"] == "running" and (datetime.now(g["created_at"].tzinfo) - g["created_at"]).total_seconds() > 720:
        return "interrupted"
    return g["status"]


@app.get("/generar/<int:gid>/estado")
def generacion_estado(gid):
    g = db.query("SELECT status, created_at FROM generations WHERE id = %s", (gid,), one=True)
    return jsonify({"status": _gen_state(g) if g else "missing"})


@app.get("/generar/<int:gid>")
def generacion(gid):
    g = db.query("""SELECT g.*, s.name AS series FROM generations g LEFT JOIN series s ON s.id = g.series_id
                    WHERE g.id = %s""", (gid,), one=True)
    if not g:
        return "No existe esa generación", 404
    g["state"] = _gen_state(g)
    if g["state"] != "done":
        return render_template("generacion.html", g=g)
    for v in g["variants"]:
        v["text"] = generator.assemble(v)
    return render_template("generacion.html", g=g)


@app.post("/generar/<int:gid>/<int:idx>/final")
def generacion_final(gid, idx):
    g = db.query("SELECT series_id, idea, variants, exp FROM generations WHERE id = %s", (gid,), one=True)
    if not g or idx >= len(g["variants"]) or not g["series_id"]:
        return "No existe esa variante", 404
    final = request.form.get("final", "").strip()
    v = g["variants"][idx]
    body = re.split(r"\n\s*CIERRE\b", final)[0].strip()
    if not analyzer.parse_script(body):
        flash("Pega el guion con sus líneas L01, L02…")
        return redirect(url_for("generacion", gid=gid))
    m = re.match(r"\[Episodio (\d+)\]", g["idea"] or "")
    changes, lessons = generator.save_edit(g["series_id"], gid, int(m.group(1)) if m else None, generator.assemble(v), final)
    generator.calibrar(g["series_id"])
    sc = generator.score_variant(body, db.get_settings())
    pred = {"score": sc.get("score"), "model": v.get("pred") or {}}
    kit, n_pub = dict(v.get("kit") or {}), 0
    pb, pc = request.form.get("pub_bloque", "").strip(), request.form.get("pub_comentario", "").strip()
    if pb or pc:
        orig = ((kit.get("bloque") or "") + "\n\n" + (kit.get("comentario") or "")).strip()
        new = (pb + "\n\n" + pc).strip()
        if orig and new != orig:
            n_pub = len(generator.save_edit(g["series_id"], gid, int(m.group(1)) if m else None, orig, new, kind="pub")[0])
        kit.update(bloque=pb, comentario=pc, editado=True)
    row = db.query("INSERT INTO episodes(series_id, title, script, features, pred, exp, pub) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                   (g["series_id"], v["title"], body, db.json_(sc.get("features") or {}), db.json_(pred),
                    db.json_(g["exp"]) if g.get("exp") else None, db.json_(kit) if kit else None), one=True)
    flash(f"Guion personalizado guardado: {len(changes)} cambios en el guion" + (f" y {n_pub} en la publicación" if n_pub else "") + (". Aprendido: " + " · ".join(lessons) if lessons else "."))
    return redirect(url_for("episodio", eid=row["id"]))


@app.post("/generar/<int:gid>/<int:idx>/guardar")
def generacion_guardar(gid, idx):
    g = db.query("SELECT series_id, variants, exp FROM generations WHERE id = %s", (gid,), one=True)
    if not g or idx >= len(g["variants"]) or not g["series_id"]:
        return "No existe esa variante", 404
    v = g["variants"][idx]
    pred = {"score": v.get("score"), "model": v.get("pred") or {}}
    row = db.query("INSERT INTO episodes(series_id, title, script, features, pred, exp, pub) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                   (g["series_id"], v["title"], v["script"], db.json_(v.get("features") or {}), db.json_(pred),
                    db.json_(g["exp"]) if g.get("exp") else None, db.json_(v["kit"]) if v.get("kit") else None), one=True)
    return redirect(url_for("episodio", eid=row["id"]))


# ---------- series ----------
@app.get("/series")
def series_page():
    rows_ = db.query("""SELECT s.id, s.name, s.bible, count(e.id) AS n FROM series s
                        LEFT JOIN episodes e ON e.series_id = s.id GROUP BY s.id ORDER BY s.name""")
    return render_template("series.html", series=rows_)


@app.post("/series/nueva")
def series_nueva():
    name = request.form.get("name", "").strip()
    if name:
        _series_id(name)
    return redirect(url_for("series_page"))


@app.post("/series/<int:sid>")
def series_guardar(sid):
    db.query("UPDATE series SET bible = %s WHERE id = %s", (request.form.get("bible", ""), sid))
    flash("Biblia guardada.")
    return redirect(url_for("series_page"))


# ---------- guía de la serie ----------
@app.route("/guia", methods=["GET", "POST"])
def guia_page():
    if request.method == "POST":
        name = request.form.get("series", "").strip()
        text = request.form.get("guia", "").strip()
        if not name or not text:
            flash("Pon la serie y pega la guía.")
            return redirect(url_for("guia_page"))
        sid = _series_id(name)
        db.query("UPDATE series SET guide = %s, guide_orig = %s, guide_review = NULL, guide_at = now() WHERE id = %s", (text, text, sid))
        if request.form.get("accion") == "guardar":
            flash("Guía guardada sin corregir.")
            return redirect(url_for("guia_page", serie=sid))
        if not guia.start(sid, text, request.form.get("publicados", type=int) or 0):
            flash("Ya hay una guía corrigiéndose; espera a que termine.")
        return redirect(url_for("guia_page", serie=sid))
    sid = request.args.get("serie", type=int)
    names = db.query("SELECT id, name, (guide <> '') AS has FROM series ORDER BY name")
    cur = next((r for r in names if r["id"] == sid), None)
    serie = db.query("SELECT id, name, guide, guide_orig, guide_review, guide_at, guide_rules, guide_forbidden, guide_story FROM series WHERE id = %s", (sid,), one=True) if cur else None
    days = guia.split_days(serie["guide"])[1] if serie and serie["guide"] else []
    job = guia.status()
    return render_template("guia.html", names=[r["name"] for r in names], rows=names, serie=serie, ndays=len(days),
                           job=job, running=guia.is_running(),
                           interrupted=bool(job.get("running")) and not guia.is_running() and bool(serie) and job.get("series_id") == serie["id"])


@app.get("/guia/estado")
def guia_estado():
    st = guia.status()
    return jsonify(running=guia.is_running(), total=st.get("total", 0), done=st.get("done", 0),
                   error=st.get("error"), series_id=st.get("series_id"))


@app.post("/guia/<int:sid>/recorregir")
def guia_recorregir(sid):
    row = db.query("SELECT guide, guide_review FROM series WHERE id = %s", (sid,), one=True)
    if not row or not row["guide"].strip():
        flash("Esa serie no tiene guía guardada.")
    elif not guia.start(sid, row["guide"], request.form.get("publicados", type=int) or (row["guide_review"] or {}).get("publicados", 0)):
        flash("Ya hay una guía corrigiéndose; espera a que termine.")
    return redirect(url_for("guia_page", serie=sid))


@app.post("/guia/<int:sid>/partes")
def guia_partes(sid):
    f = request.form
    todo = guia.split_parts(f.get("todo", "")) if f.get("todo", "").strip() else {}
    vals = {k: (todo.get(k) or f.get(k, "")).strip() for k in ("reglas", "prohibido", "historia")}
    db.query("UPDATE series SET guide_rules = %s, guide_forbidden = %s, guide_story = %s WHERE id = %s",
             (vals["reglas"], vals["prohibido"], vals["historia"], sid))
    flash("Partes guardadas: " + ", ".join(k for k, v in vals.items() if v) + ".")
    return redirect(url_for("guia_page", serie=sid))


@app.post("/guia/<int:sid>/parte/<campo>")
def guia_parte(sid, campo):
    col = {"historia": "guide_story", "reglas": "guide_rules", "prohibido": "guide_forbidden"}.get(campo)
    if not col:
        return "Parte desconocida", 404
    db.query(f"UPDATE series SET {col} = %s WHERE id = %s", (request.form.get("texto", "").strip(), sid))
    flash("Guardado.")
    return redirect(url_for("guia_page", serie=sid, s=campo))


@app.post("/guia/<int:sid>/revisar/<campo>")
def guia_revisar(sid, campo):
    if campo not in guia.PART_AGENTS:
        return "Parte desconocida", 404
    try:
        guia.revisar_parte(sid, campo)
    except Exception as exc:
        flash(f"El agente no pudo revisar: {exc}")
    return redirect(url_for("guia_page", serie=sid, s=campo))


@app.post("/guia/<int:sid>/guardar")
def guia_guardar(sid):
    text = request.form.get("guia", "").strip()
    db.query("UPDATE series SET guide = %s WHERE id = %s", (text, sid))
    flash("Guía guardada tal cual (sin corregir).")
    return redirect(url_for("guia_page", serie=sid))


# ---------- ajustes ----------
@app.route("/ajustes", methods=["GET", "POST"])
def ajustes():
    if request.method == "POST":
        f, d = request.form, db.DEFAULTS
        vals = {k: (_float(f.get(k)) if _float(f.get(k)) is not None else d[k])
                for k in ("duration_min", "duration_max", "reveal_max_s", "lesson_max_s", "variants")}
        vals["checklist"] = f.get("checklist", "").strip() or d["checklist"]
        db.save_settings(vals)
        flash("Ajustes guardados.")
        return redirect(url_for("ajustes"))
    estado = {"api_key": bool(os.environ.get("ANTHROPIC_API_KEY")), "extract_model": analyzer.MODEL,
              "gen_model": generator.GEN_MODEL}
    return render_template("ajustes.html", st=db.get_settings(), estado=estado)


@app.post("/ajustes/probar")
def ajustes_probar():
    try:
        flash(f"Claude responde: «{analyzer.ping()}» con el modelo {analyzer.MODEL}.")
    except Exception as exc:
        flash(f"Claude no responde: {type(exc).__name__}: {exc}")
    return redirect(url_for("ajustes"))


@app.get("/exportar.json")
def exportar():
    dump = {t: db.query(f"SELECT * FROM {t} ORDER BY id") for t in ("series", "episodes", "snapshots", "rules", "generations")}
    dump["settings"] = db.get_settings()
    return Response(json.dumps(dump, ensure_ascii=False, default=str, indent=1), mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=guion-scanner.json"})


# ---------- diagnóstico ----------
@app.get("/diagnostico")
def diagnostico():
    """Revisión de calibrado: datos que faltan o no cuadran, y lo que eso le quita al generador."""
    data = insights.rows()
    st = db.get_settings()
    checks = []

    def add(nivel, titulo, detalle, items=None):
        checks.append({"nivel": nivel, "titulo": titulo, "detalle": detalle, "items": items or []})

    lnk = lambda r: {"id": r["id"], "t": f"{r['series'][:16]} · {r['title'][:60]}" + (f" · {r['views']:,} vistas".replace(",", ".") if r.get("views") else "")}
    estados = {}
    for r in data:
        estados.setdefault(insights.curve_state(r), []).append(r)
    exact = [r for r in data if r.get("ret_src") == "tiktok"]
    add("ok", f"{len(exact)} curvas exactas de TikTok Studio", f"{len(estados.get('verificada', []))} verificadas en total; son las que usa la receta.")
    if estados.get("dudosa"):
        add("mal", f"{len(estados['dudosa'])} curvas dudosas", "No entran en la receta. Hay que leerlas otra vez de TikTok Studio.", [lnk(r) for r in estados["dudosa"]])
    if estados.get("sin_verificar"):
        add("aviso", f"{len(estados['sin_verificar'])} curvas sin verificar", "Les falta el tiempo medio visto.", [lnk(r) for r in estados["sin_verificar"]])
    keep = {r["id"] for r in insights.sin_duplicados(data)}
    dups = [r for r in data if r["id"] not in keep]
    if dups:
        add("mal", f"{len(dups)} episodios duplicados", "Mismo título que otro episodio con más datos. El scanner ya los ignora al generar, pero conviene borrarlos.", [lnk(r) for r in dups])
    unicos = [r for r in data if r["id"] in keep]
    sin_guion = sorted((r for r in unicos if not (r.get("script") or "").strip() and r.get("views")), key=lambda r: -(r["views"] or 0))
    if sin_guion:
        add("aviso", f"{len(sin_guion)} vídeos con datos pero sin guion", "Tienen curva y vistas, pero sin guion el scanner no puede aprender de ellos.", [lnk(r) for r in sin_guion])
    sin_curva = sorted((r for r in unicos if (r.get("script") or "").strip() and len(r.get("retention") or []) < 3), key=lambda r: -(r["views"] or 0))
    if sin_curva:
        add("aviso", f"{len(sin_curva)} episodios con guion pero sin curva", "No cuentan para la receta.", [lnk(r) for r in sin_curva])
    sin_vistas = [r for r in unicos if not r.get("views") and len(r.get("retention") or []) >= 3]
    if sin_vistas:
        add("mal", f"{len(sin_vistas)} vídeos con curva pero sin vistas", "Sin vistas no pueden ser modelo de ningún tramo. Sube la captura del resumen.", [lnk(r) for r in sin_vistas])
    sin_fecha = [r for r in unicos if not r.get("published_at") and len(r.get("retention") or []) >= 3]
    if sin_fecha:
        add("aviso", f"{len(sin_fecha)} vídeos publicados sin fecha", "La fecha ordena los episodios para dar continuidad al siguiente guion.", [lnk(r) for r in sin_fecha])
    desc = []
    for r in exact:
        last = max((p["t"] for p in r["retention"]), default=0)
        if r.get("ep_duration") is None or abs(r["ep_duration"] - last) > 2:
            desc.append({"id": r["id"], "t": f"{r['title'][:50]} · duración guardada {r.get('ep_duration')} s, real {last} s"})
    if desc:
        add("mal", f"{len(desc)} duraciones que no coinciden con TikTok", "La duración reparte las líneas del guion sobre la curva; si está mal, la autopsia señala líneas equivocadas.", desc)
    else:
        add("ok", "Duraciones", "La duración de todos los vídeos con curva exacta coincide con TikTok.")
    wps = insights.measured_wps(data)
    por_serie = []
    for sid, nombre in {(r["series_id"], r["series"]) for r in data}:
        w = insights.measured_wps(data, sid)
        if w and wps and abs(w - wps) >= 0.1 and len([r for r in data if r["series_id"] == sid and r.get("ret_src") == "tiktok"]) >= 3:
            por_serie.append(f"{nombre}: {w}")
    if wps:
        add("ok" if abs(wps - 2.4) < 0.05 else "aviso", f"Ritmo de voz medido: {wps} palabras por segundo",
            f"Es la mediana de la cuenta. Al generar se usa el ritmo de los últimos vídeos de la propia serie cuando hay 3 o más"
            + (f" ({'; '.join(sorted(por_serie))})." if por_serie else "."))
    else:
        add("aviso", "Ritmo de voz sin medir", "Hacen falta 10 vídeos con guion y curva exacta; mientras tanto se usa 2,4 palabras por segundo.")
    n_dg = db.query("SELECT count(*) AS n FROM breakdowns WHERE status = 'ok'", one=True)["n"]
    add("ok" if n_dg >= 5 else "aviso", f"{n_dg} vídeos desglosados (audio e imagen)",
        f"Con el vídeo desglosado, la autopsia y la receta usan el segundo real de cada línea en vez de estimarlo. Hay {len(desglose.pending_packages())} vídeos preparados por desglosar en la página 🎞 Desglose de vídeos.")
    pend = st.get("exactas_pend") or []
    if pend:
        add("aviso", f"{len(pend)} curvas exactas sin episodio", "Leídas de TikTok pero sin asignar. Asígnalas en «Curvas exactas».", [{"id": None, "t": (x.get("caption") or str(x.get("tiktok_id")))[:80]} for x in pend])
    try:
        rc = brain.recipe()
    except Exception as exc:
        rc = {"n": 0, "segments": []}
        add("mal", "La receta falla", str(exc)[:200])
    if len(rc["segments"]) == 4:
        add("ok", f"Receta completa: 4 tramos con {rc['n']} vídeos", " · ".join(f"{s['key']}: {s['best']['title'][:28]} ({s['best']['keep']:.0f} {s.get('unit', '%')})" for s in rc["segments"]))
    else:
        add("mal", f"Receta incompleta: {len(rc['segments'])} de 4 tramos", "Faltan vídeos con guion y curva verificada.")
    viejas = study.pending("solo", data)
    if viejas:
        add("aviso", f"{len(viejas)} estudios de la IA desactualizados", "Se hicieron con las curvas antiguas (leídas de capturas). Relánzalos desde Pendientes → «Estudiar» para que las reglas aprendidas salgan de las curvas exactas.")
    reglas_ia = db.query("SELECT count(*) AS n FROM rules WHERE active AND source = 'claude'", one=True)["n"]
    if reglas_ia:
        add("aviso", f"{reglas_ia} reglas escritas por la IA siguen activas", "Salieron del estudio con las curvas antiguas y el generador las recibe como «reglas aprendidas». Desactívalas en Playbook o recalcúlalas después de rehacer los estudios.")
    orden = {"mal": 0, "aviso": 1, "ok": 2}
    checks.sort(key=lambda c: orden[c["nivel"]])
    return render_template("diagnostico.html", checks=checks, n={k: sum(1 for c in checks if c["nivel"] == k) for k in orden})


# ---------- precisión y predictor ----------
@app.get("/precision")
def precision():
    data = insights.rows()
    models = {t: predictor.train(t, data) for t in predictor.TARGETS}
    done = []
    for r in data:
        p = r.get("pred")
        if p and r["views"] is not None:
            done.append({"id": r["id"], "title": r["title"], "score": p.get("score"),
                         "pred": (p.get("model") or {}).get("ret14"), "real14": r["m"]["ret14"],
                         "real_full": r["m"]["full_watch_pct"]})
    pairs = [(d["score"], d["real14"]) for d in done if d["score"] is not None and d["real14"] is not None]
    r_ = insights.pearson([p[0] for p in pairs], [p[1] for p in pairs]) if pairs else None
    errs = [abs(d["pred"]["value"] - d["real14"]) for d in done if d["pred"] and d["real14"] is not None]
    return render_template("precision.html", models=models, labels=predictor.TARGETS, done=done, n_pairs=len(pairs),
                           r=r_, hit=sum(errs) / len(errs) if errs else None, n_hit=len(errs))


# ---------- importar desde Metricool ----------
BUNDLED = os.path.join(os.path.dirname(__file__), "data", "metricool_tiktok.json")
SCRIPTS = os.path.join(os.path.dirname(__file__), "data", "scripts_metricool.json")


def _series_for(source):
    folder, name = (source.split("/") + [""])[:2]
    if folder == "mateo30":
        return "La carta de Mateo (Navidad)" if re.match(r"guion_d[12]\d\d\.py", name) else "Mateo: 30 días"
    if folder == "cartas30":
        return "Mini episodios sueltos" if name.startswith("guion_dm") else "Cartas para papá"
    return {"mateo-pov": "Mateo: partes POV", "cuaderno-pov": "El cuaderno de la abuela",
            "escuelita30": "La escuelita de doña Rosa", "vale30": "30 días sin celular",
            "descargas": "Pinti tips y mitos"}.get(folder)


def _bundled_rows():
    with open(BUNDLED, encoding="utf-8") as fh:
        rows = json.load(fh)
    try:
        with open(SCRIPTS, encoding="utf-8") as fh:
            scripts = json.load(fh)
    except Exception:
        scripts = {}
    for r in rows:
        s = scripts.get(str(r.get("created")))
        if s:
            r["script"], r["script_source"], r["script_match"] = s["script"], s["source"], s["match"]
            r["series"] = _series_for(s["source"])
    return rows


def _import_rows(rows, series_name="escribirconpinti (Metricool)"):
    default_sid, new, upd, jobs = _series_id(series_name), 0, 0, []
    for r in rows:
        created = str(r.get("created") or "")
        if len(created) != 14 or not created.isdigit():
            continue
        ext = "tt:" + created
        pub = f"{created[:4]}-{created[4:6]}-{created[6:8]} {created[8:10]}:{created[10:12]}:{created[12:]}"
        sid = _series_id(r["series"]) if r.get("series") else default_sid
        ep = db.query("SELECT id FROM episodes WHERE external_id = %s", (ext,), one=True)
        title = str(r.get("title") or "Sin título").strip()[:200]
        dur = analyzer.to_seconds(r.get("duration_s"))
        if ep:
            eid, upd = ep["id"], upd + 1
            db.query("""UPDATE episodes SET duration_s = COALESCE(duration_s, %s), series_id = CASE WHEN series_id = %s THEN %s ELSE series_id END,
                        published_at = (%s)::timestamp AT TIME ZONE 'UTC' WHERE id = %s""", (dur, default_sid, sid, pub, eid))
        else:
            eid, new = db.query(
                """INSERT INTO episodes(series_id, title, script, duration_s, published_at, features, external_id)
                   VALUES (%s, %s, '', %s, (%s)::timestamp AT TIME ZONE 'UTC', '{}', %s) RETURNING id""",
                (sid, title, dur, pub, ext), one=True)["id"], new + 1
        if r.get("video_id"):
            db.query("UPDATE episodes SET tiktok_id = %s WHERE id = %s", (str(r["video_id"]), eid))
        if (r.get("cover_url") or r.get("video_id")) and not db.query(
                "SELECT 1 FROM episodes WHERE id = %s AND cover IS NOT NULL", (eid,), one=True):
            jobs.append((eid, r.get("cover_url"), r.get("video_id")))
        if r.get("script"):
            cur = db.query("SELECT script, duration_s, features FROM episodes WHERE id = %s", (eid,), one=True)
            if not cur["script"].strip():
                feats = analyzer.build_features(analyzer.parse_script(r["script"]), cur["duration_s"], None)
                feats["script_source"] = f"{r.get('script_source', '')} ({r.get('script_match', '')})"
                db.query("UPDATE episodes SET script = %s, features = %s WHERE id = %s", (r["script"], db.json_(feats), eid))
        db.query("DELETE FROM snapshots WHERE episode_id = %s AND label = 'metricool'", (eid,))
        d = {k: analyzer.to_int(r.get(k)) for k in ("views", "likes", "comments", "shares", "saves")}
        d["full_watch_pct"], d["avg_watch_s"] = analyzer.to_num(r.get("full_watch_pct")), analyzer.to_seconds(r.get("avg_watch_s"))
        db.query("""INSERT INTO snapshots(episode_id, label, views, likes, comments, shares, saves, avg_watch_s,
                        full_watch_pct, retention, raw) VALUES (%s,'metricool',%s,%s,%s,%s,%s,%s,%s,'[]',%s)""",
                 (eid, d["views"], d["likes"], d["comments"], d["shares"], d["saves"], d["avg_watch_s"],
                  d["full_watch_pct"], db.json_(r)))
    _refresh_rules()
    return new, upd, _load_covers(jobs)


def _download(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = resp.read(2_000_000)
    kind = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
    if len(data) < 500 or not (data[:3] == b"\xff\xd8\xff" or kind != "image/jpeg"):
        raise ValueError("no es una imagen")
    return data, kind


def _fetch_cover(job):
    eid, url, vid = job
    for source in ("signed", "oembed"):
        try:
            if source == "signed" and url:
                return eid, _download(url)
            if source == "oembed" and vid:
                o = "https://www.tiktok.com/oembed?url=" + urllib.parse.quote(f"https://www.tiktok.com/@escribirconpinti/video/{vid}", safe="")
                with urllib.request.urlopen(urllib.request.Request(o, headers={"User-Agent": "Mozilla/5.0"}), timeout=12) as r:
                    return eid, _download(json.load(r)["thumbnail_url"])
        except Exception:
            continue
    return eid, None


def _load_covers(jobs):
    ok = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for eid, res in pool.map(_fetch_cover, jobs):
            if res:
                db.query("UPDATE episodes SET cover = %s, cover_type = %s WHERE id = %s", (res[0], res[1], eid))
                ok += 1
    return ok, len(jobs) - ok


@app.get("/importar")
def importar():
    try:
        with open(BUNDLED, encoding="utf-8") as fh:
            n = len(json.load(fh))
    except Exception:
        n = 0
    pend = db.query("SELECT count(*) AS n FROM episodes WHERE script = ''", one=True)["n"]
    try:
        n_scripts = sum(1 for r in _bundled_rows() if r.get("script"))
    except Exception:
        n_scripts = 0
    por_analizar = db.query("""SELECT count(*) AS n FROM episodes WHERE script <> ''
                               AND (features -> 'ai') IS NULL""", one=True)["n"]
    return render_template("importar.html", n=n, pend=pend, n_scripts=n_scripts, por_analizar=por_analizar)


@app.post("/importar/analizar")
def importar_analizar():
    todo = db.query("""SELECT id, script, duration_s FROM episodes WHERE script <> ''
                       AND (features -> 'ai') IS NULL ORDER BY id LIMIT 12""")
    def work(ep):
        try:
            lines = analyzer.parse_script(ep["script"])
            return ep["id"], (analyzer.classify_script(lines) if lines else None), None
        except Exception as exc:
            return ep["id"], None, str(exc)
    done, err = 0, None
    with ThreadPoolExecutor(max_workers=4) as pool:
        for eid, ai, e in pool.map(work, todo):
            if e:
                err = err or e
            elif ai:
                ep = next(x for x in todo if x["id"] == eid)
                cur = db.query("SELECT features FROM episodes WHERE id = %s", (eid,), one=True)["features"] or {}
                feats = analyzer.build_features(analyzer.parse_script(ep["script"]), ep["duration_s"], ai)
                if cur.get("script_source"):
                    feats["script_source"] = cur["script_source"]
                db.query("UPDATE episodes SET features = %s WHERE id = %s", (db.json_(feats), eid))
                done += 1
    _refresh_rules()
    flash(f"Analizados {done} guiones" + (f". Error de Claude: {err}" if err else "."))
    return redirect(url_for("pendientes") if request.form.get("next") == "pendientes" else url_for("importar"))


@app.post("/importar/metricool")
def importar_metricool():
    new, upd, (cok, cfail) = _import_rows(_bundled_rows())
    flash(f"Metricool: {new} vídeos nuevos, {upd} actualizados, {cok} portadas guardadas"
          + (f", {cfail} sin descargar (los enlaces de Metricool caducan en horas)." if cfail else "."))
    return redirect(url_for("episodios"))


@app.post("/importar/archivo")
def importar_archivo():
    f = request.files.get("archivo")
    try:
        rows = json.load(f)
        assert isinstance(rows, list)
    except Exception:
        flash("El archivo debe ser una lista JSON con created, title, duration_s, views, likes, comments, shares.")
        return redirect(url_for("importar"))
    new, upd, (cok, cfail) = _import_rows(rows)
    flash(f"Archivo: {new} vídeos nuevos, {upd} actualizados, {cok} portadas.")
    return redirect(url_for("episodios"))
