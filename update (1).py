#!/usr/bin/env python3
"""
Liga-Manager D-Jugend: holt Spielberichte und schreibt days.json.

Ablauf (laeuft taeglich automatisch auf GitHub Actions):
  1. Spielplan der Staffel von Handball4all laden (enthaelt je Spiel die interne Nummer sGID).
  2. Fuer jedes gespielte Spiel, das wir noch nicht kennen, den Spielbericht (PDF) laden.
  3. Tore und 7m je Spieler auslesen, Torhueter bekommen die Gegentore.
  4. Alles pro Wochenende zu einem Spieltag zusammenfassen und in days.json schreiben.

Zusaetzlich werden PDFs aus dem Ordner berichte/ gelesen (Handarbeit-Weg, falls der
automatische Abruf einmal nicht klappt). Die Spielnummer steht im PDF selbst.

Hoeflichkeit: Das Programm prueft die robots.txt, wartet zwischen den Abrufen und holt
nur Spiele, die es noch nicht kennt.
"""
import datetime
import difflib
import glob
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(ROOT, 'index.html')
DAYS = os.path.join(ROOT, 'days.json')
GAMES_DIR = os.path.join(ROOT, 'data', 'games')
UNMATCHED = os.path.join(ROOT, 'data', 'unmatched.json')
RESULTS = os.path.join(ROOT, 'data', 'results.json')
REPORT_DIR = os.path.join(ROOT, 'berichte')

LEAGUE = {'cl': '167736', 'og': '216'}  # gD-BOL-SRM, Baden-Wuerttembergischer HV
SCHEDULE_URL = 'https://spo.handball4all.de/service/if_g_json.php'
REPORT_URL = 'https://spo.handball4all.de/misc/sboPublicReports.php'
UA = 'LigaManagerDJugend/1.0 (private Fantasy-Liga, einmal taeglich, nur neue Spiele)'
PAUSE = 3.0

# Vereinsnamen im Bericht -> Vereinsname in unserer Spielerliste
CLUB_ALIASES = {
    'schmiden': 'HSC Schmiden/Oeffingen', 'oeffingen': 'HSC Schmiden/Oeffingen',
    'winnenden': 'HC Winnenden', 'bargau': 'HSG Bargau/Bettringen', 'bettringen': 'HSG Bargau/Bettringen',
    'stuttgart': 'Team Stuttgart', 'gmund': 'TSB Schwäbisch Gmünd', 'gmuend': 'TSB Schwäbisch Gmünd',
    'weinstadt': 'SG Weinstadt', 'alfdorf': 'TSV Alfdorf/Lorch/W.', 'allowa': 'TSV Alfdorf/Lorch/W.',
    'lorch': 'TSV Alfdorf/Lorch/W.', 'bittenfeld': 'TV Bittenfeld 1898',
    'barg': 'HSG Bargau/Bettringen', 'bettr': 'HSG Bargau/Bettringen',
    'schm ': 'HSC Schmiden/Oeffingen', 'oeff': 'HSC Schmiden/Oeffingen',
}


def log(*a):
    print(*a, flush=True)


def norm(s):
    s = unicodedata.normalize('NFKD', s or '')
    s = ''.join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace('ß', 'ss')
    return re.sub(r'[^a-z0-9]+', ' ', s).strip()


def load_pool():
    html = open(INDEX, encoding='utf-8').read()
    m = re.search(r'<script type="application/json" id="pooldata">(.*?)</script>', html, re.S)
    return json.loads(m.group(1))['players']


def resolve_club(team_name, clubs):
    n = norm(team_name)
    for key, club in CLUB_ALIASES.items():
        if key.strip() in n.split() or (not key.endswith(' ') and key in n.replace(' ', '')):
            if club in clubs:
                return club
    best, score = None, 0
    for c in clubs:
        r = difflib.SequenceMatcher(None, n, norm(c)).ratio()
        if r > score:
            best, score = c, r
    return best if score > 0.6 else None


# ---------------------------------------------------------------- PDF lesen
def pdf_text(path):
    return subprocess.run(['pdftotext', '-layout', path, '-'], capture_output=True, text=True, check=True).stdout


