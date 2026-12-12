"""Desglose completo de un vídeo: audio (ElevenLabs Scribe, tiempo de cada palabra) + imagen (un fotograma por segundo
y cortes de plano) + lectura de la IA cruzada con la curva de retención. Deja el tiempo real de cada línea del guion."""
import base64
import difflib
import json
import os
import re
import subprocess
import tempfile
import threading

import analyzer
import db
import insights

STT_URL = "https://api.elevenlabs.io/v1/speech-to-text"
NO_THINK = [{"thinking": {"type": "disabled"}}, {"output_config": {"effort": "low"}}]      # respuesta directa, sin gastar la salida en razonar
MAX_FRAMES = 90


def _ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _run(args, timeout=240):
    return subprocess.run([_ffmpeg(), "-hide_banner", *args], capture_output=True, timeout=timeout)


def duration(path):
    err = _run(["-i", path]).stderr.decode("utf-8", "ignore")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    return (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else None


def extract_audio(path, out):
    r = _run(["-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", out])
    return r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 1000


def scene_cuts(path):
    """Segundos en los que cambia el plano."""
    err = _run(["-i", path, "-vf", "select='gt(scene,0.30)',showinfo", "-an", "-f", "null", "-"]).stderr.decode("utf-8", "ignore")
    out, last = [], -1.0
    for m in re.finditer(r"pts_time:([\d.]+)", err):
        t = float(m.group(1))
        if t - last >= 0.4:      # un mismo corte puede marcar dos fotogramas seguidos
            out.append(round(t, 2))
            last = t
    return out


def extract_frames(path, folder):
    """Un fotograma por segundo, pequeño. Devuelve [(segundo, bytes_jpeg)]."""
    _run(["-y", "-i", path, "-vf", "fps=1,scale=320:-2", "-q:v", "7", os.path.join(folder, "f_%04d.jpg")])
    out = []
    for name in sorted(os.listdir(folder)):
        if name.startswith("f_") and name.endswith(".jpg"):
            with open(os.path.join(folder, name), "rb") as fh:
                out.append((int(name[2:6]) - 1, fh.read()))
    return out[:MAX_FRAMES]


def transcribe(mp3_path):
    """Palabras con su segundo de inicio y fin (ElevenLabs Scribe)."""
    import requests
    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key:
        raise RuntimeError("falta la variable ELEVENLABS_API_KEY en Railway")
    with open(mp3_path, "rb") as fh:
        r = requests.post(STT_URL, headers={"xi-api-key": key}, files={"file": ("audio.mp3", fh, "audio/mpeg")}, timeout=300,
                          data={"model_id": os.environ.get("ELEVENLABS_STT_MODEL", "scribe_v2"), "language_code": "es", "diarize": "true",
                                "tag_audio_events": "false", "timestamps_granularity": "word"})
    if r.status_code != 200:
        raise RuntimeError(f"ElevenLabs respondió {r.status_code}: {r.text[:200]}")
    words = []
    for w in r.json().get("words") or []:
        if w.get("type", "word") == "word" and w.get("start") is not None and (w.get("text") or "").strip():
            words.append({"text": w["text"].strip(), "start": float(w["start"]), "end": float(w.get("end") or w["start"]), "speaker": w.get("speaker_id")})
    return words


def _tok(s):
    return re.findall(r"[a-záéíóúñü0-9]+", (s or "").lower())


def align(script, words, dur):
    """Tiempo real de cada línea del guion: casa las palabras del guion con las transcritas. Devuelve (líneas, % de palabras casadas)."""
    lines = analyzer.parse_script(script or "")
    a, owner = [], []
    for i, l in enumerate(lines):
        for t in _tok(l["text"]):
            a.append(t)
            owner.append(i)
    b, bt = [], []
    for w in words:
        for t in _tok(w["text"]):
            b.append(t)
            bt.append((w["start"], w["end"]))
    if not a or not b:
        return [], 0.0
    got = [[] for _ in lines]
    for blk in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
        for k in range(blk.size):
            got[owner[blk.a + k]].append(bt[blk.b + k])
    matched = sum(len(g) for g in got)
    out = []
    for l, g in zip(lines, got):
        out.append({"n": l["n"], "who": l.get("speaker") or "", "text": l["text"],
                    "a": round(min(x[0] for x in g), 2) if g else None, "b": round(max(x[1] for x in g), 2) if g else None,
                    "casadas": len(g), "palabras": len(_tok(l["text"]))})
    # líneas sin ninguna palabra casada: se colocan entre sus vecinas
    for i, o in enumerate(out):
        if o["a"] is None:
            prev = next((out[j]["b"] for j in range(i - 1, -1, -1) if out[j]["b"] is not None), 0.0)
            nxt = next((out[j]["a"] for j in range(i + 1, len(out)) if out[j]["a"] is not None), dur or prev)
            o["a"], o["b"], o["estimada"] = round(prev, 2), round(max(prev, nxt), 2), True
    t = 0.0
    for o in out:      # siempre hacia delante
        o["a"] = max(o["a"], t)
        o["b"] = max(o["b"], o["a"])
        t = o["a"]
    return out, matched / len(a)


FRAMES_SYSTEM = """Recibes fotogramas de un vídeo vertical de TikTok, uno por segundo, cada uno precedido de su segundo. Describe SOLO lo que se ve, sin interpretar la historia. Responde solo JSON:
{"planos":[{"t":0,"se_ve":"máximo 14 palabras: qué hay en pantalla y qué hace","texto":"texto escrito visible (rótulos, subtítulos, hoja) o \\"\\"","quien":"personajes visibles o \\"\\""}]}
Un elemento por fotograma, en el mismo orden y con el mismo segundo."""

ANALISIS_SYSTEM = """Eres el analista de retención de una cuenta de TikTok de series POV. Recibes el DESGLOSE EXACTO de un vídeo: cada línea del guion con su segundo real de inicio y fin y el % de público que quedaba al empezar y al acabar; los cortes de plano; lo que se ve cada segundo; y medidas (silencios, ritmo, reparto de voces). Cruza audio, imagen y curva. No inventes: cita siempre segundo y línea (L##). Si no hay curva, dilo y analiza solo ritmo e imagen. Un vídeo solo da indicios, no causas.
Cuidado con tres cosas: (1) el guion puede traer grafías fonéticas pensadas para la voz sintética («surdo» por «zurdo», tildes raras): NO las comentes ni las trates como errores. (2) «cortes_de_plano_s» son solo cortes secos; el vídeo puede cambiar con animaciones o transiciones suaves: para decir que la imagen está quieta usa «tramos_quietos» e «imagen_quieta_mas_larga_s» de las medidas, nunca la ausencia de cortes. (3) una misma línea no puede salir en «fugas» y en «sostiene».
Responde solo JSON:
{"resumen":"2-3 frases: qué hace este vídeo con la atención",
 "primeros_5s":"qué se oye y qué se ve en los 5 primeros segundos, y cuánta gente queda",
 "fugas":[{"s":12,"linea":"L05","se_oye":"...","se_ve":"...","por_que":"hipótesis breve"}],
 "sostiene":[{"s":30,"linea":"L11","que":"qué retiene ahí (audio o imagen)"}],
 "imagen":"ritmo de planos: cuántos cortes, tramos con el mismo plano demasiado tiempo (segundos), texto en pantalla",
 "cambios":["hasta 4 cambios concretos para el siguiente vídeo, con segundo o línea"]}
Máximo 4 fugas y 3 puntos que sostienen."""


def describe_frames(frames):
    out = []
    for i in range(0, len(frames), 24):
        content = []
        for t, jpg in frames[i:i + 24]:
            content.append({"type": "text", "text": f"Segundo {t}:"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(jpg).decode()}})
        raw = analyzer._ask(FRAMES_SYSTEM, content, max_tokens=3500)
        for p in raw.get("planos") or []:
            if isinstance(p, dict) and analyzer.to_num(p.get("t")) is not None:
                out.append({"t": int(analyzer.to_num(p["t"])), "se_ve": str(p.get("se_ve") or "")[:160], "texto": str(p.get("texto") or "")[:120], "quien": str(p.get("quien") or "")[:80]})
    return out


