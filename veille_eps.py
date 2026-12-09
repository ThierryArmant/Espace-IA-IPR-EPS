"""Veille EPS : recherche institutionnelle, cache SQLite et lancement manuel/CLI."""
import json
import os
import re
import unicodedata
from html.parser import HTMLParser
from urllib.parse import urljoin
from datetime import datetime, timezone, date, timedelta
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from flask import abort, flash, g, redirect, render_template, request, url_for

SOURCES = (
    ("DIEC / Bulletin académique", "bulletin académique Aix Marseille EPS épreuves certificatives examens sorties scolaires formation", ("bulacad.ac-aix-marseille.fr", "www.ac-aix-marseille.fr")),
    ("Bulletin officiel / Ministère", "bulletin officiel éducation nationale EPS programmes examens sécurité sorties scolaires concours CAPEPS", ("www.education.gouv.fr",)),
    ("Éduscol / Édubase", "EPS éducation physique sportive ressources programmes TraAM Édubase", ("eduscol.education.fr", "eduscol.education.gouv.fr", "edubase.eduscol.education.fr")),
    ("Légifrance", "éducation physique sportive EPS enseignement examens arrêté décret sorties scolaires", ("legifrance.gouv.fr", "www.legifrance.gouv.fr")),
    ("UNSS", "UNSS règlement fédéral circulaire nationale sport scolaire", ("unss.org", "www.unss.org")),
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS veille_eps (
    url TEXT PRIMARY KEY, source TEXT NOT NULL, title TEXT NOT NULL,
    excerpt TEXT NOT NULL, discovered TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS veille_eps_dates (url TEXT PRIMARY KEY, published TEXT NOT NULL);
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
        if host not in domains:
            return None
        return urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))
    except (ValueError, TypeError):
        return None


def normalized(value):
    return "".join(ch for ch in unicodedata.normalize("NFD", value.lower()) if unicodedata.category(ch) != "Mn")


TOPICS = re.compile(r"\beps\b|education physique|sport scolaire|\bunss\b|\bcapeps\b|sorties? scolaires?|voyages? scolaires?|responsabilite|securite des eleves|savoir.nager|aisance aquatique|inaptitude|certificati|baccalaureat|\bdnb\b|brevet national|diplome national du brevet|circulaire de rentree|concours de recrutement|traam|education inclusive|handicap|formation continue|mouvement national|protection fonctionnelle")


def relevant(source, url, title, excerpt):
    domains = next((domains for label, _, domains in SOURCES if label == source), ())
    if not allowed_url(url, domains):
        return False
    p = urlsplit(url)
    if source == "Bulletin officiel / Ministère" and not p.path.lower().startswith("/bo/"):
        return False
    if source == "DIEC / Bulletin académique" and p.hostname == "www.ac-aix-marseille.fr":
        if not re.search(r"examens?|concours|bulletin-academique|certificati|education-physique|/eps(?:/|-|$)", p.path.lower()):
            return False
    if source == "UNSS" and not re.search(r"reglement|circulaire|statut|federation|federal|federale|national|organisation", normalized(title)):
        return False
    return bool(TOPICS.search(normalized(title)))


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.href, self.parts = [], None, []
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.parts = []
    def handle_data(self, data):
        if self.href:
            self.parts.append(data)
    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links.append((self.href, " ".join(" ".join(self.parts).split())))
            self.href = None


def read_links(url, domains):
    req = Request(url, headers={"User-Agent": "Veille-EPS/1.0"})
    with urlopen(req, timeout=12) as response:
        if not allowed_url(response.geturl(), domains):
            raise ValueError("Redirection hors source")
        parser = Links()
        parser.feed(response.read(3_000_000).decode("utf-8", errors="replace"))
    return [(urljoin(url, href), title) for href, title in parser.links if title and allowed_url(urljoin(url, href), domains)]



MONTHS = {m: i for i, m in enumerate(("janvier","fevrier","mars","avril","mai","juin","juillet","aout","septembre","octobre","novembre","decembre"), 1)}


def publication_date(value):
    value = normalized(str(value or "").strip())
    try:
        if re.match(r"^\d{4}-\d{2}-\d{2}(?:$|T|t| )", value):
            return date.fromisoformat(value[:10])
        match = re.search(r"\b(\d{1,2})(?:er)?\s+(" + "|".join(MONTHS) + r")\s+(\d{4})\b", value)
        if match:
            return date(int(match[3]), MONTHS[match[2]], int(match[1]))
        match = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", value)
        if match:
            return date(int(match[3]), int(match[2]), int(match[1]))
    except ValueError:
        pass
    return None


class PublishedMeta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and (a.get("property") or a.get("name") or a.get("itemprop")) in (
            "article:published_time", "datePublished", "DC.date.issued", "dcterms.issued", "publication_date"):
            self.values.append(a.get("content"))