def parse_report(text):
    """Liest einen Spielbericht (Presseinformation lang). Gibt dict oder None."""
    m = re.search(r'Spiel Nr\. (\d+)\s+am (\d\d)\.(\d\d)\.(\d\d)', text)
    if not m:
        return None
    gno = m.group(1)
    date = datetime.date(2000 + int(m.group(4)), int(m.group(3)), int(m.group(2)))
    sc = re.search(r'Endstand\s+(\d+):(\d+)', text)
    hm = re.search(r'Heim - Gast\s+(.+?)\s+-\s+(.+)', text)
    if not sc:
        return None
    res = {'gNo': gno, 'date': date.isoformat(), 'home_goals': int(sc.group(1)), 'guest_goals': int(sc.group(2)),
           'teams': {}, 'players': []}
    side = None
    tcol = None
    for line in text.splitlines():
        h = re.match(r'\s*(Heim|Gast):\s*(.+?)\s*$', line)
        if h:
            side = 'home' if h.group(1) == 'Heim' else 'guest'
            res['teams'][side] = h.group(2)
            tcol = None
            continue
        if 'Spielverlauf' in line:
            side = None
        if side is None:
            continue
        if re.search(r'\bTore\b', line) and tcol is None:
            tcol = line.index('Tore')
            continue
        r = re.match(r'^\s*(\d{1,3})\s+(\S.*?)(?:\s{2,}|$)', line)
        if not r or tcol is None:
            continue
        name = re.sub(r'\s*\(\d+\s*->\s*\d+\)', '', r.group(2)).strip()  # Trikotwechsel
        rest_start = r.end(2)
        goals, s7_made, s7_tried = 0, 0, 0
        for t in re.finditer(r'(\d+)/(\d+)|\d+:\d+|\d+', line[rest_start:]):
            pos = rest_start + t.start()
            if t.group(1):
                s7_tried, s7_made = int(t.group(1)), int(t.group(2))  # Spalte "7m/Tore": Versuche/Tore
            elif ':' in t.group(0):
                continue
            elif tcol - 4 <= pos <= tcol + 8:
                goals = int(t.group(0))
        res['players'].append({'side': side, 'nr': int(r.group(1)), 'name': name, 'goals_total': goals,
                               's7': s7_made, 's7_tried': s7_tried})
    # Plausibilitaet
    for side, tot in (('home', res['home_goals']), ('guest', res['guest_goals'])):
        got = sum(p['goals_total'] for p in res['players'] if p['side'] == side)
        if got != tot:
            res.setdefault('warnings', []).append(f'{side}: Tore der Spieler {got} != Endstand {tot}')
    return res


# ---------------------------------------------------------------- Abruf
_robots = {}


def allowed(url):
    p = urllib.parse.urlparse(url)
    base = f'{p.scheme}://{p.netloc}'
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            req = urllib.request.Request(base + '/robots.txt', headers={'User-Agent': UA})
            body = urllib.request.urlopen(req, timeout=30).read().decode('utf-8', 'replace')
            rp.parse(body.splitlines())
        except urllib.error.HTTPError as e:
            rp.parse([] if e.code in (404, 410) else ['User-agent: *', 'Disallow: /'])
        except Exception:
            rp.parse(['User-agent: *', 'Disallow: /'])
        _robots[base] = rp
    return _robots[base].can_fetch(UA, url)


def get(url):
    if not allowed(url):
        raise PermissionError('robots.txt verbietet den Abruf (oder konnte nicht gelesen werden): ' + url)
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def find_games(obj, out):
    if isinstance(obj, dict):
        if 'sGID' in obj and 'gNo' in obj:
            out.append(obj)
        for v in obj.values():
            find_games(v, out)
    elif isinstance(obj, list):
        for v in obj:
            find_games(v, out)