def visual_change(frames):
    """Cuánto cambia la imagen de un segundo al siguiente (0-100), comparando los fotogramas. Detecta también
    transiciones suaves, animaciones y movimientos que el detector de cortes secos no ve."""
    from io import BytesIO
    from PIL import Image, ImageChops, ImageStat
    prev, out = None, []
    for t, jpg in frames:
        try:
            im = Image.open(BytesIO(jpg)).convert("L").resize((48, 85))
        except Exception:
            continue
        if prev is not None:
            out.append((t, round(ImageStat.Stat(ImageChops.difference(im, prev)).mean[0] / 255 * 100, 1)))
        prev = im
    return out


def quiet_stats(changes, umbral=2.5):
    """Tramos en los que la imagen casi no cambia (segundos seguidos por debajo del umbral)."""
    if not changes:
        return {}
    tramos, ini = [], None
    for t, d in changes:
        if d < umbral:
            ini = t - 1 if ini is None else ini
        elif ini is not None:
            tramos.append((ini, t - 1))
            ini = None
    if ini is not None:
        tramos.append((ini, changes[-1][0]))
    largos = sorted(((b - a, a, b) for a, b in tramos if b - a >= 3), reverse=True)
    return {"segundos_con_cambio_pct": round(sum(1 for _, d in changes if d >= umbral) / len(changes) * 100),
            "imagen_quieta_mas_larga_s": largos[0][0] if largos else 0,
            "tramos_quietos": [{"de": a, "a": b} for _, a, b in largos[:5]]}


