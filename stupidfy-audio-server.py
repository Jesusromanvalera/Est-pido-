#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
STUPIDFY · servidor propio de audio de YouTube  (versión 1.0, para STUPIDFY 5.6)

Qué hace
    Recibe el identificador de un vídeo de YouTube, saca SOLO la pista de audio con yt-dlp, la guarda en una carpeta de caché
    y la sirve por HTTP con soporte de «Range» (lo que necesita Safari para reproducir y avanzar). Sin vídeo, sin anuncios,
    y suena con la pantalla bloqueada porque es un audio normal. También permite descargar canciones de YouTube a la app.

Qué necesita
    Python 3.8 o superior  +  yt-dlp  (pip install -U yt-dlp)  — nada más (no hace falta ffmpeg).
    Una dirección HTTPS para llegar a él desde el iPhone (Cloudflare Tunnel o Tailscale; mira LEEME-SERVIDOR.txt).

Cómo se usa
    python3 stupidfy-audio-server.py                 # escucha en 127.0.0.1:8787 y muestra tu CLAVE
    python3 stupidfy-audio-server.py --selftest      # descarga un vídeo de prueba y comprueba que todo funciona

Rutas (todas con ?key=TU_CLAVE o cabecera X-Api-Key, salvo /health sin clave)
    GET /health              estado: {ok, v, ytdlp, auth, keyOk, cache}
    GET /audio/<id>          el audio del vídeo <id> (11 caracteres). Admite Range, HEAD y descarga completa
    GET /warm/<id>           lo prepara en segundo plano (para que la siguiente canción empiece al instante)

