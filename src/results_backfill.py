from __future__ import annotations

import csv
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = Path(__file__).resolve().parents[1]
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)

# Primary historical source. This is the TJK e-Bayi JSON archive used by
# existing public TJK integrations; it is separate from the blocked web host.
EBAYI = "https://ebayi.tjk.org/s/d"
TJK = "https://www.tjk.org"
RESULTS_CITY = "/TR/YarisSever/Info/Sehir/GunlukYarisSonuclari"
RESULTS_DATA = "/TR/YarisSever/Info/Data/GunlukYarisSonuclari"

DOMESTIC = {
    1: "Adana", 2: "İzmir", 3: "İstanbul", 4: "Ankara", 5: "Bursa",
    6: "Elazığ", 7: "Diyarbakır", 8: "Şanlıurfa", 9: "Kocaeli", 10: "Antalya",
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AtYarisiAI/5.0)",
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
}

R = "gunluk-GunlukYarisSonuclari"
FIELDS = [
    "race_id", "race_date", "race_number", "track", "distance", "horse",
    "finish_position", "jockey", "trainer", "weight", "hp", "agf_score", "odds",
    "recent_form", "track_form", "distance_form", "jockey_form",
    "trainer_form", "weight_score", "model_probability", "history_count",
]


def text(node):
    return node.get_text(" ", strip=True) if node else ""


def num(value):
    try:
        return float(str(value).replace("%", "").replace(",", ".").strip())
    except (TypeError, ValueError):
        return 0.0


def pos(value):
    m = re.search(r"(?<!\d)(\d{1,2})(?!\d)", str(value or ""))
    return int(m.group()) if m else None

def int_value(value):
    """Parse race distances and IDs up to four digits without truncating 1200m."""
    m = re.search(r"\d{1,4}", str(value or ""))
    return int(m.group()) if m else None


def clean_key(value):
    value = str(value or "").strip().casefold()
    value = value.translate(str.maketrans({"ı":"i","ş":"s","ğ":"g","ü":"u","ö":"o","ç":"c"}))
    return re.sub(r"[^a-z0-9]", "", value)


def is_domestic_track(track: str) -> bool:
    key = clean_key(track)
    return any(token in key for token in (
        "adana", "ankara", "antalya", "bursa", "diyarbakir",
        "elazig", "istanbul", "izmir", "kocaeli", "sanliurfa",
    ))


def pick_exact(obj, aliases):
    """Pick only exact normalized keys; fuzzy matches are unsafe for horse/result fields."""
    if not isinstance(obj, dict):
        return None
    normalized = {clean_key(k): v for k, v in obj.items()}
    for alias in aliases:
        key = clean_key(alias)
        if key in normalized:
            return normalized[key]
    return None


def pick(obj, aliases):
    if not isinstance(obj, dict):
        return None
    normalized = {clean_key(k): v for k, v in obj.items()}
    exact = {clean_key(a) for a in aliases}
    for key, value in normalized.items():
        if key in exact:
            return value
    for key, value in normalized.items():
        if any(clean_key(a) in key for a in aliases):
            return value
    return None


def scalar(value):
    return value if isinstance(value, (str, int, float)) else None


def walk_records(node, context=None):
    context = context or {}
    if isinstance(node, dict):
        local = dict(context)
        for field, aliases in {
            "race_number": ["RACE", "KOSU", "KOSUNO", "RACENO", "RACE_NO"],
            "track": ["KEY", "YER", "AD", "HIPODROM", "HIPODROMENAME"],
            "distance": ["MESAFE", "DISTANCE", "UZUNLUK"],
        }.items():
            value = scalar(pick(node, aliases))
            if value not in (None, ""):
                if field != "track" or len(str(value)) <= 40:
                    local[field] = value
        yield node, local
        for value in node.values():
            yield from walk_records(value, local)
    elif isinstance(node, list):
        for value in node:
            yield from walk_records(value, context)


