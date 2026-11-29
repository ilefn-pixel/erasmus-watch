#!/usr/bin/env python3
"""
Erasmus+ watcher for a University of Sfax M1 student (and M2 in 2027/28) (English / communication).

What it does on every run:
  1. Opens the pages in WATCH_URLS and collects links to calls (PDFs / news posts).
  2. Reads each NEW call (PDF or web page) and classifies it.
  3. Sends a phone notification through ntfy.sh for relevant ones.

Setup: set the NTFY_TOPIC environment variable to a long, random topic name and
subscribe to the same topic in the free ntfy app on your phone.
"""
import io
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

# ----------------------------------------------------------------- CONFIG ---
# Put the page(s) where the university publishes its calls. Add the English
# department / Faculty of Letters (FLSHS) news page too if it has its own.
WATCH_URLS = [
    "https://uss.rnu.tn/news",
]

# Words that make a link worth opening (checked on link text + URL).
LINK_HINTS = r"erasmus|appel|candidature|mobilit|bourse|\.pdf|news|actualit"

# Anything here triggers a notification even if the classifier is unsure.
EXTRA_KEYWORDS = [
    "professional english",
    "anglais de communication",
    "english for communication",
    "communication",
    "business english",
    "entrepreneuriat",
    "entrepreneurship",
]

STATE_FILE = Path(os.environ.get("STATE_FILE", "seen.json"))
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
VERIFY_SSL = os.environ.get("VERIFY_SSL", "1") != "0"  # set 0 if the site's certificate fails
MAX_LINKS = 80
HEADERS = {"User-Agent": "Mozilla/5.0 (erasmus-watcher; personal use)"}
# ----------------------------------------------------------------------------