Uso personal. Descargar contenido de YouTube puede ir contra sus condiciones de uso: úsalo con lo que tengas derecho a oír.
"""
import argparse, hmac, json, os, re, secrets, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

VERSION = '1.0'
ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
EXTS = {'.m4a': 'audio/mp4', '.mp4': 'audio/mp4', '.mp3': 'audio/mpeg', '.aac': 'audio/aac', '.webm': 'audio/webm', '.opus': 'audio/ogg', '.ogg': 'audio/ogg'}
FAIL_TTL = 45          # segundos que se recuerda un fallo (para no machacar a YouTube con reintentos)
DL_TIMEOUT = 240       # segundos máximos que una petición espera a que acabe la descarga


class Fail(Exception):
    def __init__(self, code, status, msg):
        Exception.__init__(self, msg)
        self.code, self.status, self.msg = code, status, msg


def classify(text):
    m = (text or '').lower()
    if re.search(r'confirm your age|age[- ]restrict|age verification|inappropriate for some users', m):
        return Fail('age', 403, 'El vídeo tiene restricción de edad: hace falta --cookies cookies.txt de una cuenta que pueda verlo.')
    if 'not a bot' in m or ('sign in' in m and ('confirm' in m or 'cookies' in m)):
        return Fail('bot', 503, 'YouTube pide iniciar sesión desde la IP de este servidor (suele pasar en servidores de internet). Usa un ordenador de casa o pasa --cookies cookies.txt.')
    if 'private video' in m or 'video unavailable' in m or 'has been removed' in m or 'does not exist' in m or 'terminated' in m or 'is not available' in m:
        return Fail('unavailable', 404, 'El vídeo no está disponible (privado, borrado o no existe).')
    if 'is live' in m or 'live event' in m or 'premiere' in m:
        return Fail('live', 422, 'Es un directo o un estreno: aún no se puede sacar su audio.')
    if 'larger than' in m or 'max-filesize' in m or 'too large' in m:
        return Fail('toobig', 413, 'El audio es más grande que el límite del servidor (--max-file-mb).')
    if 'blocked' in m or 'copyright' in m or 'country' in m:
        return Fail('blocked', 451, 'YouTube bloquea este vídeo en el país del servidor.')
    return Fail('fail', 502, 'yt-dlp no pudo sacar el audio. Actualízalo (pip install -U yt-dlp): YouTube cambia a menudo.')


class Store:
    """Caché en disco + descargas con yt-dlp (una sola descarga por vídeo aunque lleguen varias peticiones a la vez)."""

    def __init__(self, cache, max_bytes, max_file, slots, cookies):
        self.cache, self.max_bytes, self.max_file, self.cookies = cache, max_bytes, max_file, cookies
        self.lock = threading.Lock()
        self.inflight, self.fails = {}, {}
        self.sem = threading.Semaphore(max(1, slots))
        os.makedirs(cache, exist_ok=True)
        self.sweep_partials()

    def sweep_partials(self):
        try:
            for n in os.listdir(self.cache):
                if n.endswith(('.part', '.ytdl', '.temp')) or n.startswith('.'):
                    try:
                        os.remove(os.path.join(self.cache, n))
                    except OSError:
                        pass
        except OSError:
            pass

    def find(self, vid):
        for ext in EXTS:
            p = os.path.join(self.cache, vid + ext)
            try:
                if os.path.getsize(p) > 0:
                    return p
            except OSError:
                pass
        return None

    def files(self):
        out = []
        try:
            for n in os.listdir(self.cache):
                if os.path.splitext(n)[1].lower() in EXTS:
                    p = os.path.join(self.cache, n)
                    try:
                        st = os.stat(p)
                        out.append((p, st.st_size, st.st_mtime))
                    except OSError:
                        pass
        except OSError:
            pass
        return out

    def stats(self):
        f = self.files()
        return {'files': len(f), 'bytes': sum(x[1] for x in f)}

    def touch(self, p):
        try:
            os.utime(p, None)
        except OSError:
            pass

    def trim(self, keep=None):
        files = sorted(self.files(), key=lambda x: x[2])
        total = sum(x[1] for x in files)
        for p, size, _ in files:
            if total <= self.max_bytes:
                break
            if p == keep:
                continue
            try:
                os.remove(p)
                total -= size
            except OSError:
                pass

    def ensure(self, vid):
        p = self.find(vid)
        if p:
            self.touch(p)
            return p
        f = self.fails.get(vid)
        if f and time.time() - f[0] < FAIL_TTL:
            raise Fail(f[1], f[2], f[3])
        with self.lock:
            ev = self.inflight.get(vid)
            mine = ev is None
            if mine:
                ev = self.inflight[vid] = threading.Event()
        if not mine:
            ev.wait(DL_TIMEOUT)
            p = self.find(vid)
            if p:
                return p
            f = self.fails.get(vid)
            if f:
                raise Fail(f[1], f[2], f[3])
            raise Fail('timeout', 504, 'La descarga tardó demasiado.')
        try:
            with self.sem:
                p = self.find(vid) or self.download(vid)
            self.trim(keep=p)
            return p
        except Fail as e:
            self.fails[vid] = (time.time(), e.code, e.status, e.msg)
            raise
        finally:
            with self.lock:
                self.inflight.pop(vid, None)
            ev.set()

    def download(self, vid):
        try:
            import yt_dlp
        except Exception:
            raise Fail('noytdlp', 500, 'yt-dlp no está instalado en el servidor (pip install -U yt-dlp).')
        opts = {
            'format': 'bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best',
            'outtmpl': os.path.join(self.cache, '%(id)s.%(ext)s'),
            'noplaylist': True, 'quiet': True, 'no_warnings': True, 'noprogress': True,
            'socket_timeout': 20, 'retries': 3, 'fragment_retries': 3, 'concurrent_fragment_downloads': 4,
            'restrictfilenames': True, 'overwrites': False, 'max_filesize': self.max_file,
        }
        if self.cookies:
            opts['cookiefile'] = self.cookies
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download(['https://www.youtube.com/watch?v=' + vid])
        except Exception as e:
            self.sweep_partials()
            raise classify(str(e))
        p = self.find(vid)
        if not p:
            self.sweep_partials()
            raise Fail('toobig' if self.max_file else 'fail', 413 if self.max_file else 502, 'No se obtuvo ningún audio (¿supera el límite de tamaño?).')
        return p


def ytdlp_version():
    try:
        import yt_dlp
        try:
            from yt_dlp.version import __version__ as v
            return str(v)
        except Exception:
            return str(getattr(yt_dlp, '__version__', 'desconocida'))
    except Exception:
        return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    server_version = 'StupidfyAudio/' + VERSION

    def log_message(self, fmt, *args):
        pass

    def log_request(self, code='-', size='-'):
        path = urlparse(self.path).path
        sys.stderr.write('%s  %-4s %s  ->  %s\n' % (time.strftime('%H:%M:%S'), self.command, path, code))

    # ---- utilidades ----
    def cors(self):
        origin = self.headers.get('Origin')
        allow = self.server.origin
        if allow == '*':
            self.send_header('Access-Control-Allow-Origin', '*')
        elif origin and origin in allow.split(','):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
        self.send_header('Access-Control-Expose-Headers', 'Content-Length, Content-Range, Accept-Ranges, Content-Type')

    def json(self, status, obj, head=False):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.cors()
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def authed(self, q):
        key = self.server.key
        if not key:
            return True
        got = (q.get('key') or [''])[0] or self.headers.get('X-Api-Key', '')
        return hmac.compare_digest(got.encode('utf-8'), key.encode('utf-8'))

    def deny(self, head=False):
        time.sleep(0.4)      # frena los intentos de adivinar la clave
        self.json(401, {'ok': False, 'code': 'key', 'error': 'Clave incorrecta o ausente.'}, head)

    # ---- métodos ----
    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.send_header('Access-Control-Allow-Methods', 'GET, HEAD, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Range, X-Api-Key, Content-Type')
        self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Access-Control-Max-Age', '86400')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_HEAD(self):
        self.route(True)

    def do_GET(self):
        self.route(False)

    def route(self, head):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        parts = [p for p in u.path.split('/') if p]
        srv = self.server
        if not parts:
            body = ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                    '<title>STUPIDFY audio</title><body style="font:16px system-ui;margin:40px"><h2>STUPIDFY · servidor de audio</h2>'
                    '<p>Funcionando (v%s). Copia esta dirección y tu clave en STUPIDFY → Ajustes → YouTube.</p>' % VERSION).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if parts == ['health']:
            has = 'key' in q or 'X-Api-Key' in self.headers
            self.json(200, {'ok': True, 'name': 'stupidfy-audio', 'v': VERSION, 'ytdlp': ytdlp_version(), 'auth': bool(srv.key),
                            'keyOk': (self.authed(q) if has else None), 'cache': srv.store.stats()}, head)
            return
        if len(parts) == 2 and parts[0] in ('audio', 'warm'):
            vid = parts[1]
            if not self.authed(q):
                return self.deny(head)
            if not ID_RE.match(vid):
                return self.json(400, {'ok': False, 'code': 'badid', 'error': 'Identificador de vídeo no válido.'}, head)
            if parts[0] == 'warm':
                ready = bool(srv.store.find(vid))
                if not ready:
                    def bg():
                        try:
                            srv.store.ensure(vid)
                        except Exception:
                            pass
                    threading.Thread(target=bg, daemon=True).start()
                return self.json(200 if ready else 202, {'ok': True, 'state': 'ready' if ready else 'queued'}, head)
            try:
                path = srv.store.ensure(vid)
            except Fail as e:
                return self.json(e.status, {'ok': False, 'code': e.code, 'error': e.msg}, head)
            except Exception as e:
                return self.json(500, {'ok': False, 'code': 'fail', 'error': 'Error interno: %s' % e}, head)
            return self.file(path, head)
        self.json(404, {'ok': False, 'code': 'notfound', 'error': 'Ruta desconocida.'}, head)

    def file(self, path, head):
        try:
            size = os.path.getsize(path)
        except OSError:
            return self.json(404, {'ok': False, 'code': 'notfound', 'error': 'El archivo ya no está.'}, head)
        ctype = EXTS.get(os.path.splitext(path)[1].lower(), 'application/octet-stream')
        start, end, status = 0, size - 1, 200
        rng = (self.headers.get('Range') or '').strip()
        m = re.match(r'^bytes=(\d*)-(\d*)$', rng)
        if m and (m.group(1) or m.group(2)):
            a, b = m.group(1), m.group(2)
            if a == '':
                n = int(b)
                start, end = max(0, size - n), size - 1
                if n == 0:
                    start = size
            else:
                start = int(a)
                end = min(int(b), size - 1) if b else size - 1
            if start >= size or start > end:
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */%d' % size)
                self.send_header('Content-Length', '0')
                self.cors()
                self.end_headers()
                return
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(length))
        if status == 206:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        self.send_header('Cache-Control', 'private, max-age=3600')
        self.cors()
        self.end_headers()
        if head:
            return
        try:
            with open(path, 'rb') as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def load_key(args):
    if args.no_key:
        return ''
    if args.key:
        return args.key.strip()
    if os.environ.get('STUPIDFY_KEY'):
        return os.environ['STUPIDFY_KEY'].strip()
    kf = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'stupidfy-key.txt')
    try:
        with open(kf, 'r', encoding='utf-8') as f:
            k = f.read().strip()
        if k:
            return k
    except OSError:
        pass
    k = secrets.token_urlsafe(24)
    try:
        with open(kf, 'w', encoding='utf-8') as f:
            f.write(k + '\n')
        os.chmod(kf, 0o600)
    except OSError:
        pass
    return k


def main(argv=None):
    ap = argparse.ArgumentParser(description='Servidor propio de audio de YouTube para STUPIDFY')
    ap.add_argument('--host', default='127.0.0.1', help='dirección en la que escucha (por defecto solo este equipo; el túnel se conecta a ella)')
    ap.add_argument('--port', type=int, default=8787)
    ap.add_argument('--key', default='', help='clave de acceso (si no, se crea una y se guarda en stupidfy-key.txt)')
    ap.add_argument('--no-key', action='store_true', help='sin clave (solo para pruebas en una red de confianza)')
    ap.add_argument('--cache', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cache'), help='carpeta de la caché de audio')
    ap.add_argument('--max-cache-mb', type=int, default=1500, help='tamaño máximo de la caché; se borra lo más antiguo')
    ap.add_argument('--max-file-mb', type=int, default=200, help='tamaño máximo de un audio')
    ap.add_argument('--slots', type=int, default=2, help='descargas simultáneas')
    ap.add_argument('--cookies', default='', help='archivo cookies.txt de YouTube (para vídeos con edad o si pide iniciar sesión)')
    ap.add_argument('--origin', default='*', help='origen(es) permitidos por CORS, separados por comas (por defecto cualquiera: la clave protege el acceso)')
    ap.add_argument('--selftest', action='store_true', help='descarga un vídeo de prueba y comprueba el servidor')
    ap.add_argument('--version', action='store_true')
    a = ap.parse_args(argv)
    if a.version:
        print('stupidfy-audio-server', VERSION, '· yt-dlp', ytdlp_version() or 'NO INSTALADO')
        return 0
    store = Store(a.cache, a.max_cache_mb * 1048576, a.max_file_mb * 1048576, a.slots, a.cookies or None)
    key = load_key(a)
    if a.selftest:
        v = ytdlp_version()
        print('yt-dlp:', v or 'NO INSTALADO  →  pip install -U yt-dlp')
        if not v:
            return 1
        try:
            p = store.ensure('jNQXAC9IVRw')
            print('Descarga de prueba correcta: %s (%d bytes)' % (os.path.basename(p), os.path.getsize(p)))
            return 0
        except Fail as e:
            print('Falló la descarga de prueba [%s]: %s' % (e.code, e.msg))
            return 1
    srv = Server((a.host, a.port), Handler)
    srv.store, srv.key, srv.origin = store, key, a.origin
    print('STUPIDFY · servidor de audio v%s  ·  yt-dlp %s' % (VERSION, ytdlp_version() or 'NO INSTALADO (pip install -U yt-dlp)'))
    print('Escuchando en http://%s:%d   ·   caché: %s (máx. %d MB)' % (a.host, a.port, a.cache, a.max_cache_mb))
    print('CLAVE: %s' % (key if key else '(sin clave)'))
    print('En STUPIDFY → Ajustes → YouTube → Servidor propio: pon tu dirección https y esta clave. Ctrl+C para parar.')
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\nParado.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
