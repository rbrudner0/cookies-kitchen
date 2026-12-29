"""Cookie's Kitchen. Python 3.9+, no third-party dependencies."""
import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'cookie.sqlite'
TOPIC = ROOT / '.topic'  # Legacy installations
ENV_FILE = ROOT / '.env.local'
PETS = {'cookie': 'cat', 'lily': 'dog'}
PAGE_SIZE = 25


def validate_topic(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value):
        raise ValueError('Invalid NTFY_TOPIC. Use 1–64 letters, digits, underscores or hyphens.')
    return value


def read_setting(name):
    if not ENV_FILE.exists():
        return None
    value = None
    with ENV_FILE.open(encoding='utf-8') as config:
        for line in config:
            key, sep, raw = line.partition('=')
            if key.strip() != name:
                continue
            if value is not None or not sep:
                raise ValueError(f'Use one {name} entry in .env.local.')
            raw = raw.strip()
            if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
                raw = raw[1:-1]
            value = raw
    return value


def write_setting(name, value):
    lines = []
    found = False
    if ENV_FILE.exists():
        with ENV_FILE.open(encoding='utf-8') as config:
            for line in config:
                key, sep, _ = line.partition('=')
                if sep and key.strip() == name:
                    if not found:
                        lines.append(f'{name}={value}\n')
                        found = True
                    continue
                lines.append(line)
    if not found:
        if lines and not lines[-1].endswith('\n'):
            lines[-1] += '\n'
        lines.append(f'{name}={value}\n')
    tmp = ENV_FILE.with_name(f'.{ENV_FILE.name}.{secrets.token_hex(6)}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.writelines(lines)
        os.replace(tmp, ENV_FILE)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def read_topic():
    value = read_setting('NTFY_TOPIC')
    return validate_topic(value) if value is not None else None


def ntfy_enabled(db=None):
    if db is not None:
        row = db.execute("SELECT value FROM settings WHERE key='ntfy_enabled'").fetchone()
        return row[0] != '0' if row else True
    with closing(sqlite3.connect(DB)) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='ntfy_enabled'").fetchone()
        return row[0] != '0' if row else True


def configured_zone():
    return ZoneInfo(os.getenv('COOKIE_TZ') or read_setting('COOKIE_TZ') or 'UTC')


ZONE = configured_zone()


def setup_topic():
    if ENV_FILE.exists() and read_topic() is not None:
        return
    value = (TOPIC.read_text().strip() if TOPIC.exists()
             else 'cookie-' + secrets.token_hex(16))
    validate_topic(value)
    with open(ENV_FILE, 'a', encoding='utf-8',
                       opener=lambda path, flags: os.open(path, flags, 0o600)) as config:
        if config.tell():
            config.write('\n')
        config.write('NTFY_TOPIC=' + value + '\n')


def setup():
    setup_topic()
    with closing(sqlite3.connect(DB)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        columns = {row[1] for row in db.execute('PRAGMA table_info(meals)')}
        legacy = columns == {'slot', 'fed', 'sent'}
        if legacy:
            db.execute('ALTER TABLE meals RENAME TO old_meals')
        db.execute("""CREATE TABLE IF NOT EXISTS meals (
            id INTEGER PRIMARY KEY, pet TEXT NOT NULL, slot TEXT NOT NULL,
            fed INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0, undone INTEGER)""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_meal
                      ON meals(pet, slot) WHERE undone IS NULL""")
        if legacy:
            db.execute("""INSERT INTO meals(pet, slot, fed, sent)
                          SELECT 'cookie', slot, fed, sent FROM old_meals ORDER BY fed""")
            db.execute('DROP TABLE old_meals')
        db.execute("""CREATE TABLE IF NOT EXISTS admin (
                      id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB, digest BLOB,
                      recovery_salt BLOB, recovery_digest BLOB)""")
        admin_columns = {row[1] for row in db.execute('PRAGMA table_info(admin)')}
        if 'recovery_salt' not in admin_columns:
            db.execute('ALTER TABLE admin ADD COLUMN recovery_salt BLOB')
        if 'recovery_digest' not in admin_columns:
            db.execute('ALTER TABLE admin ADD COLUMN recovery_digest BLOB')
        db.execute("""CREATE TABLE IF NOT EXISTS settings (
                      key TEXT PRIMARY KEY, value TEXT NOT NULL)""")


def household_zone(db):
    if os.getenv('COOKIE_TZ'):
        return ZONE
    row = db.execute("SELECT value FROM settings WHERE key='time_zone'").fetchone()
    return ZoneInfo(row[0]) if row else ZONE


def window(now):
    day = now.date() - timedelta(days=int(now.hour < 6))
    morning = 6 <= now.hour < 18
    start = datetime(day.year, day.month, day.day, 6 if morning else 18, tzinfo=now.tzinfo)
    return start, start + timedelta(hours=12)


def clock(dt):
    return dt.strftime('%I:%M %p').lstrip('0')


def meal(start):
    return 'Breakfast' if start.hour == 6 else 'Dinner'


def status(requested=None, pet='cookie', undo=None):
    """Apply at most one action and return a consistent snapshot for both pets."""
    if pet not in PETS:
        raise ValueError('Unknown pet')
    with closing(sqlite3.connect(DB)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        zone = household_zone(db)
        now = datetime.now(zone)
        start, end = window(now)
        slot = start.isoformat()
        if undo is not None:
            # Match the exact checkmark seen by this admin, even across a re-feed.
            change = db.execute("""UPDATE meals SET undone=?
                WHERE id=? AND pet=? AND slot=? AND undone IS NULL""",
                (int(now.timestamp()), undo, pet, slot))
            if not change.rowcount:
                return None
        elif requested == slot:
            db.execute('INSERT OR IGNORE INTO meals(pet,slot,fed) VALUES (?,?,?)',
                       (pet, slot, int(now.timestamp())))
        pets = {key: dict(fed=None, sent=False, id=None) for key in PETS}
        for key, ident, fed, sent in db.execute(
                'SELECT pet,id,fed,sent FROM meals WHERE slot=? AND undone IS NULL', (slot,)):
            pets[key] = dict(fed=clock(datetime.fromtimestamp(fed, zone)), sent=bool(sent), id=ident)
        # Preserve the original Cookie-only status fields for older clients.
        return dict(slot=slot, meal=meal(start), date=now.strftime('%A, %B %d').replace(' 0', ' '),
                    next=clock(end), seconds=int(end.timestamp() - now.timestamp()) + 1,
                    pets=pets, fed=pets['cookie']['fed'], sent=pets['cookie']['sent'],
                    ntfyEnabled=ntfy_enabled(db))


def history(pet, before=2**63-1):
    with closing(sqlite3.connect(DB)) as db:
        zone = household_zone(db)
        rows = db.execute("""SELECT id,slot,fed,undone FROM meals
            WHERE pet=? AND id<? ORDER BY id DESC LIMIT ?""",
            (pet, before, PAGE_SIZE + 1)).fetchall()

    def stamp(value):
        dt = datetime.fromtimestamp(value, zone)
        return dt.strftime('%b %d, %Y') + ' · ' + clock(dt)

    entries = [dict(meal=meal(datetime.fromisoformat(slot)), fed=stamp(fed),
                    undone=stamp(undone) if undone is not None else None)
               for _, slot, fed, undone in rows[:PAGE_SIZE]]
    return dict(entries=entries, before=rows[PAGE_SIZE-1][0] if len(rows) > PAGE_SIZE else None)


def publish_to(topic, message, title, tags=''):
    topic = validate_topic(topic)
    url = 'https://ntfy.sh/' + topic
    headers = {'Title': title}
    if tags:
        headers['Tags'] = tags
    req = urllib.request.Request(url, data=message.encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=8) as response:
        if response.status != 200:
            raise OSError('Publish failed')


def publish(message, pet):
    topic = read_topic()
    if not topic:
        raise ValueError('Missing NTFY_TOPIC in .env.local')
    publish_to(topic, message, pet.title() + ' Fed!', PETS[pet])


def deliver():
    with closing(sqlite3.connect(DB)) as db:
        if not ntfy_enabled(db):
            return
        zone = household_zone(db)
        rows = db.execute('SELECT id,pet,fed FROM meals WHERE sent=0 AND undone IS NULL ORDER BY fed').fetchall()
        for ident, pet, stamp in rows:
            if not db.execute('SELECT 1 FROM meals WHERE id=? AND undone IS NULL', (ident,)).fetchone():
                continue
            fed = datetime.fromtimestamp(stamp, zone)
            _, end = window(fed)
            message = '%s was fed on %s at %s.' % (pet.title(), fed.strftime('%b %d'), clock(fed))
            if time.time() < end.timestamp():
                message += ' Please wait until ' + clock(end) + ' to feed again.'
            publish(message, pet)
            with db:
                db.execute('UPDATE meals SET sent=1 WHERE id=?', (ident,))


def worker():
    while True:
        try:
            deliver()
        except Exception as exc:
            print('Alert pending, retrying in 30 seconds.', type(exc).__name__, flush=True)
            time.sleep(30)
        else:
            time.sleep(1)


SESSION_SECONDS = 300
auth_lock = threading.Lock()
sessions = {}
failures = {}


def digest(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 600_000)


def password_record(password):
    if not isinstance(password, str) or len(password.strip()) < 12 or len(password.encode()) > 1024:
        raise ValueError('Use at least 12 characters and at most 1024 bytes.')
    salt = secrets.token_bytes(16)
    return salt, digest(password, salt)


def generate_recovery_code():
    raw = secrets.token_hex(8).upper()
    return '-'.join(raw[i:i + 4] for i in range(0, 16, 4))


def normalize_recovery_code(value):
    if not isinstance(value, str):
        raise ValueError('Enter your recovery code.')
    cleaned = re.sub(r'[\s-]+', '', value).upper()
    if not cleaned or len(cleaned) > 64:
        raise ValueError('Enter your recovery code.')
    return cleaned


def recovery_record(code):
    normalized = normalize_recovery_code(code)
    salt = secrets.token_bytes(16)
    return salt, digest(normalized, salt)


def set_password(password, with_recovery=False):
    pw_salt, pw_digest = password_record(password)
    code = generate_recovery_code() if with_recovery else None
    rec_salt, rec_digest = recovery_record(code) if code else (None, None)
    with closing(sqlite3.connect(DB)) as db, db:
        db.execute(
            'INSERT OR REPLACE INTO admin(id,salt,digest,recovery_salt,recovery_digest) VALUES (1,?,?,?,?)',
            (pw_salt, pw_digest, rec_salt, rec_digest),
        )
    return code


def regenerate_recovery_code():
    code = generate_recovery_code()
    rec_salt, rec_digest = recovery_record(code)
    with closing(sqlite3.connect(DB)) as db, db:
        change = db.execute('UPDATE admin SET recovery_salt=?, recovery_digest=? WHERE id=1',
                            (rec_salt, rec_digest))
        if not change.rowcount:
            return None
    return code


def reset_password_with_recovery(address, code, new_password):
    with auth_lock, closing(sqlite3.connect(DB)) as db:
        now = time.monotonic()
        for cache in (failures, sessions):
            for key in list(cache):
                if cache[key][0] <= now:
                    del cache[key]
        until, attempts = failures.get(address, (now + 60, 0))
        if attempts >= 5:
            return 429, {'error': 'Too many attempts. Try again in a minute.'}
        row = db.execute('SELECT recovery_salt,recovery_digest FROM admin WHERE id=1').fetchone()
        if not row:
            return 503, {'error': 'Open Cookie’s Kitchen on the server and select Set up Admin.'}
        if not row[0] or not row[1]:
            return 400, {'error': 'No recovery code is set. Reset the password on the server using --set-admin-password.'}
        try:
            normalized = normalize_recovery_code(code)
        except ValueError as exc:
            return 400, {'error': str(exc)}
        if not hmac.compare_digest(digest(normalized, row[0]), row[1]):
            failures[address] = (until, attempts + 1)
            return 401, {'error': 'Incorrect recovery code.'}
        try:
            pw_salt, pw_digest = password_record(new_password)
        except ValueError as exc:
            return 400, {'error': str(exc)}
        new_code = generate_recovery_code()
        rec_salt, rec_digest = recovery_record(new_code)
        with db:
            db.execute(
                'UPDATE admin SET salt=?, digest=?, recovery_salt=?, recovery_digest=? WHERE id=1',
                (pw_salt, pw_digest, rec_salt, rec_digest),
            )
        failures.pop(address, None)
        sessions.clear()
        return 200, {'recoveryCode': new_code}


def admin_configured():
    with closing(sqlite3.connect(DB)) as db:
        return db.execute('SELECT 1 FROM admin WHERE id=1').fetchone() is not None


def enroll_admin(password, time_zone, ntfy_on=True, ntfy_topic=None):
    if not isinstance(time_zone, str) or not time_zone or len(time_zone) > 128:
        raise ValueError('Choose a time zone.')
    if os.getenv('COOKIE_TZ') and time_zone != ZONE.key:
        raise ValueError('The server’s COOKIE_TZ setting controls the time zone.')
    try:
        zone = ZoneInfo(time_zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError('Choose a time zone from the list.') from None
    if not isinstance(ntfy_on, bool):
        raise ValueError('Invalid ntfy setting.')
    validated_topic = None
    if ntfy_topic is not None:
        if not isinstance(ntfy_topic, str):
            raise ValueError('Invalid NTFY_TOPIC.')
        validated_topic = validate_topic(ntfy_topic.strip())
    pw_salt, pw_digest = password_record(password)
    recovery_code = generate_recovery_code()
    rec_salt, rec_digest = recovery_record(recovery_code)

    with closing(sqlite3.connect(DB)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM admin WHERE id=1').fetchone():
            return None
        db.execute(
            'INSERT INTO admin(id,salt,digest,recovery_salt,recovery_digest) VALUES (1,?,?,?,?)',
            (pw_salt, pw_digest, rec_salt, rec_digest),
        )
        # Meals can be logged before setup. Keep the latest active feeding in
        # the selected window checked, preserving the original ID and alert state.
        if zone != household_zone(db):
            start, end = window(datetime.now(zone))
            for pet in PETS:
                db.execute("""UPDATE OR IGNORE meals SET slot=? WHERE id=(
                    SELECT id FROM meals
                    WHERE pet=? AND undone IS NULL AND fed>=? AND fed<?
                    ORDER BY fed DESC, id DESC LIMIT 1)""",
                    (start.isoformat(), pet, start.timestamp(), end.timestamp()))
        db.execute("INSERT OR REPLACE INTO settings VALUES ('time_zone',?)", (zone.key,))
        db.execute("INSERT OR REPLACE INTO settings VALUES ('ntfy_enabled',?)", ('1' if ntfy_on else '0',))
        if validated_topic is not None:
            write_setting('NTFY_TOPIC', validated_topic)
    return recovery_code


def login(address, password):
    with auth_lock, closing(sqlite3.connect(DB)) as db:
        now = time.monotonic()
        for cache in (failures, sessions):
            for key in list(cache):
                if cache[key][0] <= now:
                    del cache[key]
        until, attempts = failures.get(address, (now + 60, 0))
        if attempts >= 5:
            return 429, {'error': 'Too many attempts. Try again in a minute.'}
        row = db.execute('SELECT salt,digest FROM admin').fetchone()
        if not row:
            return 503, {'error': 'Open Cookie’s Kitchen on the server and select Set up Admin.'}
        if not hmac.compare_digest(digest(password, row[0]), row[1]):
            failures[address] = (until, attempts + 1)
            return 401, {'error': 'Incorrect password.'}
        failures.pop(address, None)
        token = secrets.token_urlsafe(32)
        sessions[token] = (now + SESSION_SECONDS, row[0])
        return 200, dict(token=token, seconds=SESSION_SECONDS)


def authorized(token):
    with auth_lock:
        expires, salt = sessions.get(token, (0, None))
        if expires <= time.monotonic():
            sessions.pop(token, None)
            return False
        with closing(sqlite3.connect(DB)) as db:
            return db.execute('SELECT 1 FROM admin WHERE salt=?', (salt,)).fetchone() is not None


class Handler(BaseHTTPRequestHandler):
    def local_browser(self):
        # Check the Host as well as the peer so remote sites cannot claim local setup.
        if getattr(self.server, 'behind_caddy', False) or self.client_address[0] != '127.0.0.1':
            return False
        port = self.server.server_port
        return self.headers.get_all('Host') in ([f'localhost:{port}'], [f'127.0.0.1:{port}'])

    def admin_allowed(self):
        if not getattr(self.server, 'behind_caddy', False):
            return self.local_browser()
        return (self.client_address[0] == '127.0.0.1'
                and self.headers.get_all('X-Forwarded-Proto') == ['https'])

    def login_address(self):
        peer = self.client_address[0]
        if getattr(self.server, 'behind_caddy', False) and peer == '127.0.0.1':
            # The bundled Caddyfile uses Caddy's default: replace client-supplied forwarding headers.
            forwarded = self.headers.get_all('X-Forwarded-For', [])
            if len(forwarded) == 1:
                try:
                    return str(ip_address(forwarded[0]))
                except ValueError:
                    pass
        return peer

    def reply(self, data, code=200, kind='application/json'):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', kind + '; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/':
            page = (ROOT / 'index.html').read_bytes()
            if not self.admin_allowed():
                page = page.replace(b'<button id="admin">', b'<button id="admin" hidden>', 1)
            elif self.local_browser() and not admin_configured():
                page = page.replace(b'<button id="admin">', b'<button id="admin" data-setup>', 1)
                page = page.replace(b'<span id="adminText">Admin</span>',
                                    b'<span id="adminText">Set up Admin</span>', 1)
            self.reply(page, kind='text/html')
        elif self.path == '/status':
            self.reply(status())
        elif self.path in ('/setup', '/setup/time-zones'):
            if not self.local_browser() or admin_configured():
                return self.send_error(404)
            if self.path == '/setup':
                return self.reply((ROOT / 'setup.html').read_bytes(), kind='text/html')
            locked = bool(os.getenv('COOKIE_TZ'))
            configured = locked or bool(read_setting('COOKIE_TZ'))
            self.reply({'timeZones': sorted(available_timezones() | {ZONE.key}),
                        'default': ZONE.key if configured else None, 'locked': locked,
                        'ntfyTopic': read_topic() or '', 'ntfyEnabled': ntfy_enabled()})
        else:
            self.send_error(404)

    def check_local_setup_post(self):
        if not self.local_browser():
            self.send_error(404)
            return False
        origin = 'http://' + self.headers['Host']
        if (self.headers.get_all('Origin') != [origin]
                or self.headers.get_content_type() != 'application/json'):
            self.reply({'error': 'Open the setup page on the server.'}, 403)
            return False
        if admin_configured():
            self.reply({'error': 'Admin has already been set up.'}, 409)
            return False
        return True

    def post_test_ntfy(self):
        if not self.check_local_setup_post():
            return
        with auth_lock:
            now = time.monotonic()
            key = ('ntfy', self.client_address[0])
            until, attempts = failures.get(key, (now + 60, 0))
            if until <= now:
                until, attempts = now + 60, 0
            if attempts >= 5:
                return self.reply({'error': 'Too many test alerts. Try again in a minute.'}, 429)
            failures[key] = (until, attempts + 1)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 1024:
                raise ValueError('Invalid test request.')
            data = json.loads(self.rfile.read(size).decode())
            if not isinstance(data, dict):
                raise ValueError('Invalid test request.')
            topic = data.get('topic')
            if not isinstance(topic, str):
                raise ValueError('Enter a valid ntfy topic.')
            topic = validate_topic(topic.strip())
        except (json.JSONDecodeError, UnicodeError):
            return self.reply({'error': 'Invalid test request.'}, 400)
        except ValueError as exc:
            return self.reply({'error': str(exc)}, 400)
        try:
            publish_to(topic, 'Test alert from Cookie’s Kitchen. Phone notifications are working.',
                       'Cookie’s Kitchen Test', 'white_check_mark')
        except Exception:
            return self.reply({'error': 'Could not send test notification. Check your connection and topic.'}, 502)
        self.reply({'ok': True})

    def post_setup(self):
        if not self.check_local_setup_post():
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 8192:
                raise ValueError('Invalid setup request.')
            data = json.loads(self.rfile.read(size).decode())
            if not isinstance(data, dict):
                raise ValueError('Invalid setup request.')
            ntfy_on = data.get('ntfyEnabled', True)
            ntfy_topic = data.get('ntfyTopic') if ntfy_on else None
            recovery_code = enroll_admin(data.get('password'), data.get('timeZone'),
                                         ntfy_on=ntfy_on, ntfy_topic=ntfy_topic)
        except (json.JSONDecodeError, UnicodeError):
            return self.reply({'error': 'Invalid setup request.'}, 400)
        except ValueError as exc:
            return self.reply({'error': str(exc)}, 400)
        if not recovery_code:
            return self.reply({'error': 'Admin has already been set up.'}, 409)
        self.reply({'recoveryCode': recovery_code}, 201)

    def do_POST(self):
        if self.path == '/setup':
            return self.post_setup()
        if self.path == '/setup/test-ntfy':
            return self.post_test_ntfy()
        if self.path.startswith('/admin/') and not self.admin_allowed():
            return self.reply({'error': 'Open Cookie’s Kitchen on the server or use its HTTPS address.'}, 403)
        action = self.headers.get('X-Cookie-Action')
        parts = self.path.split('/')
        try:
            max_size = 8192 if self.path == '/admin/recover' else 1024
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= max_size:
                raise ValueError
            body = self.rfile.read(size).decode()
            if action == 'feed' and self.path in ('/feed', '/feed/cookie', '/feed/lily'):
                return self.reply(status(body, parts[2] if len(parts) == 3 else 'cookie'))
            if action != 'admin' or not self.path.startswith('/admin/'):
                return self.send_error(403)
            if self.path == '/admin/login':
                code, result = login(self.login_address(), body)
                return self.reply(result, code)
            if self.path == '/admin/recover':
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    return self.reply({'error': 'Invalid recovery request.'}, 400)
                if not isinstance(data, dict):
                    return self.reply({'error': 'Invalid recovery request.'}, 400)
                code, result = reset_password_with_recovery(
                    self.login_address(), data.get('recoveryCode'), data.get('newPassword')
                )
                return self.reply(result, code)
            token = self.headers.get('X-Admin-Token', '')
            if self.path == '/admin/logout':
                with auth_lock:
                    sessions.pop(token, None)
                return self.reply({})
            if not authorized(token):
                return self.reply({'error': 'Unlock Admin again.'}, 401)
            if self.path == '/admin/recovery-code':
                code = regenerate_recovery_code()
                if not code:
                    return self.reply({'error': 'Admin is not set up.'}, 503)
                return self.reply({'recoveryCode': code})
            if len(parts) != 4 or parts[3] not in PETS:
                return self.send_error(404)
            if parts[2] == 'log' and body == 'latest':
                return self.reply(history(parts[3]))
            number = int(body)
            if not 0 < number <= 2**63-1:
                raise ValueError
            if parts[2] == 'log':
                return self.reply(history(parts[3], number))
            if parts[2] == 'undo':
                result = status(pet=parts[3], undo=number)
                if result is None:
                    return self.reply({'error': 'This meal changed. Check the latest status.'}, 409)
                return self.reply(result)
            self.send_error(404)
        except ValueError:
            self.send_error(400)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--set-admin-password', action='store_true')
    parser.add_argument('--behind-caddy', action='store_true',
                        help='Listen on 127.0.0.1:8766 and require HTTPS for admin requests.')
    args = parser.parse_args()
    os.umask(0o077)
    setup()
    if args.set_admin_password:
        password = getpass.getpass('New admin password (at least 12 characters): ')
        if password != getpass.getpass('Confirm password: '):
            raise SystemExit('Passwords did not match. No password changed.')
        try:
            recovery_code = set_password(password, with_recovery=True)
        except ValueError as exc:
            raise SystemExit(str(exc))
        print('Admin password updated.')
        print('New recovery code (save this in your password manager): ' + recovery_code)
        raise SystemExit(0)
    address = ('127.0.0.1', 8766) if args.behind_caddy else (os.getenv('COOKIE_HOST', ''), 8765)
    server = ThreadingHTTPServer(address, Handler)
    server.behind_caddy = args.behind_caddy
    print('Subscribe in ntfy using the NTFY_TOPIC value in .env.local.', flush=True)
    if args.behind_caddy:
        print('Listening for Caddy on 127.0.0.1:8766.', flush=True)
    else:
        print('On this server, open http://localhost:8765 for Admin and initial setup.', flush=True)
        print('Open http://<server-LAN-IP>:8765.', flush=True)
    threading.Thread(target=worker, daemon=True).start()
    print('Press Ctrl+C in this terminal to stop Cookie’s Kitchen.', flush=True)
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print('\nCookie’s Kitchen stopped.', flush=True)