def fetch_schedule():
    games = {}
    for extra in ({'ca': '1', 'do': '2026-09-01'}, {'ca': '1'}, {}):
        q = dict(LEAGUE, cmd='ps', **extra)
        url = SCHEDULE_URL + '?' + urllib.parse.urlencode(q)
        try:
            data = json.loads(get(url).decode('utf-8', 'replace'))
        except PermissionError:
            raise
        except Exception as e:
            log('Spielplan nicht lesbar:', url, e)
            continue
        found = []
        find_games(data, found)
        for g in found:
            games[g['gNo']] = g
        log(f'Spielplan {url}: {len(found)} Spiele')
        if len(games) >= 50:
            break
        time.sleep(PAUSE)
    return games


def fetch_report_pdf(sgid, dest):
    url = f'{REPORT_URL}?sGID={sgid}'
    body = get(url)
    if body[:4] != b'%PDF':
        html = body.decode('utf-8', 'replace')
        links = re.findall(r'href=["\']([^"\']+)["\']', html)
        cand = [l for l in links if re.search(r'presse', l, re.I) and re.search(r'lang', l, re.I)] or \
               [l for l in links if re.search(r'\.pdf|presse', l, re.I)]
        log('  Seite statt PDF, gefundene Links:', links[:10])
        if not cand:
            log('  Anfang der Antwort:', html[:300].replace('\n', ' '))
            return False
        time.sleep(PAUSE)
        body = get(urllib.parse.urljoin(url, cand[0]))
        if body[:4] != b'%PDF':
            return False
    open(dest, 'wb').write(body)
    return True


# ---------------------------------------------------------------- Auswertung
def load_games():
    out = {}
    for f in glob.glob(os.path.join(GAMES_DIR, '*.json')):
        g = json.load(open(f, encoding='utf-8'))
        out[g['gNo']] = g
    return out


