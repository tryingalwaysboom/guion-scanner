import re
import math
import statistics
from zoneinfo import ZoneInfo

import db

TZ = ZoneInfo("Europe/Andorra")

NUM_FEATURES = {
    "reveal_t": "momento del giro (s)",
    "lesson_s": "duración de la lección (s)",
    "gag_s": "duración de los gags (s)",
    "duration_s": "duración del vídeo (s)",
    "n_words": "nº de palabras",
    "title_len": "longitud del título",
}
CAT_FEATURES = {
    "hook_type": "tipo de gancho", "dilema_type": "tipo de dilema", "open_loop": "misterio abierto",
    "series": "serie", "franja": "hora de publicación", "finde": "día de publicación",
    "dur_tramo": "duración", "title_q": "título con pregunta", "title_num": "título con número",
    "title_fmt": "formato del título",
    "gancho_fuerza": "fuerza del gancho (según la IA)", "giro_fuerza": "fuerza del giro (según la IA)",
    "leccion_fuerza": "fuerza de la lección (según la IA)", "dilema_fuerza": "fuerza del dilema (según la IA)",
    "relleno": "relleno en el guion (según la IA)", "caida_tramo": "tramo donde más cae la retención",
}
STUDY_TAGS = ("gancho_fuerza", "giro_fuerza", "leccion_fuerza", "dilema_fuerza", "relleno")
OUTCOMES = {
    "views": "vistas",
    "fyp_pct": "% de público «Para ti»",
    "rpm": "$ por 1000 vistas",
    "like_rate": "me gusta por 100 vistas",
    "share_rate": "compartidos por 100 vistas",
    "ret14": "retención a los 14 s",
    "ret27": "retención a los 27 s",
    "full_watch_pct": "% que lo ve completo",
    "avg_watch_pct": "% medio visto",
    "comment_rate": "comentarios por 100 vistas",
    "save_rate": "guardados por 100 vistas",
}
CHECKPOINTS = [1, 5, 10, 14, 20, 27, 35, 43, 55]

ROWS_SQL = """
SELECT e.id, e.title, e.tiktok_id, e.frame0, e.exp, e.pub, e.study, e.study_sig, e.script, e.pred, (e.cover IS NOT NULL) AS has_cover, e.duration_s AS ep_duration, e.features, e.created_at, e.published_at,
       s.name AS series, s.id AS series_id,
       sn.views, sn.likes, sn.comments, sn.shares, sn.saves,
       sr.avg_watch_s, sr.full_watch_pct, sr.new_followers, sr.revenue, sr.sources,
       COALESCE(sr.fyp_pct, (sr.sources ->> 'for_you')::real) AS fyp_pct,
       COALESCE(sr.retention, '[]'::jsonb) AS retention, sr.ret_src, sn.label AS snap_label, sn.taken_at,
       (SELECT count(*) FROM captures c WHERE c.episode_id = e.id) AS n_captures,
       (SELECT b.data -> 'lines' FROM breakdowns b WHERE b.episode_id = e.id AND b.status = 'ok') AS real_lines,
       (SELECT (b.data -> 'medidas' ->> 'palabras_por_segundo')::float FROM breakdowns b WHERE b.episode_id = e.id AND b.status = 'ok') AS real_wps
FROM episodes e
JOIN series s ON s.id = e.series_id
LEFT JOIN LATERAL (SELECT * FROM snapshots WHERE episode_id = e.id ORDER BY taken_at DESC LIMIT 1) sn ON true
LEFT JOIN LATERAL (SELECT
    (array_agg(avg_watch_s ORDER BY taken_at DESC) FILTER (WHERE avg_watch_s IS NOT NULL))[1] AS avg_watch_s,
    (array_agg(full_watch_pct ORDER BY taken_at DESC) FILTER (WHERE full_watch_pct IS NOT NULL))[1] AS full_watch_pct,
    (array_agg(new_followers ORDER BY taken_at DESC) FILTER (WHERE new_followers IS NOT NULL))[1] AS new_followers,
    (array_agg(fyp_pct ORDER BY taken_at DESC) FILTER (WHERE fyp_pct IS NOT NULL))[1] AS fyp_pct,
    (array_agg(revenue ORDER BY taken_at DESC) FILTER (WHERE revenue IS NOT NULL))[1] AS revenue,
    (array_agg(sources ORDER BY taken_at DESC) FILTER (WHERE sources IS NOT NULL))[1] AS sources,
    (array_agg(retention ORDER BY taken_at DESC) FILTER (WHERE jsonb_array_length(COALESCE(retention, '[]'::jsonb)) > 0))[1] AS retention,
    (array_agg(raw ->> 'retention_src' ORDER BY taken_at DESC) FILTER (WHERE jsonb_array_length(COALESCE(retention, '[]'::jsonb)) > 0))[1] AS ret_src
  FROM snapshots WHERE episode_id = e.id) sr ON true
"""