def measures(lines, words, cuts, dur):
    m = {"duracion": round(dur, 2) if dur else None, "cortes": len(cuts)}
    if dur:
        m["cortes_por_10s"] = round(len(cuts) / dur * 10, 1)
        m["cortes_primeros_5s"] = len([c for c in cuts if c <= 5])
        bounds = [0.0] + list(cuts) + [dur]
        planos = [b - a for a, b in zip(bounds, bounds[1:])]
        m["plano_mas_largo_s"] = round(max(planos), 1)
        m["plano_medio_s"] = round(sum(planos) / len(planos), 1)
    if words:
        m["primera_palabra_s"] = round(words[0]["start"], 2)
        m["palabras"] = len(words)
        if dur:
            m["palabras_por_segundo"] = round(len(words) / dur, 2)
        gaps = [(round(a["end"], 1), round(b["start"] - a["end"], 1)) for a, b in zip(words, words[1:]) if b["start"] - a["end"] >= 0.7]
        m["silencios"] = [{"s": s, "dura": g} for s, g in gaps][:12]
        m["silencio_total_s"] = round(sum(g for _, g in gaps), 1)
    if lines:
        por = {}
        for l in lines:
            por[l["who"] or "?"] = por.get(l["who"] or "?", 0) + max(0.0, l["b"] - l["a"])
        tot = sum(por.values()) or 1
        m["voces_pct"] = {k: round(v / tot * 100) for k, v in sorted(por.items(), key=lambda x: -x[1])}
        m["linea_media_s"] = round(sum(l["b"] - l["a"] for l in lines) / len(lines), 1)
    return m


def analyse(ep, lines, cuts, planos, m, ret):
    def pct(t):
        v = insights.ret_at(ret, t) if ret else None
        return None if v is None else round(v)
    payload = {"titulo": ep["title"], "medidas": m, "cortes_de_plano_s": cuts,
               "lineas": [{"linea": f"L{l['n']:02d}", "quien": l["who"], "texto": l["text"], "inicio_s": l["a"], "fin_s": l["b"],
                           "publico_al_empezar_pct": pct(l["a"]), "publico_al_acabar_pct": pct(l["b"])} for l in lines],
               "lo_que_se_ve": [{"s": p["t"], "se_ve": p["se_ve"], "texto": p["texto"]} for p in planos],
               "curva": "sin curva de retención" if not ret else {str(t): pct(t) for t in (1, 2, 3, 5, 10, 15, 20, 30, 40, 50, 60) if pct(t) is not None}}
    import generator      # aquí dentro: generator importa este módulo
    raw = analyzer._ask(ANALISIS_SYSTEM, json.dumps(payload, ensure_ascii=False), max_tokens=3500, model=generator.GEN_MODEL, extra=NO_THINK)
    return {"resumen": str(raw.get("resumen") or "")[:600], "primeros_5s": str(raw.get("primeros_5s") or "")[:500],
            "fugas": [x for x in raw.get("fugas") or [] if isinstance(x, dict)][:4], "sostiene": [x for x in raw.get("sostiene") or [] if isinstance(x, dict)][:3],
            "imagen": str(raw.get("imagen") or "")[:500], "cambios": [str(x)[:260] for x in raw.get("cambios") or []][:4]}


