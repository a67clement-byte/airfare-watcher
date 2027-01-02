import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests

BASE_DIR = Path(__file__).resolve().parent
OUT_FILE = BASE_DIR / "output" / "flight_matrix.json"
DB_FILE = BASE_DIR / "flights.db"

CORE_AIRLINES = [
    "Singapore Airlines",
    "Qatar Airways",
    "Emirates",
    "KLM",
    "Garuda Indonesia",
    "Malaysia Airlines",
    "Thai Airways",
    "Etihad Airways",
]

IATA_BY_AIRLINE = {
    "Singapore Airlines": "SQ",
    "Qatar Airways": "QR",
    "Emirates": "EK",
    "KLM": "KL",
    "Garuda Indonesia": "GA",
    "Malaysia Airlines": "MH",
    "Thai Airways": "TG",
    "Etihad Airways": "EY",
}

CHEAPEST_ROW = "Beste / Goedkoopste"

AIRLINE_ALIASES = {
    "singapore airlines": "Singapore Airlines",
    "sq": "Singapore Airlines",
    "qatar airways": "Qatar Airways",
    "qr": "Qatar Airways",
    "emirates": "Emirates",
    "ek": "Emirates",
    "klm": "KLM",
    "kl": "KLM",
    "garuda indonesia": "Garuda Indonesia",
    "ga": "Garuda Indonesia",
    "malaysia airlines": "Malaysia Airlines",
    "mh": "Malaysia Airlines",
    "thai": "Thai Airways",
    "thai airways": "Thai Airways",
    "tg": "Thai Airways",
    "etihad": "Etihad Airways",
    "etihad airways": "Etihad Airways",
    "ey": "Etihad Airways",
}