SOURCE_LABELS = {"for_you": "Para ti", "following": "Siguiendo", "profile": "Perfil", "search": "Buscar", "sound": "Sonido", "other": "Otros"}


def ret_at(points, t):
    pts = sorted((p["t"], p["pct"]) for p in points or [])
    for x, y in pts:
        if x == t:
            return y
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 < t < x1:
            return y0 + (y1 - y0) * (t - x0) / (x1 - x0)
    return None


def metrics(row):
    m = {"views": row.get("views"), "ret5": ret_at(row.get("retention"), 5), "ret14": ret_at(row.get("retention"), 14),
         "ret27": ret_at(row.get("retention"), 27), "full_watch_pct": row.get("full_watch_pct")}
    dur = row.get("ep_duration") or (row.get("features") or {}).get("duration_s")
    m["fyp_pct"] = row.get("fyp_pct")
    m["revenue"] = row.get("revenue")
    m["rpm"] = row["revenue"] / row["views"] * 1000 if row.get("revenue") is not None and row.get("views") else None
    m["avg_watch_pct"] = row["avg_watch_s"] / dur * 100 if row.get("avg_watch_s") and dur else None
    v = row.get("views")
    for key, src in (("like_rate", "likes"), ("comment_rate", "comments"), ("save_rate", "saves"), ("share_rate", "shares")):
        m[key] = row[src] / v * 100 if v and row.get(src) is not None else None
    return m


def rows():
    out = db.query(ROWS_SQL + " ORDER BY e.created_at DESC")
    for r in out:
        r["m"] = metrics(r)
    return out


def franja(dt):
    if not dt:
        return None
    h = dt.astimezone(TZ).hour
    return "madrugada (0-6 h)" if h < 6 else "mañana (6-12 h)" if h < 12 else "tarde (12-18 h)" if h < 18 else "noche (18-24 h)"


def feature_value(row, key):
    f = row.get("features") or {}
    if key in ("duration_s", "n_words"):
        return f.get(key) if f.get(key) is not None else (row.get("ep_duration") if key == "duration_s" else None)
    if key in ("reveal_t", "lesson_s", "gag_s"):
        return (f.get("timing") or {}).get(key)
    title = row.get("title") or ""
    when = row.get("published_at") or row.get("created_at")
    if key == "title_len":
        return len(title)
    if key == "series":
        return row.get("series")
    if key == "franja":
        return franja(when)
    if key == "finde":
        return None if not when else ("fin de semana" if when.astimezone(TZ).weekday() >= 5 else "entre semana")
    if key == "dur_tramo":
        d = row.get("ep_duration") or f.get("duration_s")
        return None if not d else "hasta 45 s" if d < 45 else "45-70 s" if d < 70 else "70-100 s" if d < 100 else "más de 100 s"
    if key == "title_q":
        return "sí" if "?" in title or "¿" in title else "no"
    if key == "title_num":
        return "sí" if any(c.isdigit() for c in title.split("(")[0]) else "no"
    if key == "title_fmt":
        low = title.lower()
        return "con «Parte»" if "parte" in low else "con «Día»" if "día" in low or "dia" in low else "sin numerar"
    if key in STUDY_TAGS:
        return ((((row.get("study") or {}).get("solo") or {}).get("etiquetas")) or {}).get(key)
    if key == "caida_tramo":
        pts = [(t, ret_at(row.get("retention"), t)) for t in [0] + CHECKPOINTS]
        pts = [(t, v) for t, v in pts if v is not None]
        drops = [(a[1] - b[1], f"{a[0]}-{b[0]} s") for a, b in zip(pts, pts[1:])] if len(pts) >= 4 else []
        return max(drops)[1] if drops else None
    return (f.get("ai") or {}).get(key)


def pearson(xs, ys):
    n = len(xs)
    if n < 4 or len(set(xs)) < 2 or len(set(ys)) < 2:
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sx = sum((x - mx) ** 2 for x in xs) ** 0.5
    sy = sum((y - my) ** 2 for y in ys) ** 0.5
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


