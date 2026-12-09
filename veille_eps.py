"""Veille EPS : recherche institutionnelle, cache SQLite et lancement manuel/CLI."""
import json
import os
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from flask import abort, flash, g, redirect, render_template, request, url_for

SOURCES = (
    ("Éduscol / Édubase", "éducation physique et sportive EPS programmes ressources actualités", ("eduscol.education.fr", "eduscol.education.gouv.fr")),
    ("DIEC / Bulletin académique", "EPS examens épreuves certificatives DIEC session calendrier Aix Marseille", ("ac-aix-marseille.fr",)),
    ("Bulletin officiel / Ministère", "éducation physique et sportive EPS programmes examens sécurité bulletin officiel", ("education.gouv.fr",)),
    ("Légifrance", "éducation physique et sportive EPS arrêté décret examens enseignement", ("legifrance.gouv.fr",)),
    ("UNSS", "sport scolaire UNSS actualités réglementation", ("unss.org",)),
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS veille_eps (
    url TEXT PRIMARY KEY, source TEXT NOT NULL, title TEXT NOT NULL,
    excerpt TEXT NOT NULL, discovered TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS veille_eps_budget (month TEXT PRIMARY KEY, attempts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS veille_eps_status (
    source TEXT PRIMARY KEY, checked TEXT NOT NULL, state TEXT NOT NULL
);
"""


def allowed_url(value, domains):
    try:
        p = urlsplit(value)
        if p.scheme != "https" or p.username or p.password or p.port not in (None, 443):
            return None
        host = p.hostname or ""
        if not any(host == d or host.endswith("." + d) for d in domains):
            return None
        return urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))
    except (ValueError, TypeError):
        return None


def refresh(db):
    key = os.environ.get("HUB_TAVILY_API_KEY") or os.environ.get("TAVILY_API_KEY")
    if not key:
        raise ValueError("Clé de recherche Tavily absente de la configuration privée du serveur.")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Une tentative par source et par jour (y compris les échecs).
    day = stamp[:10]
    month = day[:7]
    count, errors, skipped = 0, 0, 0
    for source, query, domains in SOURCES:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT checked FROM veille_eps_status WHERE source=?", (source,)).fetchone()
            if row and row[0][:10] == day:
                skipped += 1
                continue
            used = db.execute("SELECT attempts FROM veille_eps_budget WHERE month=?", (month,)).fetchone()
            if used and used[0] >= 250:
                skipped += 1
                continue
            db.execute("INSERT INTO veille_eps_budget VALUES(?,1) ON CONFLICT(month) DO UPDATE SET attempts=attempts+1", (month,))
            db.execute("INSERT INTO veille_eps_status VALUES(?,?,?) ON CONFLICT(source) DO UPDATE SET checked=excluded.checked,state=excluded.state",
                       (source, stamp, "Recherche en cours ou interrompue"))
        try:
            payload = json.dumps({"query": query, "search_depth": "basic", "auto_parameters": False,
                                  "time_range": "month", "max_results": 8,
                                  "include_domains": list(domains), "include_answer": False}).encode()
            req = Request("https://api.tavily.com/search", data=payload,
                          headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
            with urlopen(req, timeout=12) as response:
                results = json.loads(response.read(2_000_000)).get("results", [])
            with db:
                for item in results:
                    url = allowed_url(item.get("url", ""), domains)
                    title = str(item.get("title") or "").strip()[:300]
                    excerpt = str(item.get("content") or "").strip()[:1200]
                    if not url or not title or not excerpt:
                        continue
                    count += db.execute("INSERT OR IGNORE INTO veille_eps(url,source,title,excerpt,discovered) VALUES(?,?,?,?,?)",
                                        (url, source, title, excerpt, stamp)).rowcount
                db.execute("UPDATE veille_eps_status SET state=? WHERE source=?", ("Recherche terminée", source))
        except (OSError, ValueError, TypeError, KeyError):
            errors += 1
            with db:
                db.execute("UPDATE veille_eps_status SET state=? WHERE source=?", ("Source ou API indisponible", source))
    return count, errors, skipped


def page():
    if request.method == "POST":
        if not g.user["admin"]:
            abort(403)
        if request.form.get("action") == "hide":
            with g.db:
                g.db.execute("UPDATE veille_eps SET hidden=1 WHERE url=?", (request.form.get("url"),))
            flash("Résultat retiré de la veille.")
        elif request.form.get("action") == "refresh":
            try:
                g.db.rollback()
                n, errors, skipped = refresh(g.db)
                flash(f"{n} nouveaux résultats ; {errors} sources en erreur ; {skipped} déjà interrogées aujourd’hui.")
            except ValueError as error:
                flash(str(error))
        else:
            abort(400)
        return redirect(url_for("ipr.module_page", module="publications"), code=303)
    source = request.args.get("source", "")
    rows = g.db.execute("SELECT * FROM veille_eps WHERE hidden=0 AND (?='' OR source=?) ORDER BY discovered DESC, title LIMIT 200", (source, source)).fetchall()
    status = g.db.execute("SELECT * FROM veille_eps_status ORDER BY source").fetchall()
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    usage = g.db.execute("SELECT attempts FROM veille_eps_budget WHERE month=?", (month,)).fetchone()
    return render_template("veille_eps.html", rows=rows, status=status, sources=SOURCES, source=source, usage=usage[0] if usage else 0)