def norm(text: str) -> str:
    """Lowercase + strip accents so 'Études' matches 'etudes'."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text.lower())


RX = {
    "erasmus": r"erasmus|ka171|ka131|mobilite internationale de credits",
    "student": r"etudiant|masterant|candidats? etudiants?",
    "staff": r"staff|enseignants? permanents?|personnel administratif",
    # M1 in all the ways Tunisian calls write it
    "m1": r"\bm1\b|master\s*1\b|\b1(?:ere|er|re)\s+(?:annee\s+)?(?:de\s+)?master|"
          r"premiere annee(?: de)? master|\b1(?:ere|er|re)\s+master",
    # M2 (you will be in M2 in 2027/28)
    "m2": r"\b2(?:eme|e|nd)\s+(?:annee\s+)?(?:de\s+)?master|\bm2\b|master\s*2\b|"
          r"deuxieme annee(?: de)? master",
    # levels that never fit you
    "other_level": r"doctora|\blicence\b|\bl[123]\b|cycle ingenieur",
    # academic year 2027/2028 (or autumn 2027 = first semester)
    "target_year": r"2027\s*[/\-]\s*(?:20)?28|\bau\s*:?\s*2027|"
                   r"(?:septembre|octobre|novembre|automne|1er semestre|premier semestre)[^.\n]{0,25}(?<![/\-\d])2027(?![/\-]?\d)",
    # any academic year written like 2025/2026, 2026-27
    "any_year": r"20(?:2[0-9])\s*[/\-]\s*(?:20)?2[0-9]",
    # your field
    "english": r"anglais|english|langue anglaise|etudes anglaises|"
               r"communication|linguistique|traduction|langues? (?:etrangeres|appliquees|vivantes)",
    # business-related fields (any faculty)
    "business": r"business|management|marketing|entrepreneur|commerce|commercial|gestion|economi|"
                r"finance|ressources humaines|relations publiques|administration des affaires|"
                r"affaires internationales|\bmba\b|digital|numerique",
    # does the call name ANY faculty / school / department / speciality?
    "faculty_named": r"faculte|institut superieur|ecole nationale|ecole superieure|"
                     r"departement|specialite|filiere",
    # call open to everyone
    "open": r"toutes? (?:les )?(?:specialites|disciplines|filieres)|tous (?:les )?domaines|"
            r"all (?:fields|disciplines|majors)|tous les etudiants de l.universite",
    # faculty that hosts the English department
    "flshs": r"lettres et sciences humaines|flshs",
    # departments that are clearly NOT yours
    "other_dept": r"histoire|geographie|italien|arabe|archeolog|physique|chimie|biologie|"
                  r"informatique|sport|droit\b|ingenieur|technologie|medecine|handicap",
    "deadline": r"(?:date limite|delai|avant le|au plus tard|deadline)[^.\n]{0,90}",
}


def classify(raw_text: str):
    """Return (tier, reasons). tier is 'strong', 'possible' or None."""
    t = norm(raw_text)
    t = re.sub(r"(20\d\d)\s*([/\-])\s*(\d)", r"\1\2\3", t)
    head = t[:1500]

    if not re.search(RX["erasmus"], t):
        return None, []

    reasons = []
    extra = [k for k in EXTRA_KEYWORDS if norm(k) in t]

    has_student = bool(re.search(RX["student"], t))
    staff_only = bool(re.search(RX["staff"], head)) and not has_student
    if staff_only:
        return None, ["staff-only call"]

    english = bool(re.search(RX["english"], t))
    open_call = bool(re.search(RX["open"], t))
    m1 = bool(re.search(RX["m1"], t))
    m2 = bool(re.search(RX["m2"], t))
    target_year = bool(re.search(RX["target_year"], t))
    other_year = bool(re.search(RX["any_year"], t)) and not target_year
    m2_target = m2 and target_year              # M2 for 2027/28: exactly what you want
    m2_unknown = m2 and not target_year and not other_year   # M2, no year stated: check manually
    level_fits = m1 or m2_target or m2_unknown
    level_bad = (bool(re.search(RX["other_level"], t)) or m2) and not level_fits
    flshs = bool(re.search(RX["flshs"], t))
    other_dept = bool(re.search(RX["other_dept"], t))
    business = bool(re.search(RX["business"], t))
    no_faculty = not re.search(RX["faculty_named"], t)

    if m1:
        reasons.append("M1 mentioned")
    if m2_target:
        reasons.append("M2 for 2027/2028")
    elif m2_unknown:
        reasons.append("M2, year not stated - check it is 2027/28")
    if english:
        reasons.append("English/communication field")
    if open_call:
        reasons.append("open to all fields")
    if business:
        reasons.append("business-related")
    if no_faculty:
        reasons.append("no faculty specified")
    if flshs:
        reasons.append("Faculty of Letters")
    if level_bad:
        reasons.append("wrong level or wrong year (not M1 / M2 2027-28)")
    if extra:
        reasons.append("keyword: " + ", ".join(extra))

    field_ok = english or business or open_call or no_faculty
    if field_ok and (m1 or m2_target):
        return "strong", reasons
    if field_ok and not level_bad:
        return "possible", reasons
    if level_fits and flshs and not other_dept:
        return "possible", reasons
    if extra and has_student and not level_bad:
        return "possible", reasons
    return None, reasons


# ------------------------------------------------------------- fetching ----
def get(url, attempts=3):
    last = None
    for i in range(attempts):
        try:
            return requests.get(url, headers=HEADERS, timeout=(30, 60), verify=VERIFY_SSL)
        except requests.RequestException as e:
            last = e
            print(f"  attempt {i + 1}/{attempts} failed for {url}: {type(e).__name__}", file=sys.stderr)
            time.sleep(5)
    raise last


USE_PROXY = False                      # switches on automatically if the site refuses us
PROXY_PREFIX = "https://r.jina.ai/"    # free public "reader" service that fetches a page for us


def proxy_get(url):
    """Fetch a public page/PDF through the reader service (returns markdown text)."""
    r = requests.get(
        PROXY_PREFIX + url,
        headers={**HEADERS, "Accept": "text/plain"},
        timeout=(20, 120),
    )
    r.raise_for_status()
    time.sleep(4)  # stay well under the service's rate limit
    return r.text


def parse_markdown_links(md, base_url):
    links = {}
    for label, url in re.findall(r"\[([^\]]*)\]\((https?://[^)\s]+|/[^)\s]*)", md):
        url = urljoin(base_url, url)
        if re.search(LINK_HINTS, norm(label + " " + url)):
            links[url] = label
    return links


def collect_links(page_url):
    global USE_PROXY
    if not USE_PROXY:
        try:
            r = get(page_url)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")
            links = {}
            for a in soup.find_all("a", href=True):
                url = urljoin(page_url, a["href"])
                label = a.get_text(" ", strip=True)
                if re.search(LINK_HINTS, norm(label + " " + url)):
                    links[url] = label
            return links
        except requests.RequestException as e:
            print(f"! direct connection failed ({type(e).__name__}); switching to reader proxy", file=sys.stderr)
            USE_PROXY = True
    return parse_markdown_links(proxy_get(page_url), page_url)


def read_document(url):
    if USE_PROXY:
        return proxy_get(url)
    r = get(url)
    r.raise_for_status()
    ctype = r.headers.get("content-type", "").lower()
    if url.lower().split("?")[0].endswith(".pdf") or "pdf" in ctype:
        reader = PdfReader(io.BytesIO(r.content))
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


# --------------------------------------------------------- notifications ---
def notify(title, message, url=None, urgent=False):
    print(f"[notify] {title}\n{message}\n")
    if not NTFY_TOPIC:
        print("  (NTFY_TOPIC not set, printing only)")
        return
    headers = {
        "Title": title.encode("ascii", "ignore").decode(),
        "Priority": "high" if urgent else "default",
        "Tags": "mortar_board",
    }
    if url:
        headers["Click"] = url
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers=headers,
        timeout=20,
    )


def summarize(text):
    clean = re.sub(r"\s+", " ", text).strip()
    m = re.search(RX["deadline"], norm(clean))
    deadline = f"\nDeadline hint: {m.group(0).strip()}" if m else ""
    return clean[:220] + deadline


# ------------------------------------------------------------------ main ---
def main():
    first_run = not STATE_FILE.exists()
    seen = set(json.loads(STATE_FILE.read_text())) if not first_run else set()
    matches = []
    pages_ok = 0

    for page in WATCH_URLS:
        try:
            links = collect_links(page)
        except Exception as e:
            print(f"! could not read {page}: {e}", file=sys.stderr)
            continue
        pages_ok += 1
        for url, label in list(links.items())[:MAX_LINKS]:
            if url in seen:
                continue
            seen.add(url)
            try:
                text = read_document(url)
            except Exception as e:
                print(f"! could not read {url}: {e}", file=sys.stderr)
                continue
            tier, reasons = classify(text)
            if tier:
                matches.append((tier, url, label, reasons, text))

    if pages_ok == 0:
        # Nothing was reachable: keep the state untouched and fail the run, so GitHub
        # shows a red X (and emails you) instead of a misleading "all good".
        print("ERROR: none of the WATCH_URLS could be opened. No state saved.", file=sys.stderr)
        sys.exit(1)

    STATE_FILE.write_text(json.dumps(sorted(seen), indent=1))

    if first_run:
        # Don't spam: send one summary of what is currently published.
        if matches:
            body = "\n".join(f"- [{t}] {u}" for t, u, *_ in matches[:15])
            notify("Erasmus watcher started", f"{len(matches)} current relevant call(s):\n{body}")
        else:
            notify("Erasmus watcher started", "No relevant call found right now. I will keep watching.")
        return

    for tier, url, label, reasons, text in matches:
        title = "STRONG Erasmus match (M1 / M2 27-28)" if tier == "strong" else "Possible Erasmus match"
        msg = f"{label or 'New call'}\n{summarize(text)}\nWhy: {'; '.join(reasons)}"
        notify(title, msg, url, urgent=(tier == "strong"))


if __name__ == "__main__":
    main()
