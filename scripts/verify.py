#!/usr/bin/env python3
"""Почасовой сверщик прогнозов для «Погоды на Бали».

Что делает за один запуск (раз в час, GitHub Actions):
  1. Снимает радар RainViewer над 15 районами (последние ~2 часа, шаг 10 минут) и пишет «факт».
  2. Снимает прогноз 8 моделей Open-Meteo и запоминает, что они обещали на +3 ч и на +24 ч.
  3. Сверяет обещанное с фактом и пересчитывает stats.json (ложные тревоги, пропуски, калибровка).

Файлы лежат в ветке `data`:  obs.json, fc.json, stats.json
Использование: verify.py DATA_DIR      |     verify.py --selftest
"""
import datetime as dt, io, json, math, os, statistics, sys, time, urllib.request

AREAS = [('Чангу', -8.6478, 115.1385), ('Семиньяк', -8.6913, 115.1682), ('Кута', -8.7184, 115.1686), ('Джимбаран', -8.7908, 115.1606),
         ('Улувату', -8.8291, 115.0849), ('Нуса-Дуа', -8.8008, 115.2310), ('Санур', -8.6925, 115.2625), ('Денпасар', -8.6705, 115.2126),
         ('Убуд', -8.5069, 115.2625), ('Сидемен', -8.4730, 115.4410), ('Амед', -8.3340, 115.6460), ('Кинтамани', -8.2478, 115.3341),
         ('Бедугул', -8.2800, 115.1667), ('Ловина', -8.1590, 115.0270), ('Нуса-Пенида', -8.7275, 115.5444)]
MODELS = ['ecmwf_ifs025', 'gfs_seamless', 'icon_seamless', 'jma_seamless', 'meteofrance_seamless', 'ukmo_seamless', 'cma_grapes_global', 'gem_seamless']
WITA = dt.timezone(dt.timedelta(hours=8))
RAIN_MM = 0.2          # модель «обещает дождь», если за час от 0.2 мм
MIN_FRAMES = 4         # минимум радарных кадров в часе, иначе час не оцениваем
MIN_ECHO = 2           # эхо минимум в двух кадрах (≈20 минут) = в этот час шёл дождь
KEEP_DAYS = 35
LEADS = {'L3': 3, 'L24': 24}
Z = 7


# ---------- сеть ----------
def _get(url, tries=3):
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'bali-weather-verifier (github.com/Hanryy23/bali-weather)'})
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.read()
        except Exception as e:  # noqa
            last = e
            time.sleep(2 * (k + 1))
    raise last


def get_json(url):
    return json.loads(_get(url))