def _set(eid, status, data=None, error=None, paso=None):
    db.query("""INSERT INTO breakdowns(episode_id, status, data, error, paso) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (episode_id) DO UPDATE SET status = EXCLUDED.status, data = COALESCE(EXCLUDED.data, breakdowns.data),
                error = EXCLUDED.error, paso = EXCLUDED.paso, updated_at = now()""",
             (eid, status, db.json_(data) if data is not None else None, error, paso))


def _finish(eid, ep, ret, dur, words, cuts, frames):
    """Parte común: coloca las líneas, describe la imagen, mide y analiza. Devuelve los datos del desglose."""
    lines, cov = align(ep["script"], words, dur)
    _set(eid, "proceso", paso="imagen")
    planos = describe_frames(frames) if frames else []
    m = measures(lines, words, cuts, dur)
    m.update(quiet_stats(visual_change(frames)))
    m["guion_casado_pct"] = round(cov * 100)
    _set(eid, "proceso", paso="análisis")
    try:
        an = analyse(ep, lines, cuts, planos, m, ret)
    except Exception as exc:
        an = {"resumen": f"No pude redactar el análisis: {str(exc)[:160]}", "primeros_5s": "", "fugas": [], "sostiene": [], "imagen": "", "cambios": []}
    fiable = cov >= 0.6 and len(lines) >= 3
    data = {"lines": lines if fiable else [], "lines_all": lines, "words": [[w["text"], round(w["start"], 2), round(w["end"], 2)] for w in words],
            "cuts": cuts, "planos": planos, "medidas": m, "analisis": an, "fiable": fiable,
            "transcripcion": " ".join(w["text"] for w in words)[:4000]}
    _set(eid, "ok", data=data)
    if not ep["duration_s"] or abs(ep["duration_s"] - dur) > 2:
        db.query("UPDATE episodes SET duration_s = %s WHERE id = %s", (int(round(dur)), eid))
    return data


def _ret_of(eid):
    row = next((r for r in insights.rows() if r["id"] == eid), None) or {}
    return row.get("retention") or []


def process(eid, path):
    """Hace el desglose completo de un mp4 ya guardado en disco y lo deja en la tabla breakdowns."""
    tmp = tempfile.mkdtemp(prefix="desg_")
    try:
        ep = db.query("SELECT id, title, script, duration_s FROM episodes WHERE id = %s", (eid,), one=True)
        _set(eid, "proceso", paso="audio")
        dur = duration(path)
        if not dur:
            raise RuntimeError("no pude leer el vídeo (¿es un mp4?)")
        mp3 = os.path.join(tmp, "a.mp3")
        words = transcribe(mp3) if extract_audio(path, mp3) else []
        _finish(eid, ep, _ret_of(eid), dur, words, scene_cuts(path), extract_frames(path, tmp))
    except Exception as exc:
        _set(eid, "error", error=str(exc)[:400])
    finally:
        for root, _, files in os.walk(tmp):
            for f in files:
                try:
                    os.remove(os.path.join(root, f))
                except OSError:
                    pass
        for p in (path, tmp):
            try:
                os.remove(p) if os.path.isfile(p) else os.rmdir(p)
            except OSError:
                pass


# ---------- paquetes preparados en el repo (audio + fotogramas de los vídeos ya montados) ----------
PKG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "desglose")


def packages():
    out = []
    if os.path.isdir(PKG_DIR):
        for slug in sorted(os.listdir(PKG_DIR)):
            mp = os.path.join(PKG_DIR, slug, "meta.json")
            if os.path.exists(mp):
                with open(mp) as fh:
                    out.append({"slug": slug, **json.load(fh)})
    return out


def pkg_state():
    return db.get_settings().get("desg_pkgs") or {}


def _pkg_set(slug, **kw):
    st = pkg_state()
    st[slug] = {**st.get(slug, {}), **kw}
    db.save_settings({"desg_pkgs": st})


def _pkg_frames(slug):
    d, out = os.path.join(PKG_DIR, slug), []
    for name in sorted(os.listdir(d)):
        if name.startswith("f_") and name.endswith(".jpg"):
            with open(os.path.join(d, name), "rb") as fh:
                out.append((int(name[2:6]) - 1, fh.read()))
    return out[:MAX_FRAMES]