def confidence(n):
    return "firme" if n >= 20 else "probable" if n >= 10 else "hipótesis" if n >= 5 else "débil"


def _fmt(ok, v):
    return f"{v:.0f}" if ok in ("views", "ret14", "ret27") else f"{v:.1f}"


def generate_insights(data):
    out = []
    for fk, flabel in NUM_FEATURES.items():
        for ok, olabel in OUTCOMES.items():
            pairs = [(feature_value(r, fk), r["m"].get(ok)) for r in data]
            pairs = [(x, y) for x, y in pairs if x is not None and y is not None and (ok != "views" or y > 0)]
            ys = [math.log10(p[1]) if ok == "views" else p[1] for p in pairs]
            r_ = pearson([p[0] for p in pairs], ys) if pairs else None
            if r_ is not None and abs(r_) >= max(0.3, 2 / math.sqrt(len(pairs))):
                out.append({"feat": fk, "score": abs(r_) * 1.1, "n": len(pairs),
                            "text": f"{flabel}: a mayor valor, {olabel} {'sube' if r_ > 0 else 'baja'} "
                                    f"(r={r_:+.2f}, {len(pairs)} vídeos)"})
    for fk, flabel in CAT_FEATURES.items():
        for ok, olabel in OUTCOMES.items():
            groups = {}
            for r in data:
                v, y = feature_value(r, fk), r["m"].get(ok)
                if v is not None and y is not None:
                    groups.setdefault(str(v), []).append(y)
            groups = {g: ys for g, ys in groups.items() if len(ys) >= 3}
            total = sum(len(ys) for ys in groups.values())
            if len(groups) < 2 or total < 6:
                continue
            means = {g: statistics.median(ys) for g, ys in groups.items()}
            hi, lo = max(means.values()), min(means.values())
            if hi > 0 and hi - lo >= 0.25 * hi:
                txt = ", ".join(f"{g}: {_fmt(ok, m)} (n={len(groups[g])})" for g, m in sorted(means.items(), key=lambda kv: -kv[1]))
                out.append({"feat": fk, "n": total, "conf_n": min(len(ys) for ys in groups.values()) * 2, "score": min((hi - lo) / hi, 1) * 0.8 * min(1, total / 15),
                            "text": f"{flabel} → {olabel} (mediana): {txt}"})
    out.sort(key=lambda i: -i["score"])
    kept, per = [], {}
    for i in out:
        if per.get(i["feat"], 0) < 2:
            per[i["feat"]] = per.get(i["feat"], 0) + 1
            kept.append(i)
    return kept[:14]


def refresh_auto_rules():
    found = generate_insights(rows())
    db.query("DELETE FROM rules WHERE source = 'auto'")
    for i in found:
        db.query("INSERT INTO rules(text, source, evidence_n, confidence) VALUES (%s, 'auto', %s, %s)",
                 (i["text"], i["n"], confidence(min(i.get("conf_n", i["n"]), 19))))
    return len(found)


def avg_curve(data):
    curve = []
    for t in CHECKPOINTS:
        vals = [v for v in (ret_at(r.get("retention"), t) for r in data) if v is not None]
        if vals:
            curve.append({"t": t, "pct": statistics.fmean(vals), "n": len(vals)})
    return curve


def best_worst(data):
    full = [r for r in data if r["m"].get("full_watch_pct") is not None]
    if len(full) >= 3:
        return sorted(full, key=lambda r: -r["m"]["full_watch_pct"])
    return sorted((r for r in data if r.get("views")), key=lambda r: -r["views"])


def coverage(data):
    """Qué le falta a cada vídeo: guion, media vista, % completo y curva de retención."""
    out = {"total": len(data), "script": 0, "avg": 0, "full": 0, "curve": 0, "audience": 0, "complete": 0}
    for r in data:
        miss = missing(r)
        out["script"] += "guion" not in miss
        out["avg"] += "media" not in miss
        out["full"] += "completo" not in miss
        out["curve"] += "curva" not in miss
        out["audience"] += "publico" not in miss
        out["complete"] += not miss
    return out


