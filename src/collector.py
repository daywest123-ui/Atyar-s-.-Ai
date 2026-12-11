from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from io import StringIO
from datetime import date, datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from history import enrich_horses

BASE = Path(__file__).resolve().parents[1]
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)


def _today_tr() -> date:
    """Return the Turkish local calendar date, independent of the UTC runner."""
    return datetime.now(ZoneInfo("Europe/Istanbul")).date()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AtYarisiAI/2.1)",
    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
}

TJK_BASE = "https://www.tjk.org"
TJK_PROGRAM_PAGE = "/TR/YarisSever/Info/Page/GunlukYarisProgrami"
TJK_PROGRAM_DATA = "/TR/YarisSever/Info/Data/GunlukYarisProgrami"
TJK_PROGRAM_CITY = "/TR/YarisSever/Info/Sehir/GunlukYarisProgrami"
DOMESTIC_SEHIR_IDS = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10}


def _number(value: str | None) -> float:
    if not value:
        return 0.0
    value = value.strip().replace("%", "")
    # TJK percentages/decimals may use Turkish commas.
    if "," in value:
        value = value.replace(".", "").replace(",", ".")
    else:
        # Keep ordinary decimals such as 12.5 intact.
        value = value.replace(" ", "")
    try:
        return float(value)
    except ValueError:
        return 0.0


def _form_score(form: str | None) -> float:
    if not form:
        return 0.0
    values = []
    for char in form:
        if char.isdigit():
            pos = int(char)
            values.append(10.0 if pos == 0 else max(0.0, 100.0 - (pos - 1) * 15.0))
    return round(sum(values) / len(values), 2) if values else 0.0