def official_date(url, domains):
    try:
        req = Request(url, headers={"User-Agent": "Veille-EPS/1.0"})
        with urlopen(req, timeout=6) as response:
            if not allowed_url(response.geturl(), domains):
                return None
            if "html" not in response.headers.get("Content-Type", "").lower():
                return None
            raw = response.read(1500000).decode("utf-8", errors="replace")
        parser = PublishedMeta()
        parser.feed(raw)
        for value in parser.values + re.findall(r'"datePublished"\s*:\s*"([^"]+)"', raw):
            day = publication_date(value)
            if day:
                return day
    except (OSError, ValueError):
        pass
    return None


def store_dated(db, url, source, title, excerpt, stamp, published):
    today = date.fromisoformat(stamp[:10])
    if not published or not today - timedelta(days=30) <= published <= today:
        return 0
    count = db.execute("INSERT OR IGNORE INTO veille_eps(url,source,title,excerpt,discovered) VALUES(?,?,?,?,?)",
                       (url, source, title[:300], excerpt, stamp)).rowcount
    db.execute("INSERT INTO veille_eps_dates VALUES(?,?) ON CONFLICT(url) DO UPDATE SET published=excluded.published",
               (url, published.isoformat()))
    return count


def direct_bulletins(db, stamp):
    """Repère les sommaires publics sans crédit Tavily."""
    count = errors = 0
    sources = (
        ("DIEC / Bulletin académique", "https://bulacad.ac-aix-marseille.fr/", ("bulacad.ac-aix-marseille.fr",)),
        ("Bulletin officiel / Ministère", "https://www.education.gouv.fr/le-bulletin-officiel-de-l-education-nationale-de-la-jeunesse-et-des-sports", ("www.education.gouv.fr",)),
    )
    for source, url, domains in sources:
        try:
            links = read_links(url, domains)
            if not links:
                raise ValueError("Sommaire vide")
            candidates = []
            if source.startswith("DIEC"):
                for link, title in links:
                    if re.match(r"BA\s+n", title, re.I):
                        candidates.append((link, title, "Sommaire officiel du bulletin académique. Ouvrir pour examiner les circulaires et notes de service.", publication_date(title)))
            else:
                for link, title in links:
                    if re.match(r"Bulletin officiel n", title, re.I) and re.match(r"/bo/\d{4}/(?:Hebdo|Special)", urlsplit(link).path, re.I):
                        published = publication_date(title) or official_date(link, domains)
                        if not published or not date.fromisoformat(stamp[:10]) - timedelta(days=30) <= published <= date.fromisoformat(stamp[:10]):
                            continue
                        candidates.append((link, title, "Sommaire officiel du BO. Ouvrir pour consulter les textes publiés.", published))
                        for article, heading in read_links(link, domains):
                            if relevant(source, article, heading, "") and article != link:
                                candidates.append((article, heading, title, published))
            if not candidates:
                raise ValueError("Aucun bulletin reconnu")
            with db:
                for link, title, excerpt, published in candidates:
                    count += store_dated(db, link, source, title, excerpt, stamp, published)
        except (OSError, ValueError):
            errors += 1
    return count, errors


def refresh(db):
    key = os.environ.get("HUB_TAVILY_API_KEY") or os.environ.get("TAVILY_API_KEY")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Une tentative par source et par jour (y compris les échecs).
    day = stamp[:10]
    month = day[:7]
    count, errors = direct_bulletins(db, stamp)
    skipped = 0
    if not key:
        return count, errors, len(SOURCES)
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
                    if not url or not title or not excerpt or not relevant(source, url, title, excerpt):
                        continue
                    published = official_date(url, domains)
                    count += store_dated(db, url, source, title, excerpt, stamp, published)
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
    history = request.args.get("period") == "history"
    today = datetime.now(timezone.utc).date()
    cutoff = (today - timedelta(days=7)).isoformat()
    rows = g.db.execute("""SELECT v.*, d.published FROM veille_eps v JOIN veille_eps_dates d ON v.url=d.url
        WHERE v.hidden=0 AND (?='' OR v.source=?) AND d.published<=? AND (? OR d.published>=?)
        ORDER BY d.published DESC, v.title LIMIT 200""", (source, source, today.isoformat(), history, cutoff)).fetchall()
    rows = [r for r in rows if relevant(r["source"], r["url"], r["title"], r["excerpt"]) or (r["excerpt"].startswith("Sommaire officiel") and allowed_url(r["url"], next((d for s, _, d in SOURCES if s == r["source"]), ())))]
    status = g.db.execute("SELECT * FROM veille_eps_status ORDER BY source").fetchall()
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    usage = g.db.execute("SELECT attempts FROM veille_eps_budget WHERE month=?", (month,)).fetchone()
    return render_template("veille_eps.html", rows=rows, status=status, sources=SOURCES, source=source, history=history, usage=usage[0] if usage else 0)