def init_db():
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS prices (
                checked_at TEXT,
                depart_date TEXT,
                duration INTEGER,
                airline TEXT,
                price INTEGER,
                currency TEXT
            )
        """)


def map_serpapi_stops(max_stops: int) -> int:
    """
    SerpApi google_flights 'stops' values:
    0 = any number of stops
    1 = nonstop only
    2 = 1 stop or fewer
    3 = 2 stops or fewer
    """
    if max_stops < 0:
        return 0
    return max_stops + 1


def query_google_flights(
    api_key: str,
    outbound: str,
    return_date: str,
    stops: int = 1,
    include_airlines: Optional[str] = None,
) -> dict:
    params = {
        "engine": "google_flights",
        "departure_id": "AMS",
        "arrival_id": "CGK",
        "outbound_date": outbound,
        "return_date": return_date,
        "adults": 2,
        "currency": "EUR",
        "hl": "nl",
        "gl": "nl",
        "stops": map_serpapi_stops(stops),
        "api_key": api_key,
    }
    if include_airlines:
        params["include_airlines"] = include_airlines

    r = requests.get("https://serpapi.com/search.json", params=params, timeout=30)
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        err_msg = str(data["error"])
        if "hasn't returned any results" in err_msg.lower():
            return {"best_flights": [], "other_flights": []}
        raise RuntimeError(f"SerpApi error: {err_msg}")
    return data


def normalize_airline(name: str) -> str:
    cleaned = (name or "").strip()
    return AIRLINE_ALIASES.get(cleaned.lower(), cleaned or "Onbekend")


def extract_option_carriers(opt: dict) -> list[str]:
    legs = opt.get("flights") or []
    found = []
    for leg in legs:
        for field in ("airline", "operating_carrier"):
            val = leg.get(field)
            if isinstance(val, str) and val.strip():
                norm = normalize_airline(val)
                if norm not in found:
                    found.append(norm)
    return found


def fill_fallback_from_db(
    matrix: dict,
    cell_sources: dict,
    durations: list[int],
    depart_date: str,
    db_path: Path,
) -> dict:
    fallbacks = {}
    if not db_path.exists():
        return fallbacks

    with sqlite3.connect(db_path) as conn:
        for carrier in CORE_AIRLINES:
            prices = matrix[carrier]
            for dur in durations:
                key = str(dur)
                if key in prices:
                    continue
                row = conn.execute(
                    """
                    SELECT price, checked_at
                    FROM prices
                    WHERE airline = ? AND duration = ? AND depart_date = ?
                    ORDER BY checked_at DESC
                    LIMIT 1
                    """,
                    (carrier, dur, depart_date),
                ).fetchone()
                if row:
                    prices[key] = row[0]
                    cell_sources[f"{carrier}:{key}"] = "db"
                    fallbacks[f"{carrier}:{key}"] = row[1]
    return fallbacks


def sort_airlines_by_price(airlines: list[str], matrix: dict) -> list[str]:
    def sort_key(carrier: str):
        vals = [p for p in matrix.get(carrier, {}).values() if isinstance(p, (int, float))]
        if not vals:
            return (1, float("inf"), float("inf"), carrier)
        return (0, min(vals), sum(vals) / len(vals), carrier)

    return sorted(airlines, key=sort_key)


def main():
    api_key = os.environ.get("SERPAPI_KEY", "")
    fill_missing_core = os.environ.get("SERPAPI_FILL_MISSING_CORE", "1") == "1"
    max_stops = int(os.environ.get("SERPAPI_MAX_STOPS", "1"))

    init_db()
    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    matrix = {a: {} for a in CORE_AIRLINES + [CHEAPEST_ROW]}
    cell_sources = {}
    cheapest_carriers = {}
    min_price = None

    depart_date = (datetime.now().date() + timedelta(days=1)).isoformat()
    durations = list(range(14, 22))  # 14 t/m 21 dagen

    try:
        if not api_key:
            raise RuntimeError("SERPAPI_KEY ontbreekt")

        rows = []
        query_errors = []

        def ingest_options(data: dict, dur: int, forced_carrier: Optional[str] = None):
            nonlocal min_price
            key = str(dur)
            flights = (data.get("best_flights") or []) + (data.get("other_flights") or [])

            for opt in flights:
                price = opt.get("price")
                legs = opt.get("flights") or []
                if not legs or not isinstance(price, (int, float)):
                    continue
                if (len(legs) - 1) > max_stops:
                    continue

                p = int(round(price))
                carriers = extract_option_carriers(opt)
                primary_carrier = forced_carrier or (carriers[0] if carriers else "Onbekend")

                if forced_carrier is None:
                    if key not in matrix[CHEAPEST_ROW] or p < matrix[CHEAPEST_ROW][key]:
                        matrix[CHEAPEST_ROW][key] = p
                        cheapest_carriers[key] = primary_carrier
                        cell_sources[f"{CHEAPEST_ROW}:{key}"] = "live"
                    if min_price is None or p < min_price:
                        min_price = p

                targets = (
                    [forced_carrier]
                    if forced_carrier
                    else [c for c in carriers if c in CORE_AIRLINES]
                )
                for carrier in targets:
                    if carrier not in CORE_AIRLINES:
                        continue
                    if key not in matrix[carrier] or p < matrix[carrier][key]:
                        matrix[carrier][key] = p
                    cell_sources[f"{carrier}:{key}"] = "live"
                    rows.append((now_iso, depart_date, dur, carrier, p, "EUR"))

        for dur in durations:
            ret_date = (datetime.now().date() + timedelta(days=1 + dur)).isoformat()
            try:
                data = query_google_flights(
                    api_key,
                    depart_date,
                    ret_date,
                    stops=max_stops,
                )
                ingest_options(data, dur)
            except Exception as exc:
                query_errors.append(f"{dur}d ({ret_date}): {exc}")
                continue

            if fill_missing_core:
                key = str(dur)
                missing = [
                    c for c in CORE_AIRLINES
                    if key not in matrix[c] and c in IATA_BY_AIRLINE
                ]
                for carrier in missing:
                    try:
                        sub = query_google_flights(
                            api_key,
                            depart_date,
                            ret_date,
                            stops=max_stops,
                            include_airlines=IATA_BY_AIRLINE[carrier],
                        )
                        ingest_options(sub, dur, forced_carrier=carrier)
                    except Exception as exc:
                        query_errors.append(f"{dur}d {carrier}: {exc}")

        if rows:
            with sqlite3.connect(DB_FILE) as conn:
                conn.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?)", rows)

        fallbacks = fill_fallback_from_db(matrix, cell_sources, durations, depart_date, DB_FILE)

        for carrier in CORE_AIRLINES:
            for dur in durations:
                key = str(dur)
                cell_sources.setdefault(f"{carrier}:{key}", "none")

        all_values = [
            p for a, prices in matrix.items() if a != CHEAPEST_ROW
            for p in prices.values() if isinstance(p, int)
        ]
        matrix_min = min(all_values) if all_values else None

        sorted_airlines = sort_airlines_by_price(CORE_AIRLINES, matrix)

        payload = {
            "status": "ok" if rows or cheapest_carriers else ("fallback" if fallbacks else "empty"),
            "updated_at": now_iso,
            "route": "AMS-CGK",
            "passengers": 2,
            "depart_date": depart_date,
            "durations": durations,
            "core_airlines": CORE_AIRLINES,
            "sorted_airlines": sorted_airlines,
            "cheapest_row": CHEAPEST_ROW,
            "cheapest_carriers": cheapest_carriers,
            "min_price": min_price,
            "matrix_min_price": matrix_min,
            "matrix": matrix,
            "cell_sources": cell_sources,
            "fallbacks": fallbacks,
            "query_errors": query_errors,
        }
    except Exception as exc:
        prev = json.loads(OUT_FILE.read_text()) if OUT_FILE.exists() else {"matrix": matrix}
        prev["status"] = "stale"
        prev["error"] = str(exc)
        payload = prev

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps(payload, indent=2))
    print(
        f"Klaar: depart={depart_date}, status={payload['status']}, "
        f"live_min={payload.get('min_price')}, fallbacks={len(payload.get('fallbacks', {}))}, "
        f"errors={len(payload.get('query_errors', []))}"
    )


if __name__ == "__main__":
    main()