def store(rep):
    os.makedirs(GAMES_DIR, exist_ok=True)
    json.dump(rep, open(os.path.join(GAMES_DIR, rep['gNo'] + '.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def build_days(games, pool):
    clubs = sorted({p['team'] for p in pool})
    byclub = {c: [p for p in pool if p['team'] == c] for c in clubs}
    unmatched = []
    weeks = {}
    for g in sorted(games.values(), key=lambda x: (x['date'], x['gNo'])):
        d = datetime.date.fromisoformat(g['date'])
        wk = d - datetime.timedelta(days=d.weekday())
        weeks.setdefault(wk, []).append(g)
    days = []
    for wk in sorted(weeks):
        stats = {}
        dates = []
        for g in weeks[wk]:
            dates.append(datetime.date.fromisoformat(g['date']))
            club = {s: resolve_club(g['teams'].get(s, ''), clubs) for s in ('home', 'guest')}
            conc = {'home': g['guest_goals'], 'guest': g['home_goals']}
            if g.get('result_only'):
                for side in ('home', 'guest'):
                    for p in byclub.get(club[side], []):
                        if p['pos'] == 'Tor':
                            s = stats.setdefault(p['id'], {'g': 0, 's7': 0, 's7m': 0})
                            s['ga'] = s.get('ga', 0) + conc[side]
            for pl in g['players']:
                c = club[pl['side']]
                cand = byclub.get(c, pool)
                match = [p for p in cand if norm(p['name']) == norm(pl['name'])]
                if not match:
                    names = {norm(p['name']): p for p in cand}
                    close = difflib.get_close_matches(norm(pl['name']), list(names), n=1, cutoff=0.88)
                    match = [names[close[0]]] if close else []
                if not match:
                    if pl['goals_total'] or pl['s7_tried']:
                        unmatched.append({'gNo': g['gNo'], 'club': g['teams'].get(pl['side']), 'name': pl['name'],
                                          'goals': pl['goals_total'], 's7': f"{pl['s7']}/{pl['s7_tried']}"})
                    continue
                p = match[0]
                s = stats.setdefault(p['id'], {'g': 0, 's7': 0, 's7m': 0})
                s['s7'] += pl['s7']
                s['s7m'] += max(0, pl['s7_tried'] - pl['s7'])
                s['g'] += max(0, pl['goals_total'] - pl['s7'])
                if p['pos'] == 'Tor':
                    s['ga'] = s.get('ga', 0) + conc[pl['side']]
        a, b = min(dates), max(dates)
        label = 'Spieltag ' + (f'{a.day}.{a.month:02d}.' if a == b else f'{a.day}./{b.day}.{b.month:02d}.')
        days.append({'key': wk.isoformat(), 'label': label, 'games': sorted(g['gNo'] for g in weeks[wk]), 'stats': stats})
    return days, unmatched


def result_entries(sched):
    """Ergebnisse aus dem Spielplan merken (fuer Torwart-Punkte ohne Spielbericht)."""
    out = json.load(open(RESULTS, encoding='utf-8')) if os.path.exists(RESULTS) else {}
    for gno, g in sched.items():
        try:
            d = datetime.datetime.strptime(g['gDate'], '%d.%m.%y').date()
            out[gno] = {'gNo': gno, 'date': d.isoformat(), 'home_goals': int(g['gHomeGoals']),
                        'guest_goals': int(g['gGuestGoals']),
                        'teams': {'home': g['gHomeTeam'], 'guest': g['gGuestTeam']},
                        'players': [], 'result_only': True}
        except (KeyError, ValueError):
            continue  # noch nicht gespielt
    os.makedirs(os.path.dirname(RESULTS), exist_ok=True)
    json.dump(out, open(RESULTS, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    return out


def main():
    pool = load_pool()
    games = load_games()
    new = 0
    # 1. PDFs aus dem Ordner berichte/ (Handarbeit-Weg)
    for f in sorted(glob.glob(os.path.join(REPORT_DIR, '*.pdf')) + glob.glob(os.path.join(ROOT, '*.pdf'))):
        try:
            rep = parse_report(pdf_text(f))
        except Exception as e:
            log('PDF nicht lesbar:', f, e)
            continue
        if rep and (rep['gNo'] not in games):
            games[rep['gNo']] = rep
            store(rep)
            new += 1
            log('aus Ordner gelesen:', rep['gNo'], rep.get('warnings', ''))
    # 2. Automatischer Abruf
    sched = {}
    if os.environ.get('H4A_OFFLINE') != '1':
        try:
            sched = fetch_schedule()
            todo = [g for g in sched.values() if str(g.get('gHomeGoals', '')).strip() != '' and g['gNo'] not in games]
            log(f'Spiele im Plan: {len(sched)}, davon neu mit Ergebnis: {len(todo)}')
            tmp = os.path.join(ROOT, 'data', 'tmp.pdf')
            os.makedirs(os.path.dirname(tmp), exist_ok=True)
            for g in sorted(todo, key=lambda x: x['gNo']):
                log('hole Spiel', g['gNo'], g.get('gHomeTeam'), '-', g.get('gGuestTeam'))
                try:
                    if not fetch_report_pdf(g['sGID'], tmp):
                        log('  kein PDF erhalten, spaeter erneut')
                        continue
                    rep = parse_report(pdf_text(tmp))
                except PermissionError:
                    raise
                except Exception as e:
                    log('  Fehler:', e)
                    continue
                if not rep:
                    log('  Bericht nicht lesbar')
                    continue
                games[rep['gNo']] = rep
                store(rep)
                new += 1
                if rep.get('warnings'):
                    log('  Warnung:', rep['warnings'])
                time.sleep(PAUSE)
            if os.path.exists(tmp):
                os.remove(tmp)
        except PermissionError as e:
            log('HINWEIS:', e)
            log('Der automatische Abruf ist gesperrt. Lege PDFs in den Ordner berichte/, sie werden trotzdem ausgewertet.')
    results = result_entries(sched)
    merged = dict(results, **games)  # Spielbericht geht vor Ergebnis
    log(f'Nur Ergebnis (Torwart-Punkte): {len(set(results) - set(games))} Spiele')
    days, unmatched = build_days(merged, pool)
    json.dump(days, open(DAYS, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    os.makedirs(os.path.dirname(UNMATCHED), exist_ok=True)
    json.dump(unmatched, open(UNMATCHED, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    log(f'Fertig: {len(games)} Spiele, {len(days)} Spieltage, {new} neu, {len(unmatched)} unbekannte Spieler')


if __name__ == '__main__':
    main()
