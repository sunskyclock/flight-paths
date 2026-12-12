"""Nightly harvest of recent flight paths over India, for "Prayer times in flight" (flight step 5).

What it does, each run:
  1. Finds the Indian aircraft flying now (ICAO addresses 800000-83FFFF): adsb.lol's live lists by aircraft
     type, plus every aircraft seen on earlier runs (fleet.json).
  2. Fetches the last ~24 hours of positions of each aircraft not fetched in the last 20 hours, within a daily
     budget (keyless tier: 500 requests a day per address; with a free key 1,000). One request per aircraft.
  3. Splits each trace into flights, finds the airports at both ends, estimates the moment of take-off and
     landing (working the first and last points back to the runway when the climb or descent wasn't heard),
     the usual cruising height, and how much of the flight was seen.
  4. Writes one small file per departure airport, dep/<IATA>.json, with the last 7 days of every flight from
     it: callsign, to, take-off and landing (UTC), cruise, share seen and the path at about one point a minute.

The phone downloads only its departure airport's file and picks the flight itself (by callsign, else by route
and take-off time), so the flight number never leaves the phone.

Data: adsb.lol, Open Database Licence (ODbL) 1.0; files made from it are under ODbL too (see LICENSE in the
output). Airports: app/src/main/assets/airports.tsv (OurAirports, public domain; mwgg/Airports, MIT).

Run: python3 -I tools/flight/harvest.py --out <dir> [--budget 450] [--key-env ADSBLOL_KEY] [--airports airports.tsv]
In the public repository it runs nightly from flight-paths.yml (a copy of tools/flight/flight-paths.yml).
"""
import argparse, gzip, json, math, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
AIRPORTS = os.path.join(HERE, 'airports.tsv')                     # the public repo keeps a copy next to this script
if not os.path.exists(AIRPORTS):
    AIRPORTS = os.path.join(HERE, '../../app/src/main/assets/airports.tsv')
API = 'https://api.adsb.lol'
UA = 'sun-sky-clock-flight-paths/1 (nightly, keyless unless a key is set)'
# the types Indian airlines fly; the live list of each is one request
TYPES = ['A20N', 'A21N', 'A320', 'A321', 'A319', 'A332', 'A333', 'A339', 'A359', 'A35K', 'B738', 'B38M', 'B39M', 'B737',
         'B77W', 'B77L', 'B788', 'B789', 'AT76', 'AT75', 'AT72', 'DH8D', 'E75L', 'E190', 'CRJ7', 'DO28', 'C208']
KEEP_DAYS = 7


def is_indian(hexid):
    try: return 0x800000 <= int(hexid, 16) <= 0x83FFFF
    except ValueError: return False


class Api:
    def __init__(self, key, budget):
        self.key, self.left, self.used = key, budget, 0

    def get(self, path):
        if self.left <= 0: raise RuntimeError('budget')
        self.left -= 1; self.used += 1
        req = urllib.request.Request(API + path, headers={'User-Agent': UA, 'Accept-Encoding': 'gzip', **({'x-api-key': self.key} if self.key else {})})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    raw = r.read()
                    if raw[:2] == b'\x1f\x8b': raw = gzip.decompress(raw)
                    return json.loads(raw)
            except urllib.error.HTTPError as e:
                if e.code == 404: return None
                if e.code == 429 or e.code >= 500: time.sleep(10 * (attempt + 1)); continue
                raise
            except (urllib.error.URLError, TimeoutError):
                time.sleep(5 * (attempt + 1))
        return None


def load_airports(path=AIRPORTS):
    out = []
    with open(path, encoding='utf-8') as f:
        next(f)
        for line in f:
            c = line.rstrip('\n').split('\t')
            out.append({'code': c[0], 'lat': float(c[4]), 'lon': float(c[5]), 'elev_ft': float(c[6] or 0) * 3.281, 'size': c[8]})
    return out