def parse_ebayi_full(payload, d: date, track: str) -> list[dict]:
    """Parse only well-formed Turkish result rows from the public e-Bayi JSON.

    The old fuzzy aliases could mistake purse/metadata fields for horse names,
    yielding records with distance=0 and a money amount as the horse. Those rows
    are rejected rather than entering the training archive.
    """
    if not is_domestic_track(track):
        return []

    out = []
    seen = set()
    horse_aliases = ["AD", "ATADI", "ATADI3", "AT_ADI", "HORSE_NAME", "HORSE"]
    finish_aliases = ["SONUC", "SONUCNO", "FINISHPOSITION", "FINISH_POSITION", "RESULT", "DERECE_SIRA"]

    for obj, context in walk_records(payload):
        horse_value = pick_exact(obj, horse_aliases)
        finish_value = pick_exact(obj, finish_aliases)
        if horse_value is None or finish_value is None:
            continue

        horse = str(horse_value).strip()
        finish_no = pos(finish_value)
        if (
            len(horse) < 2
            or not re.search(r"[A-Za-zÇĞİÖŞÜçğıöşü]", horse)
            or finish_no is None
            or finish_no < 1
            or finish_no > 30
        ):
            continue

        race_value = pick_exact(obj, ["KOSUNO", "RACENO", "RACE_NO", "RACE", "KOSU"])
        race_no = int_value(race_value or context.get("race_number"))
        distance_value = pick_exact(obj, ["MESAFE", "DISTANCE", "UZUNLUK"])
        distance = int_value(distance_value or context.get("distance")) or 0
        if race_no is None or distance < 1000:
            continue

        jockey = str(pick_exact(obj, ["JOKEY", "JOKEYADI", "JOCKEY", "JOKEYAD"]) or "").strip()
        trainer = str(pick_exact(obj, ["ANTRENOR", "ANTRENORADI", "TRAINER"]) or "").strip()
        weight = num(pick_exact(obj, ["KILO", "WEIGHT"]))
        hp = num(pick_exact(obj, ["HC", "HP", "HANDIKAPPUANI", "HANDIKAP"]))
        agf = num(pick_exact(obj, ["AGF", "AGF1", "AGF2", "AGFORAN", "AGF_ORAN"]))
        odds = num(pick_exact(obj, ["GNY", "GANYAN", "ODDS", "ORAN"]))

        key = (d.isoformat(), clean_key(track), race_no, clean_key(horse))
        if key in seen:
            continue
        seen.add(key)

        out.append({
            "race_id": f"{d.isoformat()}-{track}-{race_no}",
            "race_date": d.isoformat(),
            "race_number": race_no,
            "track": track,
            "distance": distance,
            "horse": horse,
            "finish_position": finish_no,
            "jockey": jockey,
            "trainer": trainer,
            "weight": weight,
            "hp": hp,
            "agf_score": min(agf, 100.0),
            "odds": odds,
        })

    return out


def sample_object_shapes(node, limit=5):
    """Return shallow key samples for diagnosing upstream schema changes."""
    found = []
    def visit(value):
        if len(found) >= limit:
            return
        if isinstance(value, dict):
            if value:
                found.append(sorted(str(k) for k in value.keys())[:40])
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(node)
    return found


def fetch_ebayi_day(d: date) -> list[dict]:
    ds = d.strftime("%Y%m%d")
    session = requests.Session()
    session.headers.update(HEADERS)

    index_url = f"{EBAYI}/sonuclar/{ds}/yarislar.json"
    response = session.get(index_url, timeout=(8, 25))
    response.raise_for_status()
    index = response.json()

    items = index.get("data", index) if isinstance(index, dict) else index
    print(f"[backfill] e-Bayi index {d}: type={type(index).__name__} top_keys={sorted(index.keys())[:30] if isinstance(index, dict) else 'n/a'} items={len(items) if isinstance(items, list) else 'not-list'} shapes={sample_object_shapes(index)}")
    if not isinstance(items, list):
        raise RuntimeError(f"e-Bayi index beklenmeyen JSON tipi: {type(items).__name__}")

    tracks = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = pick(item, ["KEY", "key", "KOD", "CODE"])
        name = pick(item, ["AD", "ad", "YER", "name"])
        if key is not None and is_domestic_track(str(name or key)):
            tracks.append((str(key), str(name or key)))

    if not tracks:
        raise RuntimeError("e-Bayi yarislar.json şehir listesi boş.")

    def fetch_track(item: tuple[str, str]) -> list[dict]:
        key, name = item
        worker = requests.Session()
        worker.headers.update(HEADERS)
        try:
            response = worker.get(
                f"{EBAYI}/sonuclar/{ds}/full/{key}.json",
                timeout=(8, 18),
            )
            response.raise_for_status()
            payload = response.json()
            parsed = parse_ebayi_full(payload, d, name)
            if parsed:
                print(f"[backfill] e-Bayi {d} {name}: {len(parsed)} rows")
            else:
                print(f"[backfill] e-Bayi schema mismatch {d} {name} key={key}: type={type(payload).__name__} top_keys={sorted(payload.keys())[:40] if isinstance(payload, dict) else 'n/a'} shapes={sample_object_shapes(payload)}")
            return parsed
        except Exception as exc:
            print(f"[backfill] e-Bayi {d} {name}: {exc}")
            return []

    # Independent track payloads are fetched with bounded concurrency.
    rows = []
    with ThreadPoolExecutor(max_workers=min(5, len(tracks))) as pool:
        futures = [pool.submit(fetch_track, item) for item in tracks]
        for future in as_completed(futures):
            rows.extend(future.result())

    return rows