def to_script(words):
    """Guion aproximado a partir de la transcripción: una línea por frase y por voz. La voz que más habla es la Narradora."""
    cuenta = {}
    for w in words:
        cuenta[w.get("speaker")] = cuenta.get(w.get("speaker"), 0) + 1
    orden = [k for k, _ in sorted(cuenta.items(), key=lambda x: -x[1])]
    nombre = {k: ("Narradora" if i == 0 else f"Voz {i + 1}") for i, k in enumerate(orden)}
    lines, cur, who = [], [], None
    for w in words:
        if cur and (w.get("speaker") != who or re.search(r"[.!?…]$", cur[-1]) and len(cur) >= 4):
            lines.append((who, " ".join(cur)))
            cur = []
        who = w.get("speaker")
        cur.append(w["text"])
    if cur:
        lines.append((who, " ".join(cur)))
    return "\n".join(f"L{i:02d} {nombre.get(k, 'Narradora')}: {t}" for i, (k, t) in enumerate(lines, 1))


def match_episode(words, dur):
    """El episodio cuyo guion es el que se oye en el audio. None si ninguno coincide con claridad."""
    best = []
    for r in insights.rows():
        if not (r.get("script") or "").strip():
            continue
        _, cov = align(r["script"], words, dur)
        d = r.get("ep_duration")
        best.append((cov, -abs((d or dur) - dur), r["id"]))
    best.sort(reverse=True)
    if not best or best[0][0] < 0.6:
        return None, (best[0][0] if best else 0.0)
    iguales = [b for b in best if best[0][0] - b[0] < 0.08]      # duplicados del mismo guion: gana el de duración más parecida
    return max(iguales, key=lambda b: (b[1], b[0]))[2], best[0][0]


def process_package(slug, eid=None, usar_transcripcion=False):
    meta = next((p for p in packages() if p["slug"] == slug), None)
    if not meta:
        return
    try:
        _pkg_set(slug, status="proceso", error=None)
        words = transcribe(os.path.join(PKG_DIR, slug, "audio.mp3"))
        cov = None
        if eid is None:
            eid, cov = match_episode(words, meta["dur"])
        if eid is None:
            _pkg_set(slug, status="sin_episodio", cov=round((cov or 0) * 100), texto=" ".join(w["text"] for w in words)[:300])
            return
        ep = db.query("SELECT id, title, script, duration_s FROM episodes WHERE id = %s", (eid,), one=True)
        if usar_transcripcion and not (ep["script"] or "").strip():
            db.query("UPDATE episodes SET script = %s WHERE id = %s", (to_script(words), eid))
            ep = db.query("SELECT id, title, script, duration_s FROM episodes WHERE id = %s", (eid,), one=True)
        prev = get(eid)
        if prev and prev["status"] == "ok" and ep["duration_s"] and abs(((prev["data"] or {}).get("medidas") or {}).get("duracion", 0) - ep["duration_s"]) <= abs(meta["dur"] - ep["duration_s"]):
            _pkg_set(slug, status="duplicado", eid=eid, titulo=ep["title"][:70])      # otra versión del mismo vídeo ya está desglosada y se parece más al publicado
            return
        data = _finish(eid, ep, _ret_of(eid), meta["dur"], words, meta.get("cuts") or [], _pkg_frames(slug))
        _pkg_set(slug, status="ok", eid=eid, titulo=ep["title"][:70], cov=data["medidas"]["guion_casado_pct"])
    except Exception as exc:
        if eid:
            _set(eid, "error", error=str(exc)[:400])
        _pkg_set(slug, status="error", error=str(exc)[:300])


_job_lock = threading.Lock()


def run_packages(slugs):
    if not _job_lock.acquire(blocking=False):
        return
    try:
        db.save_settings({"desg_job": {"running": True, "total": len(slugs), "done": 0}})
        for i, slug in enumerate(slugs, 1):
            process_package(slug)
            db.save_settings({"desg_job": {"running": True, "total": len(slugs), "done": i}})
    finally:
        db.save_settings({"desg_job": {"running": False, "total": len(slugs), "done": len(slugs)}})
        _job_lock.release()


def sin_quietud():
    """Desgloses hechos antes de medir el cambio real de imagen (su análisis de imagen se apoya solo en cortes secos)."""
    return [b["episode_id"] for b in db.query("SELECT episode_id, data FROM breakdowns WHERE status = 'ok'")
            if "segundos_con_cambio_pct" not in ((b["data"] or {}).get("medidas") or {})]