def km(a_lat, a_lon, b_lat, b_lon):
    p = math.pi / 180
    h = math.sin((b_lat - a_lat) * p / 2) ** 2 + math.cos(a_lat * p) * math.cos(b_lat * p) * math.sin((b_lon - a_lon) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


def nearest_airport(airports, lat, lon, within_km):
    best = None
    for a in airports:
        if abs(a['lat'] - lat) > 1.5 or abs(a['lon'] - lon) > 1.5: continue
        d = km(lat, lon, a['lat'], a['lon'])
        # a big airport wins over a small strip at about the same distance
        score = d - {'l': 8, 'm': 3}.get(a['size'], 0)
        if d <= within_km and (best is None or score < best[0]): best = (score, a, d)
    return best and best[1]


def alt_of(p):
    a = p[3]
    return 0 if a == 'ground' else a


def split_flights(tr):
    """readsb trace: [seconds since timestamp, lat, lon, alt|'ground'|None, gs, track, flags, vrate, details, ...].
    flags & 2 marks the start of a new leg; a callsign is in details['flight']."""
    t0 = tr['timestamp']; legs, cur, cs = [], [], None
    for p in tr.get('trace', []):
        if p[1] is None or p[2] is None: continue
        new_leg = bool((p[6] or 0) & 2)
        det = p[8] if len(p) > 8 and isinstance(p[8], dict) else None
        if det and det.get('flight'):
            c = det['flight'].strip()
            if cur and cs and c != cs and len(cur) > 5: new_leg = True
            cs_now = c
        else:
            cs_now = None
        # a long silence at a low height also ends a leg (landed, unseen on the ground)
        if cur and not new_leg and p[0] - cur[-1]['t'] > 40 * 60 and (alt_of(p) or 0) < 12000 and (cur[-1]['alt'] or 0) < 12000: new_leg = True
        if new_leg and cur:
            legs.append((cs, cur)); cur, cs = [], None
        if cs_now: cs = cs_now
        cur.append({'t': p[0], 'ts': t0 + p[0], 'lat': p[1], 'lon': p[2], 'alt': alt_of(p) if p[3] is not None else None})
    if cur: legs.append((cs, cur))
    return legs


def describe(cs, pts, airports):
    pts = [p for p in pts if p['alt'] is not None]
    if len(pts) < 10 or not cs: return None
    alts = [p['alt'] for p in pts]
    top = max(alts)
    if top < 8000: return None                                   # circuits, test flights, ground movements
    first, last = pts[0], pts[-1]
    # both ends must be heard low enough to know the airport (a leg that fades out in cruise is left out)
    if first['alt'] > 18000 or last['alt'] > 18000: return None
    # the airports: near the first and last points, further away allowed when those were heard high up
    dep = nearest_airport(airports, first['lat'], first['lon'], 15 + first['alt'] / 1000 * 4)
    arr = nearest_airport(airports, last['lat'], last['lon'], 15 + last['alt'] / 1000 * 4)
    if not dep or not arr or dep['code'] == arr['code']: return None
    # take-off: the first point above the field, worked back at a typical 2,000 ft a minute climb plus the run
    climb = max(0, first['alt'] - dep['elev_ft'])
    # (the take-off run itself, start to lift-off, is about 40 seconds)
    off = first['ts'] - (climb / 2000 * 60 if climb > 300 else 0) - 40
    descent = max(0, last['alt'] - arr['elev_ft'])
    on = last['ts'] + (descent / 1500 * 60 if descent > 300 else 0)
    mins = (on - off) / 60
    if mins < 15 or mins > 20 * 60: return None
    # the time must fit the distance: no slower than 400 km/h plus an hour of climbing, holding and taxiing
    if mins > km(dep['lat'], dep['lon'], arr['lat'], arr['lon']) / 400 * 60 + 60: return None
    cruise = sorted(a for a in alts if a >= top - 2500)
    cruise_ft = cruise[len(cruise) // 2]
    # share seen: minutes of the flight with a position within 2 minutes
    seen = set(int((p['ts'] - off) // 60) for p in pts)
    covered = sum(1 for m in range(int(mins)) if any(k in seen for k in (m - 1, m, m + 1)))
    path, last_t = [], -99
    for p in pts:
        m = (p['ts'] - off) / 60
        if m - last_t >= 1 or p is pts[-1]:
            path.append([round(m, 1), round(p['lat'], 3), round(p['lon'], 3), int(round(p['alt'] / 100))]); last_t = m
    return {'c': cs, 'from': dep['code'], 'to': arr['code'],
            'd': datetime.fromtimestamp(off, timezone.utc).strftime('%Y-%m-%d'),
            'off': datetime.fromtimestamp(off, timezone.utc).strftime('%H:%M'),
            'min': int(round(mins)), 'cr': int(round(cruise_ft / 100)), 'seen': round(covered / max(1, mins), 2),
            'p': path}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', required=True)
    ap.add_argument('--budget', type=int, default=450)
    ap.add_argument('--key-env', default='ADSBLOL_KEY')
    ap.add_argument('--near', help='only discover aircraft near lat,lon (a quick test)')
    ap.add_argument('--airports', default=AIRPORTS, help='airports.tsv (in the public repo, a copy next to this script)')
    args = ap.parse_args()
    os.makedirs(os.path.join(args.out, 'dep'), exist_ok=True)
    api = Api(os.environ.get(args.key_env) or None, args.budget)
    airports = load_airports(args.airports)
    now = time.time()

    fleet_f = os.path.join(args.out, 'fleet.json')
    fleet = json.load(open(fleet_f)) if os.path.exists(fleet_f) else {}      # hex -> {'seen': epoch, 'fetched': epoch}
    # 1. who is flying now
    lists = [f'/v2/point/{args.near.replace(",", "/")}/250'] if args.near else [f'/v2/type/{t}' for t in TYPES]
    for path in lists:
        d = api.get(path)
        for a in (d or {}).get('ac', []):
            h = a.get('hex', '')
            if is_indian(h): fleet.setdefault(h, {})['seen'] = now
    # forget aircraft not seen for 30 days
    fleet = {h: v for h, v in fleet.items() if now - v.get('seen', 0) < 30 * 86400}

    # 2. their last 24 hours, the longest-unfetched first
    todo = sorted((h for h, v in fleet.items() if now - v.get('fetched', 0) > 20 * 3600), key=lambda h: fleet[h].get('fetched', 0))
    flights, fetched = [], 0
    for h in todo:
        if api.left <= 0: break
        tr = api.get(f'/1/trace/full/{h}')
        fleet[h]['fetched'] = now; fetched += 1
        if not tr: continue
        for cs, pts in split_flights(tr):
            f = describe(cs, pts, airports)
            if f: flights.append(f)

    # 3. merge into the per-airport files, keeping the last 7 days, one entry per callsign and day
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%d')
    by_dep = {}
    for f in flights: by_dep.setdefault(f.pop('from'), []).append(f)
    for dep in set(by_dep) | {n[:-5] for n in os.listdir(os.path.join(args.out, 'dep')) if n.endswith('.json')}:
        path = os.path.join(args.out, 'dep', dep + '.json')
        old = json.load(open(path))['f'] if os.path.exists(path) else []
        keep = {(f['c'], f['d']): f for f in old + by_dep.get(dep, []) if f['d'] >= cutoff}
        if not keep:
            if os.path.exists(path): os.remove(path)
            continue
        rows = sorted(keep.values(), key=lambda f: (f['to'], f['off'], f['d']))
        with open(path, 'w') as fh:
            json.dump({'v': 1, 'airport': dep, 'made': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%MZ'),
                       'credit': 'adsb.lol, ODbL 1.0', 'f': rows}, fh, separators=(',', ':'))
    json.dump(fleet, open(fleet_f, 'w'), separators=(',', ':'))
    print(f'requests {api.used}, aircraft known {len(fleet)}, fetched {fetched}, flights {len(flights)}, '
          f'airports {len(by_dep)}, still to fetch {max(0, len(todo) - fetched)}', file=sys.stderr)


if __name__ == '__main__':
    main()
