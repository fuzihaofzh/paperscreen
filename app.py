from flask import Flask, render_template, jsonify, request
import requests as req
import sqlite3
import time
import threading
import os
import xml.etree.ElementTree as ET

app = Flask(__name__)

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "papers.db")

scrape_jobs = {}
job_counter = 0
lock = threading.Lock()

# Conference venues (fetched via S2 bulk)
CONF_VENUES = {
    "NeurIPS": "NeurIPS", "ICML": "ICML", "ICLR": "ICLR",
    "AAAI": "AAAI", "IJCAI": "IJCAI",
    "CVPR": "CVPR", "ICCV": "ICCV", "ECCV": "ECCV",
    "ACL": "ACL", "EMNLP": "EMNLP", "NAACL": "NAACL",
    "KDD": "KDD", "WWW": "WWW", "SIGIR": "SIGIR", "SIGMOD": "SIGMOD",
    "CHI": "CHI", "ICSE": "ICSE",
    "OSDI": "OSDI", "SOSP": "SOSP",
}

# arXiv categories (fetched via arXiv API + S2 enrichment)
ARXIV_CATEGORIES = {
    "arXiv cs.LG": "cs.LG",
    "arXiv cs.CL": "cs.CL",
    "arXiv cs.CV": "cs.CV",
    "arXiv cs.AI": "cs.AI",
    "arXiv cs.IR": "cs.IR",
    "arXiv cs.RO": "cs.RO",
    "arXiv cs.SE": "cs.SE",
    "arXiv cs.CR": "cs.CR",
    "arXiv stat.ML": "stat.ML",
    "arXiv math.OC": "math.OC",
    "arXiv eess.SP": "eess.SP",
}

