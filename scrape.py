#!/usr/bin/env python3
"""La Línea relay scraper.

Fetches the same three official sources the La Línea app fetches directly
(CBP border wait feed, Caltrans QuickMap southbound table, Open-Meteo
weather), parses them into the app's relay JSON shape, and writes data.json.
A GitHub Actions schedule runs this every ~20 minutes and commits the result;
the app reads the published file because the feeds refuse the app host's
direct requests.

Stdlib only. Any source that fails is omitted from the output; the app's
validators drop bad sections individually and fall back to its other routes.
Exits non-zero only if every source failed (keeps the previous data.json).
"""

import json
import re
import sys
import time
import urllib.request
from html.parser import HTMLParser

CBP_URL = "https://bwt.cbp.gov/api/bwtnew"
SOUTH_URL = "https://quickmap.dot.ca.gov/data/border_wait.html"
WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude=32.53507,32.57304"
    "&longitude=-117.04097,-116.62498"
    "&current=temperature_2m,weather_code&temperature_unit=fahrenheit"
    "&timezone=America%2FLos_Angeles"
)
WEATHER_KEYS = ["tijuana", "tecate"]
PORTS = ["250401", "250407", "250601", "250501"]  # San Ysidro, PedWest, Otay Mesa, Tecate
UA = {"User-Agent": "Mozilla/5.0 (compatible; LaLineaRelay/1.0)"}


def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", "replace")


def to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def lane(raw):
    if not isinstance(raw, dict):
        return {"status": "N/A", "delayMinutes": None, "lanesOpen": None, "updateTime": ""}
    return {
        "status": raw.get("operational_status") or "",
        "delayMinutes": to_int(raw.get("delay_minutes")),
        "lanesOpen": to_int(raw.get("lanes_open")),
        "updateTime": raw.get("update_time") or "",
    }


def lane_group(mapping):
    """Return the lane dict, or None when every lane in the group is N/A."""
    if all((v or {}).get("status") == "N/A" for v in mapping.values()):
        return None
    return mapping


def parse_cbp(body):
    ports = {p["port_number"]: p for p in json.loads(body)}
    crossings = []
    for number in PORTS:
        p = ports[number]
        pv = p.get("passenger_vehicle_lanes") or {}
        ped = p.get("pedestrian_lanes") or {}
        vehicle = lane_group({
            "standard": lane(pv.get("standard_lanes")),
            "sentri": lane(pv.get("NEXUS_SENTRI_lanes")),
            "ready": lane(pv.get("ready_lanes")),
        })
        pedestrian = lane_group({
            "standard": lane(ped.get("standard_lanes")),
            "ready": lane(ped.get("ready_lanes")),
        })
        crossings.append({
            "portNumber": p.get("port_number") or "",
            "portName": p.get("port_name") or "",
            "crossingName": p.get("crossing_name") or "",
            "hours": p.get("hours") or "",
            "portStatus": p.get("port_status") or "",
            "constructionNotice": p.get("construction_notice") or "",
            "cbpDate": p.get("date") or "",
            "cbpTime": p.get("time") or "",
            "lanes": {"vehicle": vehicle, "pedestrian": pedestrian},
        })
    return crossings


class TableParser(HTMLParser):
    """Collects table rows (cell texts) and the borderUpdate div text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.update_text = ""
        self._row = None
        self._cell = None
        self._in_update = False

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "div" and "borderUpdate" in (attr.get("class") or ""):
            self._in_update = True

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._in_update:
            self.update_text += data

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None
        elif tag == "div":
            self._in_update = False


def wait_cell(text):
    text = (text or "").strip()
    if text.lower() == "no wait":
        return {"minutes": 0, "text": text}
    m = re.search(r"\d+", text)
    return {"minutes": int(m.group()) if m else None, "text": text}


def parse_southbound(body):
    parser = TableParser()
    parser.feed(body)
    time_labels = [c for c in parser.rows[2] if re.search(r"\d", c)] if len(parser.rows) > 2 else []
    routes = []
    port = ""
    for row in parser.rows:
        cells = row
        if cells and cells[0] in ("San Ysidro", "Otay Mesa"):
            port = cells[0]
            cells = cells[1:]
        if len(cells) >= 4 and port:
            routes.append({
                "port": port,
                "route": cells[0],
                "current": wait_cell(cells[1]),
                "expected": [wait_cell(cells[2]), wait_cell(cells[3])],
            })
    m = re.search(r"Last updated\s*(.+)$", " ".join(parser.update_text.split()))
    updated = ("Last updated " + m.group(1)) if m else ""
    return {"updatedLabel": updated, "columns": time_labels[:3], "routes": routes}


def parse_weather(body):
    data = json.loads(body)
    if isinstance(data, dict):
        data = [data]
    out = []
    for key, loc in zip(WEATHER_KEYS, data):
        cur = loc.get("current") or {}
        out.append({
            "key": key,
            "observedAt": cur.get("time") or "",
            "tempF": float(cur.get("temperature_2m")),
            "weatherCode": int(cur.get("weather_code")),
        })
    return out


def main():
    relay = {"fetchedAt": int(time.time() * 1000)}
    ok = 0
    for name, url, parse in (
        ("crossings", CBP_URL, parse_cbp),
        ("southbound", SOUTH_URL, parse_southbound),
        ("weather", WEATHER_URL, parse_weather),
    ):
        try:
            relay[name] = parse(fetch(url))
            ok += 1
            print(f"{name}: ok")
        except Exception as exc:  # noqa: BLE001 - report and continue with other sources
            print(f"{name}: FAILED {exc}", file=sys.stderr)
    if ok == 0:
        print("all sources failed; leaving data.json untouched", file=sys.stderr)
        return 1
    with open("data.json", "w") as fh:
        json.dump(relay, fh, separators=(",", ":"))
    print("data.json written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
