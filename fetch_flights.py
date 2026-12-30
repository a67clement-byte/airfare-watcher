import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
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


def query_google_flights(api_key: str, outbound: str, return_date: str) -> dict:
    params = {
        "engine": "google_flights",
        "departure_id": "AMS",
        "arrival_id": "CGK",
        "outbound_date": outbound,
        "return_date": return_date,
        "adults": 2,
        "currency": "EUR",
        "api_key": api_key,
    }
    r = requests.get("https://serpapi.com/search.json", params=params, timeout=30)
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise RuntimeError(f"SerpApi error: {data['error']}")
    return data


def fill_fallback_from_db(matrix: dict, cell_sources: dict, durations: list[int], db_path: Path) -> dict:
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
                    WHERE airline = ? AND duration = ?
                    ORDER BY checked_at DESC
                    LIMIT 1
                    """,
                    (carrier, dur),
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

        for dur in durations:
            ret_date = (datetime.now().date() + timedelta(days=1 + dur)).isoformat()
            try:
                data = query_google_flights(api_key, depart_date, ret_date)
            except Exception as exc:
                query_errors.append(f"{dur}d ({ret_date}): {exc}")
                continue

            flights = (data.get("best_flights") or []) + (data.get("other_flights") or [])
            key = str(dur)
            best_dur_price = None
            best_dur_carrier = None

            for opt in flights:
                price = opt.get("price")
                legs = opt.get("flights") or []
                if not legs or not isinstance(price, (int, float)):
                    continue
                if (len(legs) - 1) > 1:
                    continue

                raw_carrier = (legs[0].get("airline") or "").strip()
                carrier = AIRLINE_ALIASES.get(raw_carrier.lower(), raw_carrier or "Onbekend")
                p = int(round(price))

                if best_dur_price is None or p < best_dur_price:
                    best_dur_price = p
                    best_dur_carrier = carrier
                if min_price is None or p < min_price:
                    min_price = p

                if carrier in CORE_AIRLINES:
                    if key not in matrix[carrier] or p < matrix[carrier][key]:
                        matrix[carrier][key] = p
                    cell_sources[f"{carrier}:{key}"] = "live"
                    rows.append((now_iso, depart_date, dur, carrier, p, "EUR"))

            if best_dur_price is not None:
                matrix[CHEAPEST_ROW][key] = best_dur_price
                cell_sources[f"{CHEAPEST_ROW}:{key}"] = "live"
                cheapest_carriers[key] = best_dur_carrier

        if rows:
            with sqlite3.connect(DB_FILE) as conn:
                conn.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?)", rows)

        fallbacks = fill_fallback_from_db(matrix, cell_sources, durations, DB_FILE)

        for carrier in CORE_AIRLINES:
            for dur in durations:
                key = str(dur)
                cell_sources.setdefault(f"{carrier}:{key}", "none")

        all_values = [
            p for prices in matrix.values() for p in prices.values() if isinstance(p, int)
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
        f"live_min={payload.get('min_price')}, fallbacks={len(payload.get('fallbacks', {}))}"
    )


if __name__ == "__main__":
    main()