def sin_analisis():
    """Episodios desglosados cuyo análisis escrito falló (las medidas y los tiempos sí están)."""
    return [b["episode_id"] for b in db.query("SELECT episode_id, data FROM breakdowns WHERE status = 'ok'")
            if str(((b["data"] or {}).get("analisis") or {}).get("resumen") or "").startswith("No pude redactar") or not ((b["data"] or {}).get("analisis") or {}).get("resumen")]


def reanalyse(eids):
    """Rehace solo el análisis escrito con lo ya medido: no vuelve a transcribir ni a mirar fotogramas."""
    if not _job_lock.acquire(blocking=False):
        return
    try:
        db.save_settings({"desg_job": {"running": True, "total": len(eids), "done": 0, "que": "análisis"}})
        for i, eid in enumerate(eids, 1):
            try:
                d = get(eid)["data"]
                ep = db.query("SELECT id, title, script, duration_s FROM episodes WHERE id = %s", (eid,), one=True)
                slug = next((k for k, v in pkg_state().items() if v.get("eid") == eid and v.get("status") == "ok"), None)
                if slug and "segundos_con_cambio_pct" not in (d.get("medidas") or {}):
                    d["medidas"].update(quiet_stats(visual_change(_pkg_frames(slug))))
                d["analisis"] = analyse(ep, d.get("lines_all") or [], d.get("cuts") or [], d.get("planos") or [], d.get("medidas") or {}, _ret_of(eid))
                db.query("UPDATE breakdowns SET data = %s, updated_at = now() WHERE episode_id = %s", (db.json_(d), eid))
            except Exception:
                pass
            db.save_settings({"desg_job": {"running": True, "total": len(eids), "done": i, "que": "análisis"}})
    finally:
        db.save_settings({"desg_job": {"running": False, "total": len(eids), "done": len(eids), "que": "análisis"}})
        _job_lock.release()


def pending_packages():
    st = pkg_state()
    return [p["slug"] for p in packages() if st.get(p["slug"], {}).get("status") not in ("ok", "sin_episodio", "duplicado")]


def start(eid, blob):
    fd, path = tempfile.mkstemp(prefix="vid_", suffix=".mp4")
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
    _set(eid, "proceso", paso="en cola")
    threading.Thread(target=process, args=(eid, path), daemon=True).start()


def get(eid):
    return db.query("SELECT status, data, error, paso, updated_at FROM breakdowns WHERE episode_id = %s", (eid,), one=True)


MEDIDAS = [("primera_palabra_s", "Segundo en que suena la primera palabra", "s"), ("palabras_por_segundo", "Ritmo de voz", "palabras/s"),
           ("linea_media_s", "Duración media de cada línea", "s"), ("narradora_pct", "Parte del tiempo que habla la narradora", "%"),
           ("cortes_por_10s", "Cortes secos de plano cada 10 s", ""), ("cortes_primeros_5s", "Cortes en los 5 primeros segundos", ""),
           ("segundos_con_cambio_pct", "Segundos en que la imagen cambia", "%"), ("imagen_quieta_mas_larga_s", "Imagen quieta más larga", "s"),
           ("silencio_total_s", "Silencio total", "s")]


