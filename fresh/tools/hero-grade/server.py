"""Hero reel grading tool: serves the site folder and bakes the chosen grades.

Run from anywhere:  python3 fresh/tools/hero-grade/server.py   (port 8849)
Open:               http://localhost:8849/tools/hero-grade/

POST /api/finalise  {clips: [{id, keep, k, place, journey, way}], strength}
  → saves decisions.json, re-encodes each kept clip with its grade into assets/mustang/hero/,
    and rewrites assets/hero-reel.json (the old one is backed up next to it).
POST /api/order     {ids: [...], clips: [{id, place, journey, way}]}
  → reorders (and re-captions, or drops) the clips already baked, without re-encoding anything.
GET  /api/status    → {state, done, total, current, error}

Finalise only re-encodes a clip when its grade changed since it was last baked (baked.json).
"""
import json, os, shutil, subprocess, sys, threading, time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.abspath(os.path.join(HERE, '..', '..'))          # fresh/
OUT = os.path.join(SITE, 'assets', 'mustang', 'hero')
REEL = os.path.join(SITE, 'assets', 'hero-reel.json')
BAKED = os.path.join(HERE, 'baked.json')   # id → {k: the intensity its file in assets/mustang/hero was baked at, enc: ENC}
PORT = int(os.environ.get('PORT', 8849))
# how the site's files are encoded. Changing it re-encodes every clip on the next Finalise.
# v2: a steady 30 fps (the phones shot 60/120 fps, variable), a keyframe every 2 s and a bitrate cap: light to stream,
# and no grey smearing in the browser (the 9 Mbps 60 fps files broke up in Chrome's decoder)
ENC = 'v2'

status = {'state': 'idle', 'done': 0, 'total': 0, 'current': '', 'error': ''}
lock = threading.Lock()


def eff(auto, k):
    """The grade at intensity k (0 = untouched, 1 = the auto grade). Same maths as the page's SVG filter."""
    m = lambda v: 1 + (v - 1) * k
    return dict(gr=m(auto['gr']), gg=m(auto['gg']), gb=m(auto['gb']), e=m(auto['gamma']), c=m(auto['contrast']), s=m(auto['sat']))


def vf(auto, k):
    g = eff(auto, k)
    if k <= 0.001:
        return "fps=30,scale=in_color_matrix=bt709:in_range=tv:out_color_matrix=bt709:out_range=tv,format=yuv420p"
    ch = lambda gain: f"clip((pow(clip(val/255*{gain:.4f},0,1),{g['e']:.4f})-0.5)*{g['c']:.4f}+0.5,0,1)*255"
    s = g['s']  # the feColorMatrix "saturate" matrix
    mix = (f"colorchannelmixer=rr={.213+.787*s:.4f}:rg={.715-.715*s:.4f}:rb={.072-.072*s:.4f}"
           f":gr={.213-.213*s:.4f}:gg={.715+.285*s:.4f}:gb={.072-.072*s:.4f}"
           f":br={.213-.213*s:.4f}:bg={.715-.715*s:.4f}:bb={.072+.928*s:.4f}")
    return (f"fps=30,scale=in_color_matrix=bt709:in_range=tv,format=rgb24,"
            f"lutrgb=r='{ch(g['gr'])}':g='{ch(g['gg'])}':b='{ch(g['gb'])}',{mix},"
            f"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p")


def load_baked():
    if os.path.exists(BAKED):
        return json.load(open(BAKED))
    # first run after the original bake: what decisions.json asked for is what was baked
    d = json.load(open(os.path.join(HERE, 'decisions.json'))) if os.path.exists(os.path.join(HERE, 'decisions.json')) else {}
    s = float(d.get('strength', 1))
    return {c['id']: float(c.get('k', 1)) * s for c in d.get('clips', []) if c.get('keep') and os.path.exists(os.path.join(OUT, c['id'] + '.webm'))}


def entry(c, d):
    return {k2: v for k2, v in dict(
        src=f"assets/mustang/hero/{c['id']}.webm", lat=c.get('lat'), lon=c.get('lon'),
        place=d.get('place') or c.get('place', ''), alt=(f"{c['alt']:,} m" if c.get('alt') else ''),
        journey=d.get('journey') or c.get('journey', ''), way=d.get('way') or c.get('way', ''),
        dur=c['dur']).items() if v not in (None, '')}


NOTE = ("Films for the brand hero, chosen, ordered and colour-graded in tools/hero-grade (decisions.json keeps each clip's "
        "intensity). Cut from the Nov 2026 Pokhara + Lower Mustang recce, tone-mapped from iPhone/Meta HDR, plus an Oct 2026 GoPro ride (h28). "
        "Each clip plays for its own length (dur, seconds); lat/lon draw the dotted line to where it was shot.")