def curve_issues(r):
    """Señales de que la curva guardada está mal leída. Lista vacía = fiable (o no hay curva)."""
    pts = sorted((float(p["t"]), float(p["pct"])) for p in r.get("retention") or [])
    if len(pts) < 3 or r.get("ret_src") == "tiktok":      # las curvas exactas de TikTok Studio no se discuten
        return []
    out = []
    dur = r.get("ep_duration") or (r.get("features") or {}).get("duration_s")
    if not any(0 < t <= 3 for t, _ in pts):
        out.append("sin puntos en los 3 primeros segundos")
    if any(y1 - y0 > 4 for (_, y0), (_, y1) in zip(pts, pts[1:])):
        out.append("la curva sube en algún tramo")
    r5 = ret_at([{"t": 0, "pct": 100}] + [{"t": t, "pct": y} for t, y in pts if t > 0], 5)
    if r5 is not None and r5 >= 85:
        out.append(f"retiene un {r5:.0f} % a los 5 s (poco creíble)")
    if dur and pts[-1][0] < 0.7 * dur:
        out.append("no llega al final del vídeo")
    avg = r.get("avg_watch_s")
    if dur and avg and pts[-1][0] >= 0.7 * dur:
        full = [(0.0, 100.0)] + [(t, y) for t, y in pts if t > 0]
        area = sum((x1 - x0) * (y0 + y1) / 200 for (x0, y0), (x1, y1) in zip(full, full[1:]))
        if not (0.55 * avg <= area <= 1.8 * avg):      # en TikTok el área y el tiempo medio no coinciden exactos (hasta ~1,5× en vídeos largos)
            out.append(f"no cuadra con el tiempo medio visto ({area:.0f} s según la curva, {avg:.0f} s según TikTok)")
    if out and r.get("ret_src") == "claude":
        out.append("fue estimada a ojo, no leída del gráfico")
    return out


def curve_state(r):
    """'sin' (no hay curva), 'dudosa', 'verificada' (cuadra con el tiempo medio visto de TikTok) o 'sin_verificar' (falta ese dato)."""
    if len(r.get("retention") or []) < 3:
        return "sin"
    if curve_issues(r):
        return "dudosa"
    if r.get("ret_src") == "tiktok":
        return "verificada"
    dur = r.get("ep_duration") or (r.get("features") or {}).get("duration_s")
    return "verificada" if (dur and r.get("avg_watch_s")) else "sin_verificar"


def sin_duplicados(data):
    """Un solo episodio por título (el que tiene más datos): los duplicados no deben contar dos veces."""
    best = {}
    for r in data:
        k = " ".join(re.sub(r"[^a-z0-9áéíóúñü ]+", " ", (r.get("title") or "").lower()).split()[:9]) or f"id{r['id']}"
        peso = (len(r.get("retention") or []) > 0, r.get("views") or 0, bool(r.get("tiktok_id")), r["id"])
        if k not in best or peso > best[k][0]:
            best[k] = (peso, r)
    keep = {v[1]["id"] for v in best.values()}
    return [r for r in data if r["id"] in keep]


def measured_wps(data=None, series_id=None):
    """Palabras por segundo reales. Si el vídeo está desglosado se usa lo medido en su audio; si no, guion/duración con curva exacta.
    Con 3 o más vídeos de la serie usa sus 3 últimos (el ritmo cambia de serie a serie y con el tiempo); si no, la mediana de la cuenta."""
    vals, propios = [], []
    for r in sin_duplicados(data if data is not None else rows()):
        dur, n = r.get("ep_duration"), (r.get("features") or {}).get("n_words")
        v = r.get("real_wps") or ((n / dur) if (r.get("ret_src") == "tiktok" and dur and dur >= 30 and n and n >= 60) else None)
        if not v or not (1.2 <= v <= 4.5):
            continue
        vals.append(v)
        if series_id is not None and r["series_id"] == series_id:
            propios.append((r.get("published_at") or r["created_at"], v))
    if len(propios) >= 3:
        ult = sorted(v for _, v in sorted(propios)[-3:])
        return round(ult[1], 2)
    if len(vals) < 10:
        return None
    vals.sort()
    return round(vals[len(vals) // 2], 2)


def missing(r):
    miss = []
    if not (r.get("script") or "").strip():
        miss.append("guion")
    if r.get("avg_watch_s") is None:
        miss.append("media")
    if r.get("full_watch_pct") is None:
        miss.append("completo")
    if len(r.get("retention") or []) < 3:
        miss.append("curva")
    if r.get("fyp_pct") is None:
        miss.append("publico")
    return miss


def group_median(data, key, ok="views", minimum=2):
    groups = {}
    for r in data:
        g, y = feature_value(r, key), r["m"].get(ok)
        if g is not None and y is not None:
            groups.setdefault(str(g), []).append(y)
    return sorted(((g, statistics.median(ys), len(ys)) for g, ys in groups.items() if len(ys) >= minimum), key=lambda t: -t[1])