def patterns():
    """Cruza las medidas del desglose con la retención real: para cada medida, parte los vídeos en mitad alta y mitad baja
    y compara cómo retuvo cada mitad. Son indicios (pocos vídeos, y una cosa puede ir con otra), no causas."""
    rows = {r["id"]: r for r in insights.sin_duplicados(insights.rows())}
    data = []
    for b in db.query("SELECT episode_id, data FROM breakdowns WHERE status = 'ok'"):
        r, m = rows.get(b["episode_id"]), dict((b["data"] or {}).get("medidas") or {})
        if not r or not m.get("duracion") or insights.curve_state(r) != "verificada":
            continue
        ret, dur = r["retention"], m["duracion"]
        r5, r20 = insights.ret_at(ret, 5), insights.ret_at(ret, 20)
        fin = insights.ret_at(ret, dur - 2)
        if r5 is None:
            continue
        m["narradora_pct"] = next((v for k, v in (m.get("voces_pct") or {}).items() if k.lower().startswith("narr")), None)
        data.append({"m": m, "r5": r5, "arranque": (r20 / r5 * 100) if r20 and r5 else None,
                     "resto": ((fin / r20) ** (10.0 / max(1.0, dur - 22)) * 100) if fin and r20 and dur > 40 else None})
    out = []
    salidas = [("r5", "queda a los 5 s", "%"), ("arranque", "conserva del s 5 al 20", "%"), ("resto", "conserva cada 10 s después del s 20", "%")]
    med = lambda xs: sorted(xs)[len(xs) // 2]
    for key, label, unit in MEDIDAS:
        vals = [d for d in data if d["m"].get(key) is not None]
        if len(vals) < 12:
            continue
        corte = med([d["m"][key] for d in vals])
        alto, bajo = [d for d in vals if d["m"][key] > corte], [d for d in vals if d["m"][key] <= corte]
        if len(alto) < 5 or len(bajo) < 5:
            continue
        for sk, slabel, _ in salidas:
            a, b_ = [d[sk] for d in alto if d[sk] is not None], [d[sk] for d in bajo if d[sk] is not None]
            if len(a) < 5 or len(b_) < 5:
                continue
            dif = med(a) - med(b_)
            if abs(dif) >= 3:
                out.append({"medida": label, "unit": unit, "corte": round(corte, 2), "salida": slabel, "alto": round(med(a), 1), "bajo": round(med(b_), 1),
                            "dif": round(dif, 1), "n_alto": len(a), "n_bajo": len(b_), "key": key})
    out.sort(key=lambda x: -abs(x["dif"]))
    return {"n": len(data), "items": out[:10]}


def parts():
    """Lo que el generador aprende de los vídeos desglosados: medidas de ritmo e imagen frente a retención."""
    rows = {r["id"]: r for r in insights.sin_duplicados(insights.rows())}
    items = []
    for b in db.query("SELECT episode_id, data FROM breakdowns WHERE status = 'ok'"):
        r, m = rows.get(b["episode_id"]), (b["data"] or {}).get("medidas") or {}
        if not r or not m.get("duracion"):
            continue
        r5 = insights.ret_at(r.get("retention"), 5) if insights.curve_state(r) == "verificada" else None
        items.append({"t": r["title"][:60], "views": r.get("views"), "r5": r5, "full": r["m"].get("full_watch_pct"), "m": m,
                      "cambios": ((b["data"] or {}).get("analisis") or {}).get("cambios") or []})
    if len(items) < 2:
        return []
    items.sort(key=lambda i: -(i["views"] or 0))
    out = "DESGLOSE REAL DE TUS VÍDEOS (medido en el vídeo publicado: audio e imagen), de más a menos vistas. Úsalo para el ritmo de líneas y de planos:\n"
    for i in items[:8]:
        m = i["m"]
        out += (f"- «{i['t']}»" + (f" · {i['views']:.0f} vistas" if i["views"] else "") + (f" · queda {i['r5']:.0f} % a los 5 s" if i["r5"] is not None else "")
                + f": primera palabra en el s {m.get('primera_palabra_s')}, {m.get('palabras_por_segundo')} palabras/s, línea media {m.get('linea_media_s')} s, "
                  f"{m.get('cortes_por_10s')} cortes secos cada 10 s ({m.get('cortes_primeros_5s')} en los 5 primeros), la imagen cambia en el {m.get('segundos_con_cambio_pct', '?')} % de los segundos, imagen quieta más larga {m.get('imagen_quieta_mas_larga_s', '?')} s, "
                  f"voces {m.get('voces_pct')}\n")
    try:
        pat = patterns()
        if pat["items"]:
            out += f"Indicios del desglose ({pat['n']} vídeos; son correlaciones, no reglas):\n" + "\n".join(
                f"  · {x['medida']} por encima de {x['corte']} {x['unit']}: {x['salida']} {x['alto']} % frente a {x['bajo']} % ({x['n_alto']} y {x['n_bajo']} vídeos)" for x in pat["items"][:5]) + "\n"
    except Exception:
        pass
    ult = [c for i in items[:3] for c in i["cambios"][:2]]
    if ult:
        out += "Cambios que pidió el análisis de los vídeos más vistos:\n" + "\n".join(f"  · {c}" for c in ult[:6])
    return [out]
