#!/usr/bin/env python3
"""Genera feed RSS per siti che non ne hanno uno.

Il feed contiene solo titolo, link, data ed estratto: il testo completo lo
scarica Feeder sul telefono (opzione "Recupera articolo intero").

Siti gestiti:
- Il Giornale dell'Arte, con la configurazione fissa SITO_GIORNALE_ARTE qui
  sotto: produce docs/feed.xml e docs/state.json, esattamente come prima.
- Ogni altro sito elencato in siti.txt (un indirizzo per riga, quello della
  pagina con gli ultimi articoli): produce docs/<nome>.xml e
  docs/state-<nome>.json, dove <nome> è il dominio con i punti al posto dei
  trattini (es. www.artribune.com -> artribune-com.xml).

Uso:
    python build_feed.py          # scrive i feed in docs/
    python build_feed.py --dry    # stampa cosa trova, senza scrivere nulla
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlsplit
from xml.sax.saxutils import escape

import requests
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
MAX_ITEMS = 80  # articoli tenuti in ogni feed
MAX_NEW = 30    # articoli nuovi scaricati per ogni sito a ogni esecuzione
DELAY = 1.5     # secondi tra una richiesta e l'altra
SITI_FILE = "siti.txt"

# Il Giornale dell'Arte: configurazione storica, da non toccare. Il suo feed
# (docs/feed.xml) è quello già usato in Feeder.
SITO_GIORNALE_ARTE = {
    "nome": "giornale-arte",
    "generico": False,
    "base": "https://www.ilgiornaledellarte.com",
    "pagine": ["https://www.ilgiornaledellarte.com/UltimiArticoli", "https://www.ilgiornaledellarte.com/"],
    "host": ["www.ilgiornaledellarte.com", "ilgiornaledellarte.com"],
    "prefisso": "/Articolo/",
    "suffisso_titolo": re.compile(r"\s*[\|\-–]\s*Il Giornale dell.Arte.*$", re.I),
    "titolo": "Il Giornale dell'Arte (feed personale)",
    "link": "https://www.ilgiornaledellarte.com/",
    "descrizione": "Ultimi articoli de Il Giornale dell'Arte",
    "feed": "feed.xml",
    "stato": "state.json",
}

# Per i siti di siti.txt senza prefisso indicato: parti di indirizzo che non
# sono articoli (menu, categorie, pagine di servizio).
NON_ARTICOLI = {
    "tag", "tags", "category", "categoria", "categorie", "category-name", "author", "autore",
    "autori", "authors", "page", "pagina", "search", "cerca", "ricerca", "login", "logout",
    "account", "abbonati", "abbonamento", "abbonamenti", "newsletter", "contatti", "contact",
    "chi-siamo", "about", "privacy", "privacy-policy", "cookie", "cookie-policy", "feed", "rss",
    "wp-content", "wp-admin", "wp-json", "sezione", "sezioni", "sottosezione", "rubrica",
    "rubriche", "argomenti", "topic", "topics", "shop", "carrello", "cart", "redazione",
    "pubblicita", "termini", "note-legali", "faq", "eventi-calendario",
}
ESTENSIONI_NON_ARTICOLO = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".pdf", ".xml",
                           ".css", ".js", ".zip", ".mp3", ".mp4")
TIPI_ARTICOLO = {"article", "news", "newsarticle", "blogposting", "blog"}


def get(url):
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "it"}, timeout=30)
    r.raise_for_status()
    r.encoding = r.apparent_encoding if r.encoding in (None, "ISO-8859-1") else r.encoding
    return r.text


# ---------------------------------------------------------------------------
# Riconoscimento dei link agli articoli

def sembra_articolo(path):
    """Per i siti senza prefisso: indovina se un percorso è un articolo."""
    low = path.lower()
    if low.endswith(ESTENSIONI_NON_ARTICOLO):
        return False
    segmenti = [s for s in low.split("/") if s]
    if not segmenti or any(s in NON_ARTICOLI for s in segmenti):
        return False
    ultimo = re.sub(r"\.(html?|php|aspx?)$", "", segmenti[-1])
    if ultimo.count("-") >= 3:                     # slug tipo titolo-dell-articolo
        return True
    if re.search(r"/20\d\d/\d{1,2}/", low) and len(segmenti) >= 3:   # /2026/12/...
        return True
    if re.fullmatch(r"\d{4,}", ultimo) and len(segmenti) >= 2:      # /notizie/123456
        return True
    return False


def pulisci_query(query):
    """Toglie i parametri di tracciamento (utm_..., fbclid...) e tiene gli altri."""
    tenuti = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
              if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid", "ref")]
    return urlencode(tenuti)


def article_links(html, sito, pagina):
    """Link agli articoli nell'ordine in cui compaiono nella pagina."""
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    # Il Giornale dell'Arte risolve i link relativi rispetto alla home, come
    # ha sempre fatto; gli altri siti rispetto alla pagina letta.
    base_link = sito["base"] + "/" if not sito["generico"] else pagina
    for a in soup.find_all("a", href=True):
        href = urldefrag(urljoin(base_link, a["href"]))[0]
        parts = urlsplit(href)
        if parts.netloc not in sito["host"]:
            continue
        if sito["prefisso"]:
            ok = parts.path.startswith(sito["prefisso"])
        else:
            ok = sembra_articolo(parts.path)
        if not ok:
            continue
        if sito["generico"]:
            query = pulisci_query(parts.query)
            clean = sito["base"] + parts.path + ("?" + query if query else "")
        else:
            clean = sito["base"] + parts.path
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