def write_reel(reel):
    if os.path.exists(REEL):
        shutil.copy(REEL, REEL.replace('.json', f'.backup-{time.strftime("%Y%m%d-%H%M%S")}.json'))
    json.dump({'note': NOTE, 'clips': reel}, open(REEL, 'w'), indent=1, ensure_ascii=False)
    old = sorted(f for f in os.listdir(os.path.dirname(REEL)) if f.startswith('hero-reel.backup-2'))
    for f in old[:-10]:  # keep the ten most recent dated backups
        os.remove(os.path.join(os.path.dirname(REEL), f))


def bake(payload):
    clips = {c['id']: c for c in json.load(open(os.path.join(HERE, 'clips.json')))}
    chosen = [d for d in payload['clips'] if d.get('keep')]
    strength = float(payload.get('strength', 1))
    with lock:
        status.update(state='baking', done=0, total=len(chosen), current='', error='')
    os.makedirs(OUT, exist_ok=True)
    reel = []
    baked = load_baked()
    try:
        for d in chosen:
            c = clips[d['id']]
            k = max(0.0, float(d.get('k', 1))) * strength
            with lock:
                status['current'] = d['id']
            out = os.path.join(OUT, c['id'] + '.webm')
            b = baked.get(c['id'])
            if os.path.exists(out) and isinstance(b, dict) and b.get('enc') == ENC and abs(b['k'] - k) < 1e-6:  # same grade and encode as the file already there
                reel.append(entry(c, d))
                with lock:
                    status['done'] += 1
                continue
            cmd = ['ffmpeg', '-v', 'error', '-y', '-i', os.path.join(HERE, c['master']), '-t', str(c['dur']), '-vf', vf(c['auto'], k), '-an',  # no hero film runs past 8 s: dur in clips.json trims the end
                   '-c:v', 'libvpx-vp9', '-crf', '33', '-b:v', '1800k', '-maxrate', '2400k', '-bufsize', '4800k',
                   '-g', '60', '-keyint_min', '60', '-tile-columns', '2', '-row-mt', '1', '-deadline', 'good', '-cpu-used', '2',
                   '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv', out]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode:
                raise RuntimeError(f"{c['id']}: {r.stderr[-400:]}")
            baked[c['id']] = {'k': k, 'enc': ENC}
            json.dump(baked, open(BAKED, 'w'), indent=1)
            reel.append(entry(c, d))
            with lock:
                status['done'] += 1
        json.dump(baked, open(BAKED, 'w'), indent=1)
        write_reel(reel)
        with lock:
            status.update(state='done', current='')
    except Exception as e:  # report it on the page
        with lock:
            status.update(state='error', error=str(e))


class H(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=SITE, **kw)

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(b)))
        self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith('/api/status'):
            with lock:
                return self._json(200, dict(status))
        return super().do_GET()

    def do_POST(self):
        if self.path == '/api/order':
            return self.order()
        if self.path != '/api/finalise':
            return self._json(404, {'error': 'not found'})
        with lock:
            if status['state'] == 'baking':
                return self._json(409, {'error': 'already baking'})
        payload = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        json.dump(payload, open(os.path.join(HERE, 'decisions.json'), 'w'), indent=1)
        threading.Thread(target=bake, args=(payload,), daemon=True).start()
        return self._json(202, {'ok': True})

    def order(self):
        with lock:
            if status['state'] == 'baking':
                return self._json(409, {'error': 'a bake is running; save the order once it finishes'})
        payload = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        clips = {c['id']: c for c in json.load(open(os.path.join(HERE, 'clips.json')))}
        info = {c['id']: c for c in payload.get('clips', [])}
        ids = [i for i in payload.get('ids', []) if i in clips]
        missing = [i for i in ids if not os.path.exists(os.path.join(OUT, i + '.webm'))]
        if missing:
            return self._json(400, {'error': 'not baked yet: ' + ', '.join(missing) + ' (use Finalise)', 'missing': missing})
        write_reel([entry(clips[i], info.get(i, {})) for i in ids])
        dp = os.path.join(HERE, 'decisions.json')  # keep the saved decisions in the same order, with the new captions
        dec = json.load(open(dp)) if os.path.exists(dp) else {'strength': 1, 'clips': []}
        by = {c['id']: c for c in dec.get('clips', [])}
        for i in ids:
            by.setdefault(i, {'id': i, 'k': 1}).update({k: info[i][k] for k in ('place', 'journey', 'way') if k in info.get(i, {})}, keep=True)
        for i, c in by.items():
            if i not in ids:
                c['keep'] = False
        dec['clips'] = [by[i] for i in ids] + [c for i, c in by.items() if i not in ids]
        json.dump(dec, open(dp, 'w'), indent=1)
        return self._json(200, {'ok': True, 'count': len(ids)})

    def log_message(self, *a):
        pass


if __name__ == '__main__':
    print(f'Hero grading tool: http://localhost:{PORT}/tools/hero-grade/', flush=True)
    ThreadingHTTPServer(('127.0.0.1', PORT), H).serve_forever()