def _text(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


def _link_text(node) -> str:
    if not node:
        return ""
    link = node.select_one("a")
    return link.get_text(" ", strip=True) if link else _text(node)


def _safe_int(value: str | None) -> int | None:
    if not value:
        return None
    m = re.search(r"\d+", str(value))
    return int(m.group()) if m else None


def _parse_tjk_program(html: str, race_date: date) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    rows: list[dict] = []

    # Current TJK program markup uses race panes + tablesorter tables.
    panes = soup.select("div.races-panes > div")
    if not panes:
        panes = soup.select("div.race-details")

    for pane in panes:
        detail = pane.select_one("div.race-details") if pane.name != "div" or "race-details" not in (pane.get("class") or []) else pane
        if detail is None:
            detail = pane

        race_text = _text(detail.select_one("h3.race-no"))
        race_match = re.search(r"(\d+)\.\s*Koşu", race_text, re.I)
        race_no = int(race_match.group(1)) if race_match else _safe_int(race_text)
        if race_no is None:
            continue

        config = _text(detail.select_one("h3.race-config"))
        distance = _safe_int(config)

        table = pane.select_one("table.tablesorter") if hasattr(pane, "select_one") else None
        if table is None:
            continue

        for tr in table.select("tbody tr"):
            name_cell = tr.select_one("td.gunluk-GunlukYarisProgrami-AtAdi")
            if not name_cell:
                continue
            name_link = name_cell.select_one("a")
            horse = name_link.get_text(" ", strip=True) if name_link else _text(name_cell)
            horse = re.sub(r"\(\d+\)", "", horse).strip()
            if not horse:
                continue

            # Scratched horses are kept in the source but excluded from modelling.
            scratched = "Koşmaz" in str(name_cell) or "Kosmaz" in str(name_cell)

            age = _text(tr.select_one("td.gunluk-GunlukYarisProgrami-Yas"))
            weight = _number(_text(tr.select_one("td.gunluk-GunlukYarisProgrami-Kilo")))
            agf_text = _text(tr.select_one("td.gunluk-GunlukYarisProgrami-AGFORAN"))
            agf = _number(agf_text)

            rows.append({
                "horse": horse,
                "race": f"{race_no}",
                "race_number": race_no,
                "date": race_date.isoformat(),
                "start": _text(tr.select_one("td.gunluk-GunlukYarisProgrami-SiraId")),
                "jockey": _link_text(tr.select_one("td.gunluk-GunlukYarisProgrami-JokeAdi")),
                "trainer": _link_text(tr.select_one("td.gunluk-GunlukYarisProgrami-AntronorAdi")),
                "form": _text(tr.select_one("td.gunluk-GunlukYarisProgrami-Son6Yaris")),
                "weight": weight,
                "agf_score": min(agf, 100.0),
                "recent_form": _form_score(_text(tr.select_one("td.gunluk-GunlukYarisProgrami-Son6Yaris"))),
                "track_form": None,
                "distance_form": None,
                "jockey_form": None,
                "trainer_form": None,
                "weight_score": round(max(0.0, min(100.0, 100.0 - abs(weight - 60.0) * 4)), 2) if weight > 0 else None,
                "distance": distance,
                "scratched": scratched,
            })
    return rows


def _extract_index_entries(payload) -> list[dict]:
    """Normalize the public TJK e-Bayi program index into track entries."""
    if isinstance(payload, dict):
        for key in ("yarislar", "Yarislar", "data", "Data", "items", "Items"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
        # Some responses are keyed by track.
        if all(isinstance(v, dict) for v in payload.values() if v is not None):
            return [v for v in payload.values() if isinstance(v, dict)]
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    return []


def _parse_ebayi_full(payload, race_date: date, fallback_track: str = "") -> list[dict]:
    """Parse TJK's public e-Bayi full-program JSON.

    This feed exposes the pre-race fields we need (AGF, HP, weight, jockey,
    trainer, recent form, equipment, age, track and distance) in a stable JSON
    structure and is preferred over scraping rendered HTML.
    """
    if not isinstance(payload, dict):
        return []
    races = payload.get("kosular") or payload.get("Kosular") or []
    if not isinstance(races, list):
        return []

    rows: list[dict] = []
    for race in races:
        if not isinstance(race, dict):
            continue
        race_no = _safe_int(race.get("RACENO") or race.get("race_no") or race.get("NO"))
        distance = _safe_int(race.get("MESAFE") or race.get("distance")) or 0
        surface = str(race.get("PISTADI_TR") or race.get("PIST") or "").strip()
        start_time = str(race.get("SAAT") or "").strip()
        code = str(race.get("KOD") or "").strip()
        horses = race.get("atlar") or race.get("Atlar") or []
        if race_no is None or not isinstance(horses, list):
            continue

        for horse in horses:
            if not isinstance(horse, dict):
                continue
            name = str(horse.get("AD") or horse.get("ad") or "").strip()
            if not name:
                continue
            status = str(horse.get("START") or "").strip().lower()
            scratched = status in {"-", "0", "koşmaz", "kosmaz"}
            form = str(horse.get("SON6") or horse.get("SON20") or "").strip()
            agf = _number(horse.get("AGF1") or horse.get("AGF") or horse.get("agf_score"))
            hp = _number(horse.get("HANDIKAP") or horse.get("HP") or horse.get("H") )
            weight = _number(horse.get("KILO") or horse.get("weight"))
            start = _safe_int(horse.get("NO") or horse.get("START"))

            rows.append({
                "horse": name,
                "race": str(race_no),
                "race_number": race_no,
                "race_id": f"{race_date.isoformat()}-{fallback_track}-{race_no}",
                "date": race_date.isoformat(),
                "start": start or "",
                "gate": start or "",
                "start_time": start_time,
                "race_code": code,
                "jockey": str(horse.get("JOKEYADI") or horse.get("JOKEY") or "").strip(),
                "trainer": str(horse.get("ANTRENORADI") or horse.get("ANTRENOR") or "").strip(),
                "owner": str(horse.get("SAHIPADI") or "").strip(),
                "age": str(horse.get("YAS") or "").strip(),
                "form": form,
                "son20": str(horse.get("SON20") or "").strip(),
                "equipment": str(horse.get("TAKI") or "").strip(),
                "weight": weight,
                "hp": hp,
                "handicap": hp,
                "agf_score": min(agf, 100.0),
                "agf_rank": _safe_int(horse.get("AGFSIRA1")),
                "recent_form": _form_score(form),
                "track_form": None,
                "distance_form": None,
                "jockey_form": None,
                "trainer_form": None,
                "weight_score": round(max(0.0, min(100.0, 100.0 - abs(weight - 60.0) * 4)), 2) if weight > 0 else None,
                "distance": distance,
                "surface": surface,
                "track": fallback_track,
                "scratched": scratched,
            })
    return rows


def collect_tjk_ebayi() -> list[dict]:
    """Collect today's domestic program from TJK's public e-Bayi JSON feed."""
    target_date = _today_tr()
    base = "https://ebayi.tjk.org/s/d"
    session = requests.Session()
    session.headers.update(HEADERS)

    index = None
    errors = []
    for date_token in (target_date.isoformat(), target_date.strftime("%d-%m-%Y"), target_date.strftime("%Y%m%d")):
        try:
            r = session.get(f"{base}/program/{date_token}/yarislar.json", timeout=30)
            r.raise_for_status()
            candidate = r.json()
            if _extract_index_entries(candidate):
                index = candidate
                break
        except Exception as exc:
            errors.append(f"{date_token}: {exc}")

    if index is None:
        raise RuntimeError("TJK e-Bayi program index alınamadı: " + "; ".join(errors[-2:]))

    entries = _extract_index_entries(index)
    all_rows: list[dict] = []
    seen_tracks: set[str] = set()
    for entry in entries:
        key = str(entry.get("KEY") or entry.get("key") or "").strip()
        track = str(entry.get("AD") or entry.get("ad") or entry.get("YER") or entry.get("yer") or "").strip()
        if not key or not track or track.lower() in seen_tracks:
            continue
        seen_tracks.add(track.lower())
        # Do not use foreign/international cards for the domestic sixli engine.
        if track.lower() not in {"adana", "ankara", "antalya", "bursa", "diyarbakir", "diyarbakır", "elazig", "elazığ", "istanbul", "izmir", "kocaeli", "sanliurfa", "şanlıurfa"}:
            continue
        try:
            r = session.get(f"{base}/program/{target_date.isoformat()}/full/{key}.json", timeout=30)
            r.raise_for_status()
            rows = _parse_ebayi_full(r.json(), target_date, track)
            all_rows.extend(rows)
        except Exception as exc:
            errors.append(f"{track}/{key}: {exc}")

    if not all_rows:
        raise RuntimeError("TJK e-Bayi full program 0 at döndürdü: " + "; ".join(errors[-3:]))
    return [r for r in all_rows if not r.get("scratched")]


def collect_tjk() -> list[dict]:
    """Collect today's domestic TJK program through the public TJK AJAX pages."""
    target_date = _today_tr()
    date_str = target_date.strftime("%d.%m.%Y")

    session = requests.Session()
    session.headers.update(HEADERS)

    main_url = f"{TJK_BASE}{TJK_PROGRAM_DATA}"
    response = session.get(
        main_url,
        params={"QueryParameter_Tarih": date_str, "Era": "today"},
        timeout=30,
    )
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    tabs = soup.select("ul.gunluk-tabs li a")
    if not tabs:
        raise RuntimeError(
            "TJK program sayfası açıldı ancak şehir sekmeleri bulunamadı; "
            "TJK HTML yapısı değişmiş olabilir."
        )

    tracks = []
    for tab in tabs:
        try:
            raw_id = tab.get("data-sehir-id") or tab.get("href") or ""
            sid = int(raw_id.split("SehirId=")[1].split("&")[0]) if "SehirId=" in raw_id else -1
        except (TypeError, ValueError):
            continue
        if sid not in DOMESTIC_SEHIR_IDS:
            continue
        name = re.sub(r"\s*\(\d+\.\s*Y\.G\.\)\s*$", "", _text(tab)).strip()
        tracks.append((sid, name))

    all_rows: list[dict] = []
    for sid, track_name in tracks:
        r = session.get(
            f"{TJK_BASE}{TJK_PROGRAM_CITY}",
            params={
                "SehirId": str(sid),
                "QueryParameter_Tarih": date_str,
                "SehirAdi": track_name,
                "Era": "today",
            },
            timeout=30,
        )
        r.raise_for_status()
        city_rows = _parse_tjk_program(r.text, target_date)
        for row in city_rows:
            row["track"] = track_name
        all_rows.extend(city_rows)

    if not all_rows:
        raise RuntimeError(
            "TJK bağlantısı başarılı fakat bugünün programından 0 at ayrıştırıldı."
        )

    # Never feed scratched horses into the prediction model.
    return [r for r in all_rows if not r.get("scratched")]



def _parse_current_tjk_pdf_text(text: str, race_date: date, track: str) -> list[dict]:
    """Parse the current TJK PDF's table-like horse rows.

    The current official PDF no longer matches the old one-line regex. It uses
    rows beginning with start number (gate), then horse/equipment/age/weight,
    jockey, owner and performance columns. Parse the stable identity fields
    first and retain the original row text for diagnostics.
    """
    normalized = re.sub(r"[ \t]+", " ", text.replace("\u00a0", " "))
    row_pattern = re.compile(
        r"(?P<no>\d{1,2})\((?P<gate>\d{1,2})\)\s+"
        r"(?P<pre>.*?)\s+(?P<age>\d{1,2}[yY])\s+"
        r"(?P<weight>\d{1,2}(?:[.,]\d)?)\s+"
        r"(?P<jockey>[A-ZÇĞİÖŞÜ][A-ZÇĞİÖŞÜİ.]+)\s+"
        r"(?P<tail>.*?)(?=(?:\s+\d{1,2}\(\d{1,2}\)\s+)|$)",
        re.S,
    )
    equipment = {"KG", "DB", "SKG", "SK", "K", "GKR", "YP", "G", "Ç"}
    rows: list[dict] = []

    for match in row_pattern.finditer(normalized):
        no = match.group("no")
        gate = match.group("gate")
        pre_tokens = match.group("pre").strip().split()
        while pre_tokens and pre_tokens[-1].upper() in equipment:
            pre_tokens.pop()
        horse = " ".join(pre_tokens).strip(" -*")
        if not horse or len(horse) < 2:
            continue

        tail = re.sub(r"\s+", " ", match.group("tail")).strip()
        form_match = re.search(r"(?:^|\s)([0-9][0-9-]{2,7})\s*$", tail)
        form = form_match.group(1) if form_match else ""
        owner_part = tail[:form_match.start()].strip() if form_match else tail
        owner_part = re.sub(r"(?:\s+\d{1,4}){1,4}\s*$", "", owner_part).strip()
        owner_part = re.sub(r"\s+", " ", owner_part)

        prefix = normalized[:match.start()]
        race_matches = list(re.finditer(r"(\d{1,2})\.\s*Koşu", prefix, re.I))
        race_no = int(race_matches[-1].group(1)) if race_matches else 0
        distance_matches = list(re.finditer(r"(\d{3,4})\s*m\.", prefix, re.I))
        distance = int(distance_matches[-1].group(1)) if distance_matches else 0
        weight = _number(match.group("weight")) or 0.0

        rows.append({
            "horse": horse,
            "race": str(race_no) if race_no else "",
            "race_number": race_no or None,
            "date": race_date.isoformat(),
            "start": no,
            "gate": gate,
            "track": track,
            "jockey": match.group("jockey").strip(),
            "trainer": "",
            "owner": owner_part,
            "age": match.group("age").lower(),
            "form": form,
            "weight": weight,
            "agf_score": 0.0,
            "recent_form": _form_score(form),
            "track_form": None,
            "distance_form": None,
            "jockey_form": None,
            "trainer_form": None,
            "weight_score": round(max(0.0, min(100.0, 100.0 - abs(weight - 60.0) * 4)), 2) if weight > 0 else None,
            "distance": distance,
            "scratched": False,
        })

    # Reject accidental matches from headers, prize tables or betting text.
    return [
        row for row in rows
        if row["race_number"] and row["horse"]
        and row["jockey"] and row["weight"] > 0
    ]


def collect_tjk_pdf() -> list[dict]:
    """Fallback: collect the official track-specific TJK daily PDFs."""
    target_date = _today_tr()
    day = target_date.isoformat()
    tracks = (
        "Adana", "Ankara", "Antalya", "Bursa", "Diyarbakir",
        "Elazig", "Istanbul", "Izmir", "Kocaeli", "Sanliurfa",
    )
    all_rows: list[dict] = []
    errors: list[str] = []

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def fetch_track(track: str) -> tuple[str, list[dict], str]:
        url = (
            f"https://medya-cdn.tjk.org/raporftp/TJKPDF/{target_date:%Y}/"
            f"{day}/PDFOzet/GunlukYarisProgrami/"
            f"{target_date:%d.%m.%Y}-{track}-GunlukYarisProgrami-TR.pdf"
        )
        try:
            response = requests.get(url, headers=HEADERS, timeout=(8, 18))
            if response.status_code == 404:
                return track, [], ""
            response.raise_for_status()
            if not response.content.startswith(b"%PDF"):
                raise RuntimeError("CDN response is not a PDF")
            from pypdf import PdfReader
            with tempfile.TemporaryDirectory() as tmp:
                pdf_path = Path(tmp) / f"{track}.pdf"
                pdf_path.write_bytes(response.content)
                reader = PdfReader(str(pdf_path))
                pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
                page_count = len(reader.pages)

            parsed = _parse_current_tjk_pdf_text(pdf_text, target_date, track)
            if not parsed:
                return track, [], "PDF downloaded but current table rows were not recognized"
            return track, parsed, f"{len(parsed)} horses | {page_count} pages"
        except Exception as exc:
            return track, [], str(exc)

    # Parallel requests keep the fallback bounded even when one CDN endpoint stalls.
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(fetch_track, track) for track in tracks]
        for future in as_completed(futures):
            track, parsed, error = future.result()
            if parsed:
                all_rows.extend(parsed)
                print(f"TJK PDF parsed: {track} | {error}")
            elif error:
                errors.append(f"{track}: {error}")

    if not all_rows:
        raise RuntimeError(
            "TJK resmi günlük PDF'leri indirildi/denendi fakat geçerli at satırı çıkarılamadı. "
            + "; ".join(errors[-5:])
        )

    # A horse can appear only once per track/race/start combination.
    unique: dict[tuple[str, str, str, str], dict] = {}
    for row in all_rows:
        key = (row["date"], row["track"], str(row["race_number"]), str(row["start"]))
        unique[key] = row
    return [row for row in unique.values() if not row.get("scratched")]

def collect_public_html_fallback() -> list[dict]:
    """Robust HTML fallback using the site's rendered table structure, not pandas column inference."""
    target_date = _today_tr()
    month_names = {
        1: "ocak", 2: "subat", 3: "mart", 4: "nisan", 5: "mayis", 6: "haziran",
        7: "temmuz", 8: "agustos", 9: "eylul", 10: "ekim", 11: "kasim", 12: "aralik",
    }
    weekdays = ["pazartesi", "sali", "carsamba", "persembe", "cuma", "cumartesi", "pazar"]
    slug = f"{target_date.day}-{month_names[target_date.month]}-{target_date.year}-{weekdays[target_date.weekday()]}"
    urls = [
        f"https://www.agftablosu.com/at-yarisi/karma/{slug}",
        f"https://www.agftablosu.com/at-yarisi/karma/{target_date:%d-%m-%Y}",
        f"https://www.agftablosu.com/at-yarisi/karma/{target_date:%d-%B-%Y}-{weekdays[target_date.weekday()]}",
    ]

    def norm(value: str) -> str:
        value = value.strip().lower()
        value = value.replace("ı", "i").replace("ş", "s").replace("ğ", "g")
        value = value.replace("ü", "u").replace("ö", "o").replace("ç", "c")
        value = re.sub(r"[^a-z0-9]+", " ", value)
        return re.sub(r"\s+", " ", value).strip()

    last_error = None
    for page_url in urls:
        try:
            response = requests.get(page_url, headers=HEADERS, timeout=(15, 30))
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            rows: list[dict] = []
            race_numbers: set[int] = set()

            for table in soup.find_all("table"):
                trs = table.find_all("tr")
                if len(trs) < 2:
                    continue

                header_cells = trs[0].find_all(["th", "td"])
                headers = [norm(cell.get_text(" ", strip=True)) for cell in header_cells]
                header_map = {h: i for i, h in enumerate(headers) if h}

                def find_col(*names):
                    wanted = {norm(x) for x in names}
                    for h, i in header_map.items():
                        if h in wanted:
                            return i
                    for h, i in header_map.items():
                        if any(x in h for x in wanted):
                            return i
                    return None

                i_horse = find_col("at ismi", "at")
                i_weight = find_col("kilo", "kg")
                i_jockey = find_col("jokey")
                i_start = find_col("st", "start")
                i_form = find_col("son 6 y", "son 6")
                i_hp = find_col("hk", "h k", "handikap")

                if i_horse is None or i_weight is None or i_jockey is None or i_start is None or i_form is None:
                    continue

                heading = table.find_previous(["h1", "h2", "h3", "h4", "h5", "h6"])
                heading_text = heading.get_text(" ", strip=True) if heading else ""
                race_match = re.search(r"(\d+)\s*\.\s*Koşu", heading_text, re.I)
                if not race_match:
                    # Also search nearby parent text for headings such as "Karma 1. Koşu".
                    parent_text = table.parent.get_text(" ", strip=True) if table.parent else ""
                    race_match = re.search(r"(\d+)\s*\.\s*Koşu", parent_text, re.I)
                if not race_match:
                    continue
                race_no = int(race_match.group(1))
                race_numbers.add(race_no)

                for tr in trs[1:]:
                    cells = [cell.get_text(" ", strip=True) for cell in tr.find_all(["td", "th"])]
                    if len(cells) <= max(i_horse, i_weight, i_jockey, i_start, i_form):
                        continue

                    horse = cells[i_horse].strip()
                    if not horse or norm(horse) in {"at ismi", "at"}:
                        continue
                    if horse.lower() == "nan":
                        continue

                    form = cells[i_form].strip()
                    start = _safe_int(cells[i_start])
                    weight = _number(cells[i_weight])
                    jockey = cells[i_jockey].strip()
                    hp = _number(cells[i_hp]) if i_hp is not None and i_hp < len(cells) else 0.0

                    rows.append({
                        "horse": horse,
                        "race": str(race_no),
                        "race_number": race_no,
                        "date": target_date.isoformat(),
                        "start": start or "",
                        "gate": start or "",
                        "track": "Karma",
                        "jockey": jockey,
                        "trainer": "",
                        "owner": "",
                        "form": form,
                        "weight": weight,
                        "agf_score": 0.0,
                        "recent_form": _form_score(form),
                        "track_form": None,
                        "distance_form": None,
                        "jockey_form": None,
                        "trainer_form": None,
                        "weight_score": round(max(0.0, min(100.0, 100.0 - abs(weight - 60.0) * 4)), 2) if weight > 0 else None,
                        "distance": 0,
                        "hp": hp,
                        "kgs": 0.0,
                        "s20": 0.0,
                        "scratched": False,
                    })

            if rows and len(race_numbers) >= 6:
                print(f"Public HTML parsed: {len(rows)} horses / {len(race_numbers)} races")
                return rows
            last_error = RuntimeError(
                f"HTML sayfası açıldı ancak yeterli yarış tablosu bulunamadı "
                f"(atlar={len(rows)}, yarışlar={sorted(race_numbers)})"
            )
        except Exception as exc:
            last_error = exc

    raise RuntimeError(f"Public HTML fallback başarısız: {last_error}")

def collect_nalsesleri() -> list[dict]:
    """Legacy fallback source retained for resilience."""
    url = os.getenv("NALSESLERI_PROGRAM_URL", "https://nalsesleri.com/program")
    response = requests.get(url, headers=HEADERS, timeout=30)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    rows: list[dict] = []

    for table in soup.find_all("table"):
        headers = [th.get_text(" ", strip=True).upper() for th in table.find_all("th")]
        if not headers or "AT" not in headers:
            continue
        for tr in table.find_all("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(cells) != len(headers):
                continue
            raw = dict(zip(headers, cells))
            horse = raw.get("AT", "").strip()
            if not horse:
                continue
            rows.append({
                "horse": horse,
                "race": raw.get("YARIŞ", raw.get("KOŞU", raw.get("KOSU", ""))),
                "start": raw.get("START", raw.get("NO", "")),
                "jockey": raw.get("JOKEY", ""),
                "trainer": raw.get("ANTRENÖR", raw.get("ANTRENOR", "")),
                "form": raw.get("SON 6", ""),
                "weight": _number(raw.get("KG")),
                "agf_score": min(_number(raw.get("AGF %")), 100.0),
                "recent_form": _form_score(raw.get("SON 6", "")),
                "track_form": None,
                "distance_form": None,
                "jockey_form": None,
                "trainer_form": None,
                "weight_score": round(max(0.0, min(100.0, 100.0 - abs(weight - 60.0) * 4)), 2) if weight > 0 else None,
            })
    return rows


def collect() -> list[dict]:
    errors: list[str] = []

    # TJK e-Bayi JSON is the preferred source because it exposes structured
    # pre-race AGF/HP/jockey/trainer/form/weight/surface/distance fields.
    try:
        rows = collect_tjk_ebayi()
        source = "TJK e-Bayi JSON"
    except Exception as exc:
        errors.append(f"TJK e-Bayi: {exc}")
        rows = []
        source = ""

    # Rendered TJK AJAX page remains the first fallback.
    if not rows:
        try:
            rows = collect_tjk()
            source = "TJK AJAX"
        except Exception as exc:
            errors.append(f"TJK AJAX: {exc}")
            rows = []
            source = ""

    if not rows:
        try:
            rows = collect_tjk_pdf()
            source = "TJK PDF CDN fallback"
        except Exception as exc:
            errors.append(f"TJK PDF: {exc}")

    if not rows:
        try:
            rows = collect_public_html_fallback()
            source = "Public HTML fallback"
        except Exception as exc:
            errors.append(f"Public HTML: {exc}")

    if not rows:
        try:
            rows = collect_nalsesleri()
            source = "Nal Sesleri fallback"
        except Exception as exc:
            errors.append(f"Nal Sesleri: {exc}")

    if not rows:
        raise RuntimeError(
            "Hiçbir veri kaynağından yarış programı alınamadı.\n"
            + "\n".join(errors)
        )

    enriched = enrich_horses(rows)
    if not enriched:
        raise RuntimeError(f"{source} veri verdi fakat enrichment sonrası 0 at kaldı.")

    print(f"Data source: {source}")
    return enriched


def main() -> None:
    rows = collect()
    payload = {
        "date": _today_tr().isoformat(),
        "count": len(rows),
        "source": "TJK e-Bayi JSON / TJK AJAX / PDF / HTML fallback",
        "horses": rows,
    }
    (DATA / "horses.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (DATA / "raw_program.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Collected and enriched {len(rows)} horses")


if __name__ == "__main__":
    main()