ALL_VENUES = {**CONF_VENUES, **ARXIV_CATEGORIES}
VENUE_LIST = sorted(CONF_VENUES.keys()) + ["---"] + sorted(ARXIV_CATEGORIES.keys())


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS papers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            abstract TEXT DEFAULT '',
            authors TEXT DEFAULT '',
            citations INTEGER DEFAULT 0,
            year INTEGER,
            venue TEXT,
            url TEXT DEFAULT '',
            affiliations TEXT DEFAULT '',
            scraped_venue TEXT NOT NULL,
            scraped_year INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(title, scraped_venue, scraped_year)
        );

        CREATE TABLE IF NOT EXISTS scrape_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            venue TEXT NOT NULL,
            year INTEGER NOT NULL,
            paper_count INTEGER DEFAULT 0,
            scraped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(venue, year)
        );

        CREATE INDEX IF NOT EXISTS idx_papers_venue_year ON papers(scraped_venue, scraped_year);
    """)
    conn.commit()
    conn.close()


def save_papers_to_db(venue, year, papers):
    conn = get_db()
    cur = conn.cursor()
    for p in papers:
        cur.execute("""
            INSERT INTO papers (title, abstract, authors, citations, year, venue, url, affiliations, scraped_venue, scraped_year)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(title, scraped_venue, scraped_year)
            DO UPDATE SET abstract=excluded.abstract, authors=excluded.authors,
                         citations=excluded.citations, url=excluded.url, affiliations=excluded.affiliations
        """, (p["title"], p["abstract"], p["authors"], p["citations"],
              p["year"], p["venue"], p["url"], p.get("affiliations", ""), venue, year))
    cur.execute("""
        INSERT INTO scrape_history (venue, year, paper_count, scraped_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(venue, year)
        DO UPDATE SET paper_count=excluded.paper_count, scraped_at=CURRENT_TIMESTAMP
    """, (venue, year, len(papers)))
    conn.commit()
    conn.close()


def load_papers_from_db(venue, year):
    conn = get_db()
    if venue == "All" and year == 0:
        rows = conn.execute(
            "SELECT title, abstract, authors, MAX(citations) as citations, year, venue, url, affiliations FROM papers GROUP BY title ORDER BY citations DESC"
        ).fetchall()
    elif venue == "All":
        rows = conn.execute(
            "SELECT title, abstract, authors, MAX(citations) as citations, year, venue, url, affiliations FROM papers WHERE scraped_year=? GROUP BY title ORDER BY citations DESC",
            (year,)
        ).fetchall()
    elif year == 0:
        rows = conn.execute(
            "SELECT title, abstract, authors, MAX(citations) as citations, year, venue, url, affiliations FROM papers WHERE scraped_venue=? GROUP BY title ORDER BY citations DESC",
            (venue,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT title, abstract, authors, citations, year, venue, url, affiliations FROM papers WHERE scraped_venue=? AND scraped_year=? ORDER BY citations DESC",
            (venue, year)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_scrape_history():
    conn = get_db()
    rows = conn.execute(
        "SELECT venue, year, paper_count, scraped_at FROM scrape_history ORDER BY scraped_at DESC"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def has_cached_data(venue, year):
    conn = get_db()
    row = conn.execute(
        "SELECT paper_count FROM scrape_history WHERE venue=? AND year=?",
        (venue, year)
    ).fetchone()
    conn.close()
    return row is not None and row["paper_count"] > 0


def fetch_papers_s2_bulk(venue, year, job_id):
    """Fetch papers using Semantic Scholar bulk search API.
    Returns all papers with title, abstract, authors, citations in one go.
    Bulk API has higher rate limits than regular search.
    """
    base_url = "https://api.semanticscholar.org/graph/v1/paper/search/bulk"
    token = None
    total_fetched = 0
    retries = 0
    max_retries = 3

    while True:
        params = {
            "query": "",
            "venue": venue,
            "year": str(year),
            "fields": "title,abstract,citationCount,authors,year,venue,url,externalIds",
        }
        if token:
            params["token"] = token

        try:
            resp = req.get(base_url, params=params, timeout=60)
            if resp.status_code == 429:
                retries += 1
                if retries > max_retries:
                    print("S2 bulk: max retries reached")
                    break
                wait = min(30, 5 * retries)
                with lock:
                    scrape_jobs[job_id]["status_detail"] = f"Rate limited, waiting {wait}s"
                time.sleep(wait)
                continue
            if resp.status_code != 200:
                print(f"S2 bulk returned {resp.status_code}: {resp.text[:200]}")
                break

            data = resp.json()
            total = data.get("total", 0)
            token = data.get("token")
            batch = data.get("data", [])
            if not batch:
                break

            retries = 0  # reset on success
            new_papers = []
            for p in batch:
                authors = p.get("authors") or []
                author_str = ", ".join(a.get("name", "") for a in authors)
                new_papers.append({
                    "title": p.get("title", ""),
                    "abstract": p.get("abstract", "") or "",
                    "authors": author_str,
                    "citations": p.get("citationCount", 0) or 0,
                    "year": p.get("year", year),
                    "venue": p.get("venue", venue),
                    "url": p.get("url", ""),
                    "affiliations": "",
                    "_paper_id": p.get("paperId", ""),
                })

            dedup_extend(job_id, new_papers)
            with lock:
                total_fetched = scrape_jobs[job_id]["count"]
                scrape_jobs[job_id]["status_detail"] = f"S2 bulk ({total_fetched}/{total})"

            if not token:
                break
            time.sleep(1)
        except Exception as e:
            print(f"S2 bulk error: {e}")
            retries += 1
            if retries > max_retries:
                break
            time.sleep(5)

    # Enrich affiliations for papers that didn't get them from bulk search
    with lock:
        all_papers = scrape_jobs[job_id]["papers"]
        scrape_jobs[job_id]["status_detail"] = "Enriching affiliations via S2"

    need_affil = [(i, p) for i, p in enumerate(all_papers) if not p.get("affiliations") and p.get("_paper_id")]
    s2_batch_size = 400
    for start in range(0, len(need_affil), s2_batch_size):
        batch = need_affil[start:start + s2_batch_size]
        ids = [p["_paper_id"] for _, p in batch]
        try:
            resp = req.post(
                "https://api.semanticscholar.org/graph/v1/paper/batch",
                json={"ids": ids},
                params={"fields": "authors,authors.affiliations"},
                timeout=60,
            )
            if resp.status_code == 429 or resp.status_code != 200:
                break
            results = resp.json()
            for (idx, _), result in zip(batch, results):
                if result and result.get("authors"):
                    affil_parts = []
                    for a in result["authors"]:
                        for aff in (a.get("affiliations") or []):
                            if aff and aff not in affil_parts:
                                affil_parts.append(aff)
                    if affil_parts:
                        all_papers[idx]["affiliations"] = "; ".join(affil_parts)
            with lock:
                enriched = min(start + s2_batch_size, len(need_affil))
                scrape_jobs[job_id]["status_detail"] = f"Enriching affiliations ({enriched}/{len(need_affil)})"
            time.sleep(1.5)
        except Exception as e:
            print(f"S2 affiliation enrichment error: {e}")
            break

    # Clean up internal keys
    for p in all_papers:
        p.pop("_paper_id", None)

    with lock:
        return scrape_jobs[job_id]["papers"]


def fetch_papers_arxiv(venue, year, job_id):
    """Fetch papers from arXiv API by category, then enrich with S2 for citations."""
    category = ARXIV_CATEGORIES[venue]
    papers = []
    batch_size = 200  # arXiv API max per request
    offset = 0
    max_papers = 2000  # cap for arXiv (very large categories)

    ATOM_NS = "http://www.w3.org/2005/Atom"

    while offset < max_papers:
        params = {
            "search_query": f"cat:{category} AND submittedDate:[{year}01010000 TO {year}12312359]",
            "start": offset,
            "max_results": batch_size,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
        try:
            resp = req.get("http://export.arxiv.org/api/query", params=params, timeout=60)
            if resp.status_code != 200:
                print(f"arXiv returned {resp.status_code}")
                break
            root = ET.fromstring(resp.text)
            entries = root.findall(f"{{{ATOM_NS}}}entry")
            if not entries:
                break

            new_batch = []
            for entry in entries:
                title = (entry.findtext(f"{{{ATOM_NS}}}title") or "").strip().replace("\n", " ")
                abstract = (entry.findtext(f"{{{ATOM_NS}}}summary") or "").strip().replace("\n", " ")
                authors_els = entry.findall(f"{{{ATOM_NS}}}author")
                author_names = [(a.findtext(f"{{{ATOM_NS}}}name") or "").strip() for a in authors_els]
                # Get arxiv ID from <id> tag
                arxiv_url = (entry.findtext(f"{{{ATOM_NS}}}id") or "").strip()
                arxiv_id = arxiv_url.split("/abs/")[-1] if "/abs/" in arxiv_url else ""
                # Get PDF link
                pdf_link = ""
                for link in entry.findall(f"{{{ATOM_NS}}}link"):
                    if link.get("title") == "pdf":
                        pdf_link = link.get("href", "")
                        break

                new_batch.append({
                    "title": title,
                    "abstract": abstract,
                    "authors": ", ".join(author_names),
                    "citations": 0,
                    "year": year,
                    "venue": venue,
                    "url": arxiv_url or pdf_link,
                    "affiliations": "",
                    "_arxiv_id": arxiv_id,
                })

            dedup_extend(job_id, new_batch)
            with lock:
                total_fetched = scrape_jobs[job_id]["count"]
                scrape_jobs[job_id]["status_detail"] = f"{venue} ({total_fetched} papers)"

            offset += batch_size
            if len(entries) < batch_size:
                break
            time.sleep(3)  # arXiv rate limit: 3s between requests
        except Exception as e:
            print(f"arXiv error: {e}")
            break

    # Enrich with S2 for citation counts + affiliations
    with lock:
        all_papers = scrape_jobs[job_id]["papers"]
        scrape_jobs[job_id]["status_detail"] = "Enriching citations & affiliations via S2"

    # Batch lookup by arXiv IDs
    s2_batch_size = 400
    arxiv_indexed = [(i, p) for i, p in enumerate(all_papers) if p.get("_arxiv_id")]
    for start in range(0, len(arxiv_indexed), s2_batch_size):
        batch = arxiv_indexed[start:start + s2_batch_size]
        ids = [f"ArXiv:{p['_arxiv_id']}" for _, p in batch]
        try:
            resp = req.post(
                "https://api.semanticscholar.org/graph/v1/paper/batch",
                json={"ids": ids},
                params={"fields": "citationCount,authors,authors.affiliations"},
                timeout=60,
            )
            if resp.status_code == 429:
                print("S2 rate limited during arXiv enrichment, skipping rest")
                break
            if resp.status_code != 200:
                print(f"S2 batch returned {resp.status_code}")
                break
            results = resp.json()
            for (idx, _), result in zip(batch, results):
                if result is not None:
                    all_papers[idx]["citations"] = result.get("citationCount", 0) or 0
                    # Extract affiliations
                    affil_parts = []
                    for a in (result.get("authors") or []):
                        for aff in (a.get("affiliations") or []):
                            if aff and aff not in affil_parts:
                                affil_parts.append(aff)
                    if affil_parts:
                        all_papers[idx]["affiliations"] = "; ".join(affil_parts)
            with lock:
                enriched = min(start + s2_batch_size, len(arxiv_indexed))
                scrape_jobs[job_id]["status_detail"] = f"Enriching citations & affiliations ({enriched}/{len(arxiv_indexed)})"
            time.sleep(1.5)
        except Exception as e:
            print(f"S2 enrichment error: {e}")
            break

    # Clean up internal keys
    for p in all_papers:
        p.pop("_arxiv_id", None)

    return all_papers


def dedup_extend(job_id, new_papers):
    """Extend job papers list, skipping titles already seen."""
    with lock:
        seen = scrape_jobs[job_id].setdefault("_seen_titles", set())
        for p in new_papers:
            title = p.get("title", "")
            if title not in seen:
                seen.add(title)
                scrape_jobs[job_id]["papers"].append(p)
        scrape_jobs[job_id]["count"] = len(scrape_jobs[job_id]["papers"])


def scrape_single_venue(job_id, venue, year, force):
    """Scrape a single venue+year. Returns papers list."""
    if not force and has_cached_data(venue, year):
        papers = load_papers_from_db(venue, year)
        dedup_extend(job_id, papers)
        return papers

    if venue in ARXIV_CATEGORIES:
        papers = fetch_papers_arxiv(venue, year, job_id)
    else:
        papers = fetch_papers_s2_bulk(venue, year, job_id)

    if papers:
        save_papers_to_db(venue, year, papers)
    return papers


def scrape_worker(job_id, venue, year, force):
    with lock:
        scrape_jobs[job_id]["status"] = "running"

    if venue == "All":
        # Scrape all venues (conferences + arXiv) for this year
        venues_to_scrape = list(CONF_VENUES.keys()) + list(ARXIV_CATEGORIES.keys())
        for i, v in enumerate(venues_to_scrape):
            with lock:
                scrape_jobs[job_id]["status_detail"] = f"{v} ({i+1}/{len(venues_to_scrape)})"
            scrape_single_venue(job_id, v, year, force)
    else:
        if not force and has_cached_data(venue, year):
            papers = load_papers_from_db(venue, year)
            with lock:
                scrape_jobs[job_id]["status"] = "done"
                scrape_jobs[job_id]["papers"] = papers
                scrape_jobs[job_id]["count"] = len(papers)
                scrape_jobs[job_id]["from_cache"] = True
            return

        if venue in ARXIV_CATEGORIES:
            fetch_papers_arxiv(venue, year, job_id)
        else:
            fetch_papers_s2_bulk(venue, year, job_id)

        with lock:
            papers = scrape_jobs[job_id]["papers"]
        if papers:
            save_papers_to_db(venue, year, papers)

    with lock:
        scrape_jobs[job_id]["status"] = "done"
        scrape_jobs[job_id]["count"] = len(scrape_jobs[job_id]["papers"])
        scrape_jobs[job_id]["from_cache"] = False
        scrape_jobs[job_id]["status_detail"] = "Complete"
        scrape_jobs[job_id].pop("_seen_titles", None)


@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.route("/")
def index():
    return render_template("index.html", venues=VENUE_LIST)


@app.route("/api/scrape", methods=["POST"])
def start_scrape():
    global job_counter
    data = request.json
    venue = data.get("venue")
    year = data.get("year")
    force = data.get("force", False)

    if venue != "All" and venue not in ALL_VENUES:
        return jsonify({"error": "Invalid venue"}), 400
    if year is None or not str(year).isdigit():
        return jsonify({"error": "Invalid year"}), 400

    year = int(year)
    with lock:
        job_counter += 1
        job_id = job_counter
        scrape_jobs[job_id] = {
            "status": "pending", "venue": venue, "year": year,
            "papers": [], "count": 0, "from_cache": False, "status_detail": "",
        }

    t = threading.Thread(target=scrape_worker, args=(job_id, venue, year, force))
    t.daemon = True
    t.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<int:job_id>")
def job_status(job_id):
    with lock:
        job = scrape_jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    # Return current papers snapshot for live update (cap at 500 per poll)
    since = request.args.get("since", 0, type=int)
    papers = job.get("papers", [])
    new_papers = papers[since:since + 500]
    return jsonify({
        "status": job["status"],
        "count": job["count"],
        "venue": job["venue"],
        "year": job["year"],
        "status_detail": job.get("status_detail", ""),
        "from_cache": job.get("from_cache", False),
        "new_papers": new_papers,
        "total_so_far": len(papers),
    })


@app.route("/api/papers/<int:job_id>")
def get_papers(job_id):
    with lock:
        job = scrape_jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({
        "status": job["status"],
        "papers": job["papers"],
        "count": job["count"],
        "from_cache": job.get("from_cache", False),
    })


@app.route("/api/history")
def history():
    return jsonify(get_scrape_history())


@app.route("/api/cached/All/<int:year>")
def cached_all_venue(year):
    papers = load_papers_from_db("All", year)
    return jsonify({"papers": papers, "count": len(papers)})


@app.route("/api/cached/All/0")
def cached_all():
    papers = load_papers_from_db("All", 0)
    return jsonify({"papers": papers, "count": len(papers)})


@app.route("/api/cached/<path:venue>/0")
def cached_all_year(venue):
    papers = load_papers_from_db(venue, 0)
    return jsonify({"papers": papers, "count": len(papers)})


@app.route("/api/cached/<path:venue>/<int:year>")
def cached_papers(venue, year):
    papers = load_papers_from_db(venue, year)
    return jsonify({"papers": papers, "count": len(papers)})


@app.route("/api/delete/<path:venue>/<int:year>", methods=["DELETE"])
def delete_cached(venue, year):
    conn = get_db()
    conn.execute("DELETE FROM papers WHERE scraped_venue=? AND scraped_year=?", (venue, year))
    conn.execute("DELETE FROM scrape_history WHERE venue=? AND year=?", (venue, year))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


init_db()

if __name__ == "__main__":
    app.run(debug=True, port=5555)