def parse_tjk_html(html: str, d: date, track: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    panes = soup.select("div.races-panes > div") or soup.select("div.race-details")

    for pane in panes:
        detail = pane.select_one("div.race-details") or pane
        race_no = pos(text(detail.select_one("h3.race-no")))
        if race_no is None:
            continue
        config = text(detail.select_one("h3.race-config"))
        dm = re.search(r"(\d{3,4})\s*m", config)
        distance = int(dm.group(1)) if dm else 0
        table = pane.select_one("table.tablesorter")
        if table is None:
            continue

        for tr in table.select("tbody tr"):
            cell = tr.select_one(f"td.{R}-AtAdi3")
            finish = pos(text(tr.select_one(f"td.{R}-SONUCNO")))
            if cell is None or finish is None:
                continue
            horse = re.sub(r"^\s*\(?\d+\)?\s*", "", text(cell)).strip()
            if not horse:
                continue
            out.append({
                "race_id": f"{d.isoformat()}-{track}-{race_no}",
                "race_date": d.isoformat(),
                "race_number": race_no,
                "track": track,
                "distance": distance,
                "horse": horse,
                "finish_position": finish,
                "jockey": text(tr.select_one(f"td.{R}-JokeAdi")),
                "trainer": text(tr.select_one(f"td.{R}-AntronorAdi")),
                "weight": num(text(tr.select_one(f"td.{R}-Kilo"))),
                "hp": num(text(tr.select_one(f"td.{R}-Hc"))),
                "agf_score": min(num(text(tr.select_one(f"td.{R}-AGFORAN"))), 100.0),
                "odds": num(text(tr.select_one(f"td.{R}-Gny"))),
            })
    return out


def fetch_tjk_city(sid: int, name: str, d: date) -> list[dict]:
    ds = d.strftime("%d.%m.%Y")
    for era in ("yesterday", "past"):
        for endpoint in (RESULTS_CITY, RESULTS_DATA):
            try:
                response = requests.get(
                    f"{TJK}{endpoint}",
                    params={"Era": era, "SehirId": sid, "QueryParameter_Tarih": ds, "SehirAdi": name},
                    headers=HEADERS,
                    timeout=(5, 10),
                )
                response.raise_for_status()
                rows = parse_tjk_html(response.text, d, name)
                if rows:
                    print(f"[backfill] TJK success {d} {name} era={era} endpoint={endpoint}: {len(rows)} rows")
                    return rows
            except Exception as exc:
                # Keep trying the alternate endpoint even if this one errors.
                print(f"[backfill] TJK {d} {name} era={era} endpoint={endpoint}: {exc}")
    return []



def valid_historical_row(row: dict) -> bool:
    horse = str(row.get("horse") or "").strip()
    finish = pos(row.get("finish_position"))
    distance = num(row.get("distance"))
    return (
        is_domestic_track(str(row.get("track") or ""))
        and len(horse) >= 2
        and bool(re.search(r"[A-Za-zÇĞİÖŞÜçğıöşü]", horse))
        and finish is not None and 1 <= finish <= 30
        and distance >= 1000
    )


def load_existing(path: Path) -> dict[tuple[str, str], dict]:
    existing = {}
    if not path.exists():
        return existing
    with path.open("r", newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            existing[(row.get("race_id"), row.get("horse"))] = row
    return existing


def save_rows(path: Path, rows: dict[tuple[str, str], dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows.values())


def main():
    days = max(1, min(int(os.environ.get("BACKFILL_DAYS", "7")), 7))
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    dates = [start + timedelta(days=i) for i in range(days)]
    path = DATA / "historical_results.csv"

    # Purge previously archived malformed/non-Turkish rows before rebuilding.
    existing = {
        key: row for key, row in load_existing(path).items()
        if valid_historical_row(row)
    }

    for d in dates:
        rows = []
        try:
            rows = fetch_ebayi_day(d)
            print(f"[backfill] e-Bayi Turkish day {d}: {len(rows)} valid rows / "
                  f"{len({r['race_id'] for r in rows})} races")
        except Exception as exc:
            print(f"[backfill] e-Bayi failed {d}: {exc}")

        # e-Bayi can return partial cards. Supplement every Turkish track not
        # represented in the validated result set with the official TJK HTML feed.
        covered = [clean_key(r.get("track", "")) for r in rows]
        missing_tracks = [
            (sid, name) for sid, name in DOMESTIC.items()
            if not any(clean_key(name) in key or key in clean_key(name) for key in covered)
        ]
        if missing_tracks:
            print(f"[backfill] TJK fallback {d}: {', '.join(name for _, name in missing_tracks)}")
            with ThreadPoolExecutor(max_workers=5) as pool:
                futures = [
                    pool.submit(fetch_tjk_city, sid, name, d)
                    for sid, name in missing_tracks
                ]
                for future in as_completed(futures):
                    try:
                        rows.extend(future.result())
                    except Exception as exc:
                        print(f"[backfill] TJK task failed {d}: {exc}")

        # Final validation protects the archive from malformed source rows.
        rows = [row for row in rows if valid_historical_row(row)]
        for row in rows:
            key = (row["race_id"], row["horse"])
            existing[key] = row

        save_rows(path, existing)
        print(
            f"[backfill] checkpoint {d}: rows={len(existing)} "
            f"races={len({key[0] for key in existing})} "
            f"dates={len({r.get('race_date') for r in existing.values()})}"
        )

    print(
        f"[backfill] finished: rows={len(existing)} "
        f"races={len({key[0] for key in existing})} "
        f"dates={len({r.get('race_date') for r in existing.values()})}"
    )


if __name__ == "__main__":
    main()