# ---------- радар ----------
def tile_xy(lat, lon, z=Z):
    n = 2 ** z
    x = (lon + 180) / 360 * n
    r = math.radians(lat)
    y = (1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n
    return int(x), int(y), int((x % 1) * 256), int((y % 1) * 256)


def _alpha(png_bytes):
    from PIL import Image
    return Image.open(io.BytesIO(png_bytes)).convert('RGBA').getchannel('A')


def _echo(alpha, px, py, r=2):
    box = (max(0, px - r), max(0, py - r), min(256, px + r + 1), min(256, py + r + 1))
    return alpha.crop(box).getextrema()[1] > 0


def sample_radar(fetch_json=get_json, fetch_bytes=_get):
    """-> {'YYYY-MM-DDTHH:MM' (WITA): [1|0|None на район]}  None = у радара нет покрытия."""
    j = fetch_json('https://api.rainviewer.com/public/weather-maps.json')
    host, frames = j['host'], j['radar']['past']
    # над Бали RainViewer сам пишет «наземного радара нет» (слой покрытия сплошь чёрный): это оценка по спутнику, но она независима от моделей
    cov = [True] * len(AREAS)
    out = {}
    for f in frames:
        key = dt.datetime.fromtimestamp(f['time'], WITA).strftime('%Y-%m-%dT%H:%M')
        tiles, row = {}, []
        for i, (n, lat, lon) in enumerate(AREAS):
            if not cov[i]:
                row.append(None)
                continue
            x, y, px, py = tile_xy(lat, lon)
            if (x, y) not in tiles:
                tiles[(x, y)] = _alpha(fetch_bytes(f"{host}{f['path']}/256/{Z}/{x}/{y}/2/0_0.png"))
            row.append(1 if _echo(tiles[(x, y)], px, py) else 0)
        out[key] = row
    return out


# ---------- прогноз ----------
def sample_forecast(now, fetch_json=get_json):
    """Снимает прогноз и возвращает {lead: {target_iso: [[8 значений] на район]}} для целей now+3ч и now+24ч."""
    lat = ','.join(str(a[1]) for a in AREAS)
    lon = ','.join(str(a[2]) for a in AREAS)
    url = (f'https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&models={",".join(MODELS)}'
           '&hourly=precipitation&timezone=Asia%2FMakassar&forecast_days=3')
    data = fetch_json(url)
    if not isinstance(data, list):
        raise RuntimeError('open-meteo: ' + str(data)[:200])
    h0 = now.astimezone(WITA).replace(minute=0, second=0, microsecond=0)
    res = {}
    for lead, hrs in LEADS.items():
        tgt = (h0 + dt.timedelta(hours=hrs)).strftime('%Y-%m-%dT%H:00')
        per_area = []
        for loc in data:
            H = loc.get('hourly', {})
            try:
                idx = H['time'].index(tgt)
            except (KeyError, ValueError):
                per_area.append([None] * len(MODELS))
                continue
            vals = []
            for m in MODELS:
                arr = H.get('precipitation_' + m)
                v = arr[idx] if arr and idx < len(arr) else None
                vals.append(None if v is None else round(float(v), 1))
            per_area.append(vals)
        res[lead] = {tgt: per_area}
    return res


# ---------- сверка ----------
def bucket(key):
    """Кадр радара -> час, к которому он относится. Осадки Open-Meteo штампуются назад: 17:00 = дождь с 16:00 до 17:00."""
    t = dt.datetime.strptime(key, '%Y-%m-%dT%H:%M')
    if t.minute:
        t = t.replace(minute=0) + dt.timedelta(hours=1)
    return t.strftime('%Y-%m-%dT%H:00')


def observed(obs):
    """-> {(hour_iso, area_idx): True/False/None}"""
    agg = {}
    for key, row in obs.items():
        b = bucket(key)
        for i, v in enumerate(row):
            if v is None:
                continue
            c = agg.setdefault((b, i), [0, 0])
            c[0] += 1
            c[1] += v
    return {k: (c[1] >= MIN_ECHO) for k, c in agg.items() if c[0] >= MIN_FRAMES}


# ---------- метеосводки аэропорта Нгурах-Рай (WADD): настоящие наблюдения ----------
METAR_AREAS = [2, 3]   # Кута и Джимбаран: в 3–5 км от полосы


def metar_rain(wx):
    """Идёт ли дождь на станции по группе текущей погоды (VC = «в окрестностях», не считаем)."""
    for tok in (wx or '').split():
        if tok.startswith('VC'):
            continue
        core = tok.lstrip('+-')
        if any(c in core for c in ('RA', 'DZ', 'TS', 'SH', 'GR', 'GS')):
            return True
    return False


def sample_metar(fetch_json=get_json):
    """-> {'YYYY-MM-DDTHH:MM' (WITA): 0|1} по последним сводкам WADD."""
    j = fetch_json('https://aviationweather.gov/api/data/metar?ids=WADD&format=json&hours=6')
    out = {}
    for r in j or []:
        t = r.get('obsTime')
        if t is None:
            continue
        key = dt.datetime.fromtimestamp(int(t), WITA).strftime('%Y-%m-%dT%H:%M')
        wx = r.get('wxString')
        if wx is None:
            raw = r.get('rawOb') or ''
            wx = ' '.join(x for x in raw.split() if x.lstrip('+-')[:2] in ('RA', 'DZ', 'TS', 'SH', 'VC', 'GR'))
        out[key] = int(metar_rain(wx))
    return out


def observed_metar(metar):
    agg = {}
    for key, v in metar.items():
        b = bucket(key)
        agg[b] = max(agg.get(b, 0), int(v))
    return {(b, i): bool(v) for b, v in agg.items() for i in METAR_AREAS}


def _blank():
    return {'h': 0, 'm': 0, 'f': 0, 'c': 0}


def _tally(t, pred, real):
    t['h' if pred and real else 'm' if real else 'f' if pred else 'c'] += 1


def _lead_stats(O, fc, lead, only=None, areas=None, dates=None):
    L = {'hours': 0, 'pairs': 0, 'models': {m: _blank() for m in MODELS + ['mean', 'median']}, 'rel': {}}
    hours = set()
    for tgt, rows in fc.get(lead, {}).items():
        for i, vals in enumerate(rows):
            if only is not None and i not in only:
                continue
            real = O.get((tgt, i))
            if real is None:
                continue
            ok = [v for v in vals if v is not None]
            if len(ok) < 6:
                continue
            hours.add(tgt)
            if dates is not None:
                dates.add(tgt[:10])
            L['pairs'] += 1
            for m, v in zip(MODELS, vals):
                if v is not None:
                    _tally(L['models'][m], v >= RAIN_MM, real)
            _tally(L['models']['mean'], statistics.mean(ok) >= RAIN_MM, real)
            med_pred = statistics.median(ok) >= RAIN_MM
            _tally(L['models']['median'], med_pred, real)
            if len(ok) == len(MODELS):
                k = str(sum(1 for v in ok if v >= RAIN_MM))
                r = L['rel'].setdefault(k, {'n': 0, 'r': 0})
                r['n'] += 1
                r['r'] += int(real)
            if areas is not None:
                a = areas.setdefault(AREAS[i][0], {}).setdefault(lead, {'h': 0, 'm': 0, 'f': 0, 'c': 0, 'n': 0})
                _tally(a, med_pred, real)
                a['n'] += 1
    L['hours'] = len(hours)
    return L


def score(obs, fc, now, metar=None):
    O = observed(obs)
    stats = {'updated': now.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'lead': {}, 'areas': {}, 'obs_rate': None}
    dates = set()
    if O:
        stats['obs_rate'] = round(sum(O.values()) / len(O), 3)
    for lead in LEADS:
        stats['lead'][lead] = _lead_stats(O, fc, lead, areas=stats['areas'], dates=dates)
    stats['days'] = len(dates)
    M = observed_metar(metar) if metar else {}
    if M:
        stats['metar'] = {'station': 'WADD Нгурах-Рай', 'areas': [AREAS[i][0] for i in METAR_AREAS],
                          'rate': round(sum(M.values()) / len(M), 3),
                          'lead': {lead: _lead_stats(M, fc, lead, only=METAR_AREAS) for lead in LEADS}}
    return stats


def prune(d, now, sub=False):
    lim = (now.astimezone(WITA) - dt.timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%dT%H:%M')
    return {k: v for k, v in d.items() if k >= lim}


def load(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def save(path, obj):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))


def run(data_dir, now=None, fetch_json=get_json, fetch_bytes=_get):
    now = now or dt.datetime.now(dt.timezone.utc)
    os.makedirs(data_dir, exist_ok=True)
    obs = load(os.path.join(data_dir, 'obs.json'), {})
    fc = load(os.path.join(data_dir, 'fc.json'), {l: {} for l in LEADS})
    metar = load(os.path.join(data_dir, 'metar.json'), {})
    errors = []
    try:
        obs.update(sample_radar(fetch_json, fetch_bytes))
        print('radar frames stored:', len(obs))
    except Exception as e:
        errors.append(f'radar: {e}')
    try:
        metar.update(sample_metar(fetch_json))
        print('metar reports stored:', len(metar))
    except Exception as e:
        errors.append(f'metar: {e}')
    try:
        for lead, d in sample_forecast(now, fetch_json).items():
            fc.setdefault(lead, {}).update(d)
        print('forecast stored:', {l: len(v) for l, v in fc.items()})
    except Exception as e:
        errors.append(f'forecast: {e}')
    obs = prune(obs, now)
    fc = {l: prune(v, now) for l, v in fc.items()}
    save(os.path.join(data_dir, 'obs.json'), obs)
    metar = prune(metar, now)
    save(os.path.join(data_dir, 'fc.json'), fc)
    save(os.path.join(data_dir, 'metar.json'), metar)
    stats = score(obs, fc, now, metar)
    stats['errors'] = errors[-3:]
    save(os.path.join(data_dir, 'stats.json'), stats)
    for e in errors:
        print('WARN', e, file=sys.stderr)
    return stats, errors


# ---------- самопроверка без сети ----------
def selftest():
    import tempfile
    from PIL import Image
    # геометрия тайлов: Убуд должен лежать в одном тайле с пикселем внутри 0..255
    x, y, px, py = tile_xy(-8.5069, 115.2625)
    assert 0 <= px < 256 and 0 <= py < 256 and (x, y) == (104, 67), (x, y, px, py)

    def png(alpha_at=None):
        im = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
        if alpha_at:
            for dx in range(-3, 4):
                for dy in range(-3, 4):
                    im.putpixel((alpha_at[0] + dx, alpha_at[1] + dy), (30, 100, 255, 200))
        b = io.BytesIO(); im.save(b, 'PNG'); return b.getvalue()

    ubud = tile_xy(-8.5069, 115.2625)
    now = dt.datetime(2026, 12, 13, 9, 5, tzinfo=dt.timezone.utc)  # 17:05 WITA
    base = int(dt.datetime(2026, 12, 13, 6, 0, tzinfo=dt.timezone.utc).timestamp())  # 14:00 WITA

    def ts(h, m=0):
        return int(dt.datetime(2026, 12, 13, h, m, tzinfo=WITA).timestamp())

    def fj(url):
        if 'aviationweather' in url:
            return [{'obsTime': ts(15, 30), 'wxString': None, 'rawOb': 'WADD 130730Z 27005KT 9999 FEW020 31/24 Q1010 NOSIG'},
                    {'obsTime': ts(16, 0), 'wxString': None, 'rawOb': 'WADD 130800Z 27005KT 9999 FEW020 31/24 Q1010 NOSIG'},
                    {'obsTime': ts(15, 0), 'wxString': 'VCSH'},
                    {'obsTime': ts(14, 30), 'wxString': '-RA'},
                    {'obsTime': ts(14, 0), 'wxString': 'TSRA'}]
        if 'weather-maps' in url:
            return {'host': 'https://t', 'radar': {'past': [{'time': base + 600 * k, 'path': f'/v2/radar/{k}'} for k in range(12)]}}
        # прогноз: на все часы все модели обещают 1 мм, кроме двух, у которых 0
        times = [(dt.datetime(2026, 12, 13, 0, tzinfo=WITA) + dt.timedelta(hours=h)).strftime('%Y-%m-%dT%H:00') for h in range(72)]
        loc = {'hourly': {'time': times, **{'precipitation_' + m: [0.0 if m in MODELS[:2] else 1.0] * 72 for m in MODELS}}}
        return [loc] * len(AREAS)

    def fb(url):
        if 'coverage' in url:
            return png()   # прозрачно = покрыто
        return png()       # радар пуст везде

    with tempfile.TemporaryDirectory() as d:
        st, err = run(d, now, fj, fb)
        assert not err, err
        o = load(os.path.join(d, 'obs.json'), {})
        assert len(o) == 12 and all(v == [0] * len(AREAS) for v in o.values())
        f = load(os.path.join(d, 'fc.json'), {})
        assert '2026-12-13T20:00' in f['L3'] and '2026-12-14T17:00' in f['L24'], list(f['L3'])
        # проигрываем несколько часов: цели L3 в окне радара. Кадры 14:00-15:50 -> часы 15:00 и 16:00 (бакет по концу часа).
        f['L3']['2026-12-13T15:00'] = [[1.0] * 6 + [0.0, 0.0]] * len(AREAS)
        f['L3']['2026-12-13T16:00'] = [[1.0] * 8] * len(AREAS)
        save(os.path.join(d, 'fc.json'), f)
        st = score(o, f, now)
        L = st['lead']['L3']
        assert L['hours'] == 2 and L['pairs'] == 2 * len(AREAS), L
        assert L['models']['ecmwf_ifs025']['f'] == 2 * len(AREAS) and L['models']['ecmwf_ifs025']['h'] == 0
        assert L['rel']['8']['n'] == len(AREAS) and L['rel']['8']['r'] == 0 and L['rel']['6']['n'] == len(AREAS)
        assert st['obs_rate'] == 0.0
        # радар с эхом над Убудом (район №8) во всех кадрах -> дождь был
        def fb2(url):
            if 'coverage' in url:
                return png()
            return png(alpha_at=(ubud[2], ubud[3])) if f'/{ubud[0]}/{ubud[1]}/' in url else png()
        o2 = sample_radar(fj, fb2)
        assert all(v[8] == 1 and v[0] == 0 for v in o2.values()), list(o2.values())[0]
        st2 = score(o2, f, now)
        assert st2['areas']['Убуд']['L3']['h'] == 2 and st2['areas']['Чангу']['L3']['f'] == 2, st2['areas']['Убуд']
        # метеосводки: разбор групп погоды и сверка с моделями по Куте и Джимбарану
        assert metar_rain('-RA') and metar_rain('+TSRA') and metar_rain('SHRA') and not metar_rain('VCSH') and not metar_rain(None)
        m = sample_metar(fj)
        assert m == {'2026-12-13T15:30': 0, '2026-12-13T16:00': 0, '2026-12-13T15:00': 0, '2026-12-13T14:30': 1, '2026-12-13T14:00': 1}, m
        m = {'2026-12-13T15:30': 0, '2026-12-13T15:00': 0, '2026-12-13T16:00': 1, '2026-12-13T15:50': 1}
        st3 = score(o, f, now, m)
        ML = st3['metar']['lead']['L3']
        assert ML['pairs'] == 4 and ML['models']['ecmwf_ifs025']['h'] == 2 and ML['models']['ecmwf_ifs025']['f'] == 2, ML
        assert st3['metar']['areas'] == ['Кута', 'Джимбаран']
    # бакеты: кадр 16:50 и 17:00 -> час 17:00; 17:10 -> 18:00 (осадки штампуются назад)
    assert bucket('2026-12-13T16:50') == bucket('2026-12-13T17:00') == '2026-12-13T17:00' and bucket('2026-12-13T17:10') == '2026-12-13T18:00'
    assert bucket('2026-12-13T23:30') == '2026-12-14T00:00'
    print('selftest OK')


def diag(d):
    """Разовая диагностика: как RainViewer отдаёт покрытие и эхо над Бали. Пишет d/diag.json."""
    from PIL import Image
    out = {'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}
    try:
        j = get_json('https://api.rainviewer.com/public/weather-maps.json')
    except Exception as e:  # noqa
        out['maps_error'] = repr(e)
        json.dump(out, open(os.path.join(d, 'diag.json'), 'w'), indent=1)
        return
    out['host'] = j.get('host')
    out['radar_past'] = len(j.get('radar', {}).get('past', []))
    out['radar_nowcast'] = len(j.get('radar', {}).get('nowcast', []))
    out['satellite_ir'] = len(j.get('satellite', {}).get('infrared', []))
    out['keys'] = list(j.keys())
    host, frame = j['host'], j['radar']['past'][-1]
    out['frame'] = frame
    tiles, seen = [], set()
    for n, lat, lon in AREAS:
        x, y, px, py = tile_xy(lat, lon)
        rec = {'area': n, 'tile': [x, y], 'px': [px, py]}
        for name, url in (('cov', f'https://tilecache.rainviewer.com/v2/coverage/0/256/{Z}/{x}/{y}/0/0_0.png'),
                          ('radar', f"{host}{frame['path']}/256/{Z}/{x}/{y}/2/0_0.png")):
            try:
                im = Image.open(io.BytesIO(_get(url))).convert('RGBA')
                a = im.getchannel('A')
                hist = a.histogram()
                nz = sum(hist[1:])
                top = sorted(((c, v) for v, c in enumerate(hist) if c), reverse=True)[:3]
                rec[name] = {'size': im.size, 'alpha_at_point': a.getpixel((px, py)), 'rgba_at_point': im.getpixel((px, py)),
                             'nonzero_alpha_frac': round(nz / (im.size[0] * im.size[1]), 3), 'top_alpha': top,
                             'echo_r2': a.crop((max(0, px - 2), max(0, py - 2), min(256, px + 3), min(256, py + 3))).getextrema()[1],
                             'echo_r9': a.crop((max(0, px - 9), max(0, py - 9), min(256, px + 10), min(256, py + 10))).getextrema()[1]}
            except Exception as e:  # noqa
                rec[name] = {'error': repr(e)[:160]}
        tiles.append(rec)
    out['areas'] = tiles
    json.dump(out, open(os.path.join(d, 'diag.json'), 'w'), indent=1, ensure_ascii=False, default=str)
    print('diag written')


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--selftest':
        selftest()
    elif len(sys.argv) > 2 and sys.argv[1] == '--diag':
        diag(sys.argv[2])
    else:
        d = sys.argv[1] if len(sys.argv) > 1 else 'data'
        stats, errs = run(d)
        print(json.dumps({k: stats[k] for k in ('updated', 'days', 'obs_rate')}), 'errors:', errs)
        if len(errs) >= 2:
            sys.exit(1)