# ---------------------------------------------------------------------------
# Lettura di un articolo

def parse_date(value):
    if not value:
        return None
    value = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def leggi_meta(soup, *names):
    for n in names:
        for attr in ("property", "name", "itemprop"):
            tag = soup.find("meta", attrs={attr: n})
            if tag and tag.get("content"):
                return tag["content"].strip()
    return None


def parse_article(html, suffisso_titolo):
    """Restituisce (titolo, estratto, data, og:type)."""
    soup = BeautifulSoup(html, "html.parser")

    title = leggi_meta(soup, "og:title", "twitter:title")
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()
    if suffisso_titolo is not None:
        title = suffisso_titolo.sub("", title or "").strip()
    else:
        title = (title or "").strip()
    desc = leggi_meta(soup, "og:description", "description", "twitter:description") or ""

    date = parse_date(leggi_meta(soup, "article:published_time", "datePublished", "date"))
    if not date:
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html)
        date = parse_date(m.group(1)) if m else None
    if not date:
        t = soup.find("time", attrs={"datetime": True})
        date = parse_date(t["datetime"]) if t else None
    return title, desc, date, (leggi_meta(soup, "og:type") or "").lower()


def build_xml(items, sito):
    now = format_datetime(datetime.now(timezone.utc))
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"><channel>',
        f"<title>{escape(sito['titolo'])}</title>",
        f"<link>{escape(sito['link'])}</link>",
        f"<description>{escape(sito['descrizione'])}</description>",
        "<language>it</language>",
        f"<lastBuildDate>{now}</lastBuildDate>",
    ]
    for it in items:
        parts.append(
            "<item>"
            f"<title>{escape(it['title'])}</title>"
            f"<link>{escape(it['url'])}</link>"
            f'<guid isPermaLink="true">{escape(it["url"])}</guid>'
            f"<pubDate>{format_datetime(it['sort'])}</pubDate>"
            f"<description>{escape(it['desc'])}</description>"
            "</item>"
        )
    parts.append("</channel></rss>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Siti da siti.txt

def leggi_siti_txt(path, host_riservati):
    """Ogni riga: indirizzo della pagina con gli ultimi articoli, facoltativamente
    seguito da " | /prefisso/" (la parte fissa degli indirizzi degli articoli).
    Le righe dello stesso sito finiscono nello stesso feed."""
    siti, avvisi = {}, []
    if not path.exists():
        return [], avvisi
    for n, riga in enumerate(path.read_text("utf-8").splitlines(), 1):
        riga = riga.strip()
        if not riga or riga.startswith("#"):
            continue
        url, _, prefisso = (p.strip() for p in riga.partition("|"))
        if not re.match(r"https?://", url):
            url = "https://" + url
        parts = urlsplit(url)
        host = parts.netloc.lower()
        if not host or "." not in host:
            avvisi.append(f"siti.txt riga {n}: indirizzo non valido, la salto: {riga}")
            continue
        if host in host_riservati:
            avvisi.append(f"siti.txt riga {n}: {host} è già gestito a parte, la salto")
            continue
        nudo = host[4:] if host.startswith("www.") else host
        nome = re.sub(r"[^a-z0-9]+", "-", nudo).strip("-")
        sito = siti.setdefault(nome, {
            "nome": nome,
            "generico": True,
            "base": f"{parts.scheme or 'https'}://{host}",
            "pagine": [],
            "host": [nudo, "www." + nudo],
            "prefisso": "",
            "suffisso_titolo": None,   # calcolato dal nome del sito (og:site_name)
            "titolo": f"{nudo} (feed personale)",
            "link": f"{parts.scheme or 'https'}://{host}/",
            "descrizione": f"Ultimi articoli di {nudo}",
            "feed": f"{nome}.xml",
            "stato": f"state-{nome}.json",
        })
        if url not in sito["pagine"]:
            sito["pagine"].append(url)
        if prefisso:
            sito["prefisso"] = prefisso if prefisso.startswith("/") else "/" + prefisso
    return list(siti.values()), avvisi


def personalizza_da_pagina(sito, html):
    """Per i siti di siti.txt: nome del sito, suffisso da togliere ai titoli e
    eventuale feed RSS già esistente, letti dalla pagina degli ultimi articoli."""
    soup = BeautifulSoup(html, "html.parser")
    nome = leggi_meta(soup, "og:site_name")
    if nome:
        sito["titolo"] = f"{nome} (feed personale)"
        sito["descrizione"] = f"Ultimi articoli di {nome}"
        sito["suffisso_titolo"] = re.compile(r"\s*[\|\-–—:]\s*" + re.escape(nome) + r"\s*$", re.I)
    for link in soup.find_all("link", attrs={"rel": True, "href": True}):
        rel = " ".join(link["rel"]) if isinstance(link["rel"], list) else link["rel"]
        tipo = (link.get("type") or "").lower()
        if "alternate" in rel.lower() and ("rss" in tipo or "atom" in tipo):
            return urljoin(sito["base"] + "/", link["href"])
    return None


# ---------------------------------------------------------------------------

def aggiorna_sito(sito, out, dry):
    """Aggiorna il feed di un sito. Restituisce un dizionario con l'esito."""
    esito = {"sito": sito, "ok": False, "nuovi": 0, "totale": 0, "rss": None, "errore": None}
    state_file = out / sito["stato"]
    state = json.loads(state_file.read_text("utf-8")) if state_file.exists() else {}

    print(f"\n=== {sito['nome']} ===")
    links = []
    for src in sito["pagine"]:
        try:
            html = get(src)
            if sito["generico"] and src == sito["pagine"][0]:
                esito["rss"] = personalizza_da_pagina(sito, html)
                if esito["rss"]:
                    print(f"Nota: questo sito ha già un feed suo: {esito['rss']}")
            for link in article_links(html, sito, src):
                if link not in links:
                    links.append(link)
        except Exception as e:  # una sorgente che fallisce non blocca l'altra
            print(f"! Impossibile leggere {src}: {e}", file=sys.stderr)
        time.sleep(DELAY)

    if not links:
        if sito["generico"] and not sito["prefisso"]:
            esito["errore"] = ("nessun link ad articoli riconosciuto. Il sito potrebbe bloccare l'accesso, "
                               "oppure va indicato in siti.txt il pezzo fisso degli indirizzi degli "
                               "articoli, dopo un | (es. `| /articolo/`).")
        else:
            esito["errore"] = (f"nessun link {sito['prefisso']} trovato. Sito cambiato o accesso bloccato.")
        print(f"ERRORE: {esito['errore']}", file=sys.stderr)
        return esito
    print(f"Link trovati: {len(links)}")

    now = datetime.now(timezone.utc)
    fetched = 0   # pagine scaricate (limite MAX_NEW)
    nuovi = 0     # articoli davvero aggiunti
    for idx, url in enumerate(links):
        if url in state or fetched >= MAX_NEW:
            continue
        try:
            title, desc, date, og_type = parse_article(get(url), sito["suffisso_titolo"])
        except Exception as e:
            print(f"! Salto {url}: {e}", file=sys.stderr)
            continue
        fetched += 1
        # data di primo avvistamento: l'ordine della pagina (0 = più recente) viene rispettato
        first_seen = now - timedelta(seconds=idx)
        if sito["generico"] and og_type and og_type not in TIPI_ARTICOLO and not date:
            # pagina che non è un articolo (categoria, sezione...): la ricordo per non riscaricarla
            state[url] = {"skip": True, "first_seen": first_seen.isoformat()}
            print(f"- non è un articolo ({og_type}): {url}")
            time.sleep(DELAY)
            continue
        nuovi += 1
        state[url] = {
            "title": title or url.rstrip("/").rsplit("/", 1)[-1].replace("-", " "),
            "desc": desc,
            "published": date.isoformat() if date else None,
            "first_seen": first_seen.isoformat(),
        }
        print(f"+ {state[url]['published'] or 'senza data'}  {state[url]['title']}")
        time.sleep(DELAY)

    items = []
    for url, v in state.items():
        if v.get("skip"):
            continue
        sort = parse_date(v["published"]) or parse_date(v["first_seen"])
        items.append({"url": url, "title": v["title"], "desc": v["desc"], "sort": sort})
    items.sort(key=lambda i: i["sort"], reverse=True)
    items = items[:MAX_ITEMS]
    keep = {i["url"] for i in items}
    link_attuali = set(links)
    state = {u: v for u, v in state.items()
             if u in keep or (v.get("skip") and u in link_attuali)}

    esito.update(ok=True, nuovi=nuovi, totale=len(items))
    print(f"Articoli nel feed: {len(items)} (nuovi in questa esecuzione: {nuovi})")
    if dry:
        return esito
    out.mkdir(parents=True, exist_ok=True)
    (out / sito["feed"]).write_text(build_xml(items, sito), "utf-8")
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    return esito


def indirizzo_pubblico(nome_file):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/{nome_file}"
    return f"docs/{nome_file}"


def scrivi_riepilogo(esiti, avvisi, dry):
    righe = ["## Feed aggiornati" + (" (prova, niente scritto)" if dry else ""), ""]
    for a in avvisi:
        righe.append(f"> ⚠️ {a}")
    if avvisi:
        righe.append("")
    for e in esiti:
        s = e["sito"]
        righe.append(f"### {s['titolo']}")
        righe.append(f"- Feed da incollare in Feeder: `{indirizzo_pubblico(s['feed'])}`")
        righe.append(f"- Pagine lette: " + ", ".join(s["pagine"]))
        if e["ok"]:
            righe.append(f"- Articoli nel feed: {e['totale']} (nuovi in questa esecuzione: {e['nuovi']})")
        else:
            righe.append(f"- ❌ **Errore:** {e['errore']}")
        if e["rss"]:
            righe.append(f"- ℹ️ Questo sito ha già un feed suo, che si può usare direttamente in Feeder: `{e['rss']}`")
        righe.append("")
    testo = "\n".join(righe)
    percorso = os.environ.get("GITHUB_STEP_SUMMARY")
    if percorso:
        with open(percorso, "a", encoding="utf-8") as f:
            f.write(testo + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="non scrive file")
    ap.add_argument("--out", default="docs")
    args = ap.parse_args()
    out = Path(args.out)

    extra, avvisi = leggi_siti_txt(Path(SITI_FILE), set(SITO_GIORNALE_ARTE["host"]))
    for a in avvisi:
        print(f"! {a}", file=sys.stderr)

    esiti = []
    for sito in [SITO_GIORNALE_ARTE] + extra:
        try:
            esiti.append(aggiorna_sito(sito, out, args.dry))
        except Exception as e:  # un sito che si rompe non blocca gli altri
            print(f"ERRORE inatteso con {sito['nome']}: {e!r}", file=sys.stderr)
            esiti.append({"sito": sito, "ok": False, "nuovi": 0, "totale": 0, "rss": None,
                          "errore": f"errore inatteso: {e!r}"})

    scrivi_riepilogo(esiti, avvisi, args.dry)
    for e in esiti:
        if not e["ok"] and e["sito"]["generico"]:
            # avviso visibile nella pagina dell'esecuzione, senza farla fallire:
            # un sito aggiunto che non funziona non deve far scattare un errore
            # (e una mail) ogni tre ore
            print(f"::warning::{e['sito']['nome']}: {e['errore']}")
    # L'esecuzione fallisce (croce rossa e mail di GitHub) se non funziona il
    # Giornale dell'Arte, come prima, oppure se non funziona nessun sito.
    giornale_ko = any(not e["ok"] and not e["sito"]["generico"] for e in esiti)
    if giornale_ko or not any(e["ok"] for e in esiti):
        sys.exit(1)


if __name__ == "__main__":
    main()
