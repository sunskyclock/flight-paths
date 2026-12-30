"""Nightly harvest of recent flight paths over India, for "Prayer times in flight" (flight step 5).

What it does, each run:
  1. Finds the aircraft flying now from adsb.lol's live lists by aircraft type: every Indian aircraft (ICAO addresses
     800000-83FFFF), and Gulf airlines' aircraft (Emirates, Qatar, Etihad, Saudia, Air Arabia, flydubai, Oman Air,
     by callsign) when they are over India. Aircraft seen on earlier runs are kept in fleet.json. With --discover-only
     the run stops here (a few dozen requests): the daytime runs only add aircraft, so the night run knows more of them.
  2. Fetches the last ~24 hours of positions of each aircraft not fetched in the last 20 hours, within a daily
     budget (keyless tier: 500 requests a day per address; with a free key 1,000). One request per aircraft.
  3. Splits each trace into flights, finds the airports at both ends, estimates the moment of take-off and
     landing (working the first and last points back to the runway when the climb or descent wasn't heard),
     the usual cruising height, and how much of the flight was seen.
  4. Writes one small file per departure airport, dep/<IATA>.json, with the last 7 days of every flight from
     it: callsign, to, take-off and landing (UTC), cruise, share seen and the path at about one point a minute.

The phone downloads only its departure airport's file and picks the flight itself (by callsign, else by route
and take-off time), so the flight number never leaves the phone.

  5. Checks itself (the lesson of Train Radar, docs/research/train-radar.md): it stops when the day's requests are used
     up, and an aircraft counts as fetched only when adsb.lol answered; status.json keeps each night's counts. Nothing is written when the last
     files can't be read or the night brought no flights (exit 2). When flights fell by a third against recent nights, what
     was found is still written, as it only adds to the 7 days, and warning.txt next to --out makes the run end red.

Data: adsb.lol, Open Database Licence (ODbL) 1.0; files made from it are under ODbL too (see LICENSE in the
output). Airports: app/src/main/assets/airports.tsv (OurAirports, public domain; mwgg/Airports, MIT).

Run: python3 -I tools/flight/harvest.py --out <dir> [--budget 450] [--key-env ADSBLOL_KEY] [--airports airports.tsv]
     [--discover-only] [--minutes 45]
Tests: python3 tools/flight/test_harvest.py
In the public repository it runs nightly from flight-paths.yml (a copy of tools/flight/flight-paths.yml).
"""
import argparse, gzip, json, math, os, statistics, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
AIRPORTS = os.path.join(HERE, 'airports.tsv')                     # the public repo keeps a copy next to this script
if not os.path.exists(AIRPORTS):
    AIRPORTS = os.path.join(HERE, '../../app/src/main/assets/airports.tsv')
API = 'https://api.adsb.lol'
UA = 'sun-sky-clock-flight-paths/1 (nightly, keyless unless a key is set)'
# the types Indian airlines fly; the live list of each is one request
TYPES = ['A20N', 'A21N', 'A320', 'A321', 'A319', 'A332', 'A333', 'A339', 'A359', 'A35K', 'B738', 'B38M', 'B39M', 'B737',
         'B77W', 'B77L', 'B788', 'B789', 'B78X', 'A388', 'AT76', 'AT75', 'AT72', 'DH8D', 'E75L', 'E190', 'CRJ7', 'DO28', 'C208']
KEEP_DAYS = 7
# Gulf airlines flying to India (ICAO callsign prefixes): Emirates, Qatar, Etihad, Saudia, Air Arabia, flydubai, Oman Air
GULF = ('UAE', 'QTR', 'ETD', 'SVA', 'ABY', 'FDB', 'OMA')


def over_india(a):
    """A live-list entry over India or its coast (a box, minus Pakistan); overflights are weeded out after a fetch."""
    lat, lon = a.get('lat'), a.get('lon')
    if lat is None or lon is None: return False
    if not (6 <= lat <= 35.5 and 68 <= lon <= 97.5): return False
    return not (lat > 24 and lon < 71.5) and not (lat > 30 and lon < 74.5)


def is_gulf(a):
    return (a.get('flight') or '').strip()[:3] in GULF and not is_indian(a.get('hex', ''))


def is_indian(hexid):
    try: return 0x800000 <= int(hexid, 16) <= 0x83FFFF
    except ValueError: return False


class Refused(Exception):
    """adsb.lol gave no answer (too many requests, an error, no connection), which is not the same as "nothing known"."""


class Stop(Exception):
    """No more requests this run: the budget, the time or the day's limit is used up, or adsb.lol keeps failing."""


class Api:
    """adsb.lol's limit is a number of requests a day (reset at 00:00 UTC): 500 for an internet address, shared with whoever
    else used it that day, or 1,000 for a free key. Over it, the answer is 429 with the seconds until the reset."""
    GAP = 1.0                                 # seconds between requests, out of politeness
    WAIT = 120                                # a 429 with a longer wait than this is the day's limit: stop
    GIVE_UP = 6                               # this many requests failed in a row, each tried 3 times: stop asking

    def __init__(self, key, budget, minutes=45, clock=time.monotonic, sleep=time.sleep, opener=urllib.request.urlopen):
        self.key, self.left, self.used, self.refused = key, budget, 0, 0
        self.clock, self.sleep, self.opener = clock, sleep, opener
        self.last, self.row, self.end = None, 0, clock() + minutes * 60

    def _wait(self):
        if self.last is not None:
            w = self.last + self.GAP - self.clock()
            if w > 0: self.sleep(w)
        self.last = self.clock()

    def get(self, path):
        """The answer, or None when adsb.lol has nothing for it (404). Every try counts against the budget."""
        if self.row >= self.GIVE_UP: raise Stop('adsb.lol keeps failing')
        req = urllib.request.Request(API + path, headers={'User-Agent': UA, 'Accept-Encoding': 'gzip', **({'x-api-key': self.key} if self.key else {})})
        for attempt in range(3):
            if self.left <= 0: raise Stop('budget')
            if self.clock() > self.end: raise Stop('time')
            self._wait()
            self.left -= 1; self.used += 1
            try:
                with self.opener(req, timeout=60) as r:
                    raw = r.read()
                if raw[:2] == b'\x1f\x8b': raw = gzip.decompress(raw)
                d = json.loads(raw)
                self.row = 0
                return d
            except urllib.error.HTTPError as e:
                if e.code == 404: self.row = 0; return None
                self.refused += 1
                if e.code == 429:
                    wait = e.headers.get('Retry-After') or e.headers.get('x-ratelimit-reset') or ''
                    if wait.isdigit() and int(wait) > self.WAIT: raise Stop(f"the day's requests are used up, new ones in {int(wait) // 60} min")
                    if wait.isdigit(): self.sleep(int(wait))
                elif e.code < 500: break                        # e.g. a key that isn't accepted: trying again won't help
                self.sleep(5 * (attempt + 1))
            except (OSError, EOFError, ValueError):             # no connection, cut off, or not JSON
                self.refused += 1
                self.sleep(5 * (attempt + 1))
        self.row += 1
        raise Refused(path)


def load_airports(path=AIRPORTS):
    out = []
    with open(path, encoding='utf-8') as f:
        next(f)
        for line in f:
            c = line.rstrip('\n').split('\t')
            out.append({'code': c[0], 'country': c[3], 'lat': float(c[4]), 'lon': float(c[5]), 'elev_ft': float(c[6] or 0) * 3.281, 'size': c[8]})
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
    return {'c': cs, 'from': dep['code'], 'to': arr['code'], 'india': 'IN' in (dep['country'], arr['country']),
            'd': datetime.fromtimestamp(off, timezone.utc).strftime('%Y-%m-%d'),
            'off': datetime.fromtimestamp(off, timezone.utc).strftime('%H:%M'),
            'min': int(round(mins)), 'cr': int(round(cruise_ft / 100)), 'seen': round(covered / max(1, mins), 2),
            'p': path}


def read_json(path, default):
    """What the last run wrote. A file that is there but can't be read is an error, never "nothing yet"."""
    if not os.path.exists(path): return default
    with open(path, encoding='utf-8') as fh: return json.load(fh)


def write_json(path, d):
    with open(path + '.tmp', 'w', encoding='utf-8') as fh: json.dump(d, fh, separators=(',', ':'))
    os.replace(path + '.tmp', path)


def to_fetch(fleet, now):
    """Aircraft whose path is due: those seen flying in the last 36 hours first, then the rest; longest-unfetched first."""
    def due(v):
        # a Gulf aircraft: once it has been seen over India since its last fetch, and 4 hours on, so that flight is over
        if v.get('g'): return v.get('over', 0) > v.get('fetched', 0) and now - v['over'] > 4 * 3600
        return now - v.get('fetched', 0) > 20 * 3600
    return sorted((h for h, v in fleet.items() if due(v)),
                  key=lambda h: (now - fleet[h].get('seen', 0) > 36 * 3600, fleet[h].get('fetched', 0)))


def low(flights, nights):
    """True when tonight's flights are under two thirds of the middle one of the last nights (3 to 14 of them)."""
    past = [n['flights'] for n in nights[-14:]]
    return len(past) >= 3 and flights < statistics.median(past) * 2 / 3


def accuracy(by_dep):
    """How far the earlier days would have been from the newest one: median and 9-in-10 error in minutes."""
    groups = {}
    for dep, rows in by_dep.items():
        for f in rows: groups.setdefault((f['c'], dep, f['to']), []).append(f)
    if not groups: return None
    newest = sorted({f['d'] for g in groups.values() for f in g})[-2:]
    mins = lambda f: int(f['off'][:2]) * 60 + int(f['off'][3:])
    err = {'takeoff': [], 'length': [], 'landing': []}
    for g in groups.values():
        g = sorted(g, key=lambda f: f['d'])
        if len(g) < 4 or g[-1]['d'] not in newest: continue
        t, past = g[-1], g[:-1]
        off = statistics.median((mins(f) - mins(t) + 720) % 1440 - 720 for f in past)
        length = statistics.median(f['min'] for f in past) - t['min']
        for k, v in (('takeoff', off), ('length', length), ('landing', off + length)): err[k].append(abs(v))
    n = len(err['length'])
    return n and {'n': n, **{k: [round(statistics.median(v), 1), round(sorted(v)[int(.9 * (n - 1))], 1)] for k, v in err.items()}} or None


def main(argv=None, api=None, now=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', required=True)
    ap.add_argument('--budget', type=int, default=450)
    ap.add_argument('--minutes', type=float, default=45, help='stop asking after this long, so there is time to publish')
    ap.add_argument('--key-env', default='ADSBLOL_KEY')
    ap.add_argument('--near', help='only discover aircraft near lat,lon (a quick test)')
    ap.add_argument('--airports', default=AIRPORTS, help='airports.tsv (in the public repo, a copy next to this script)')
    ap.add_argument('--discover-only', action='store_true', help='only add the aircraft flying now to fleet.json')
    args = ap.parse_args(argv)
    say = lambda *a: print(*a, file=sys.stderr)
    dep_dir, warn_f = os.path.join(args.out, 'dep'), os.path.join(os.path.dirname(os.path.abspath(args.out)), 'warning.txt')
    if os.path.exists(warn_f): os.remove(warn_f)
    now = now or time.time()

    # 0. everything from the last run, read before anything is asked or written
    fleet_f, status_f = os.path.join(args.out, 'fleet.json'), os.path.join(args.out, 'status.json')
    try:
        fleet = read_json(fleet_f, {})            # hex -> {'seen', 'fetched'[, 'g': 1, 'over']}
        nights = read_json(status_f, {'nights': []})['nights']
        old = {n[:-5]: read_json(os.path.join(dep_dir, n), None)['f'] for n in os.listdir(dep_dir) if n.endswith('.json')} if os.path.isdir(dep_dir) else {}
        if old and not fleet: raise ValueError('flights but no fleet.json')
    except (ValueError, KeyError, TypeError, OSError) as e:
        say(f'STOPPED, nothing written: the last files cannot be read ({e})'); return 2
    os.makedirs(dep_dir, exist_ok=True)
    airports = load_airports(args.airports)
    api = api or Api(os.environ.get(args.key_env) or None, args.budget, args.minutes)

    # 1. who is flying now
    lists = [f'/v2/point/{args.near.replace(",", "/")}/250'] if args.near else [f'/v2/type/{t}' for t in TYPES]
    new = gulf_new = answered = 0; why = 'no answers'
    for path in lists:
        try: d = api.get(path)
        except Refused: continue
        except Stop as e: why = str(e); break
        answered += 1
        for a in (d or {}).get('ac', []):
            h = a.get('hex', '')
            gulf = not is_indian(h)
            if gulf and not (is_gulf(a) and over_india(a)): continue
            if h not in fleet: new += 1; gulf_new += gulf
            fleet.setdefault(h, {})['seen'] = now
            if gulf:
                # 'over': when it was seen over India; kept from the first sighting until its path is fetched
                v = fleet[h]; v['g'] = 1
                if v.get('over', 0) <= v.get('fetched', 0): v['over'] = now
    if not answered:
        say(f'STOPPED, nothing written: adsb.lol answered none of {api.used} requests ({why})'); return 2
    # forget aircraft not seen for 30 days (Gulf ones after 10: they come back when seen over India again)
    fleet = {h: v for h, v in fleet.items() if now - v.get('seen', 0) < (10 if v.get('g') else 30) * 86400}
    if args.discover_only:
        write_json(fleet_f, fleet)
        say(f'requests {api.used}, refused {api.refused}, lists answered {answered} of {len(lists)}, aircraft known {len(fleet)} '
            f'({sum(1 for v in fleet.values() if v.get("g"))} Gulf), new {new} ({gulf_new} Gulf)')
        return 0

    # 2. their last 24 hours
    todo = to_fetch(fleet, now)
    flights, fetched, missed, gulf_miss, why = [], 0, 0, [], 'all done'
    for h in todo:
        try: tr = api.get(f'/1/trace/full/{h}')
        except Refused: missed += 1; continue                    # still due: first in line again next night
        except Stop as e: why = str(e); break
        fleet[h]['fetched'] = now; fetched += 1
        hit = False
        for cs, pts in split_flights(tr or {'timestamp': 0}):
            f = describe(cs, pts, airports)
            # a Gulf airline's flight is kept only to or from India (its other flights and overflights are left out)
            if f and (f.pop('india') or not fleet[h].get('g')): flights.append(f); hit = True
        # a Gulf aircraft that flew no India leg was passing over: drop it until it is seen over India again
        if fleet[h].get('g') and not hit: gulf_miss.append(h)
    for h in gulf_miss: fleet.pop(h, None)
    count = {'at': datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m-%dT%H:%MZ'), 'requests': api.used, 'refused': api.refused,
             'known': len(fleet), 'fetched': fetched, 'missed': missed, 'waiting': len(todo) - fetched, 'flights': len(flights)}
    say(', '.join(f'{k} {v}' for k, v in count.items()) + f'; ended: {why}; Gulf aircraft known '
        f'{sum(1 for v in fleet.values() if v.get("g"))} (dropped {len(gulf_miss)} passing over), '
        f'Gulf flights {sum(1 for f in flights if f["c"][:3] in GULF)}')
    if not flights:
        say('STOPPED, nothing written: the night brought no flights'); return 2

    # 3. merge into the per-airport files, keeping the last 7 days, one entry per callsign and day
    cutoff = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%d')
    by_dep, merged = {}, {}
    for f in flights: by_dep.setdefault(f.pop('from'), []).append(f)
    for dep in set(by_dep) | set(old):
        path = os.path.join(dep_dir, dep + '.json')
        keep = {(f['c'], f['d']): f for f in old.get(dep, []) + by_dep.get(dep, []) if f['d'] >= cutoff}
        if not keep:
            if os.path.exists(path): os.remove(path)
            continue
        rows = merged[dep] = sorted(keep.values(), key=lambda f: (f['to'], f['off'], f['d']))
        write_json(path, {'v': 1, 'airport': dep, 'made': count['at'], 'credit': 'adsb.lol, ODbL 1.0', 'f': rows})
    write_json(fleet_f, fleet)

    # 4. this night against the ones before
    acc = accuracy(merged)
    say(f'kept {sum(map(len, merged.values()))} flights from {len(merged)} airports; tested on the newest day (minutes, median and 9 in 10): {acc}')
    fell = low(len(flights), nights)
    write_json(status_f, {'nights': (nights + [{**count, 'accuracy': acc}])[-30:]})
    if fell:
        text = f'flights fell to {len(flights)}; the nights before: {[n["flights"] for n in nights[-14:]]}'
        with open(warn_f, 'w', encoding='utf-8') as fh: fh.write(text + '\n')
        say('WARNING: ' + text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
