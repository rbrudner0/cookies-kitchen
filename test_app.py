from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.message import Message
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import app


class Meals(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paths = patch.multiple(app, DB=Path(tmp.name)/'db', TOPIC=Path(tmp.name)/'topic',
                               ENV_FILE=Path(tmp.name)/'.env.local')
        paths.start()
        self.addCleanup(paths.stop)
        app.setup()

    def test_boundaries(self):
        for h, m, day, start in [(5,59,1,18),(6,0,2,6),(17,59,2,6),(18,0,2,18),(0,0,1,18)]:
            a,b = app.window(datetime(2026,1,2,h,m,tzinfo=app.ZONE))
            self.assertEqual((a.day,a.hour,b.hour),(day,start,24-start))

    def test_concurrent_feeds(self):
        slot = app.status()['slot']
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(app.status,[slot]*16))
        self.assertTrue(all(r['fed'] for r in results))
        app.setup()
        with patch('app.publish') as send:
            app.deliver()
            app.deliver()
            send.assert_called_once()
        self.assertTrue(app.status()['sent'])

    def test_stale(self):
        self.assertIsNone(app.status('old')['fed'])

    def test_retry(self):
        app.status(app.status()['slot'])
        with patch('app.publish',side_effect=OSError):
            self.assertRaises(OSError,app.deliver)
        self.assertTrue(app.status()['fed'])
        self.assertFalse(app.status()['sent'])
        with patch('app.urllib.request.urlopen') as post:
            post.return_value.__enter__.return_value.status = 200
            app.deliver()
            req = post.call_args.args[0]
            self.assertEqual(req.full_url,'https://ntfy.sh/'+app.read_topic())
            self.assertIn(b'Cookie was fed', req.data)
        self.assertTrue(app.status()['sent'])

    def test_http(self):
        from io import BytesIO
        from unittest.mock import Mock
        import json

        def request(data):
            sock = Mock()
            sock.makefile.return_value = BytesIO(data)
            out = BytesIO()
            sock.sendall.side_effect = out.write
            app.Handler(sock, ('localhost', 1234), None)
            return out.getvalue().split(b'\r\n\r\n', 1)[1]

        self.assertIn(b'I fed Cookie',request(b'GET / HTTP/1.0\r\n\r\n'))
        slot = json.loads(request(b'GET /status HTTP/1.0\r\n\r\n'))['slot'].encode()
        payload = b'POST /feed HTTP/1.0\r\nX-Cookie-Action: feed\r\nContent-Length: %d\r\n\r\n%s' % (len(slot), slot)
        self.assertTrue(json.loads(request(payload))['fed'])

    def test_legacy_upgrade_is_idempotent(self):
        from contextlib import closing
        import sqlite3
        slot = app.status()['slot']
        topic = app.read_topic()
        app.DB.unlink()
        with closing(sqlite3.connect(app.DB)) as db, db:
            db.execute('CREATE TABLE meals (slot TEXT PRIMARY KEY, fed INTEGER, sent INTEGER DEFAULT 0)')
            db.execute('INSERT INTO meals VALUES (?, ?, 1)', (slot, int(datetime.now().timestamp())))
            db.execute("INSERT INTO meals VALUES ('2020-01-01T06:00:00-08:00', 1577887200, 0)")
        app.setup()
        app.setup()
        self.assertTrue(app.status()['sent'])
        self.assertIsNone(app.status()['pets']['lily']['fed'])
        self.assertEqual(len(app.history('cookie')['entries']), 2)
        self.assertEqual(app.history('lily')['entries'], [])
        self.assertEqual(app.read_topic(), topic)
        with patch('app.publish') as send:
            app.deliver()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1], 'cookie')

    def test_independent_feeds_and_alerts(self):
        slot = app.status()['slot']
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda pet: app.status(slot, pet), ['cookie','lily'] * 6))
        for pet in app.PETS:
            self.assertEqual(len(app.history(pet)['entries']), 1)
        with patch('app.publish') as send:
            app.deliver()
            app.deliver()
            self.assertEqual(send.call_count, 2)
            self.assertEqual({call.args[1] for call in send.call_args_list}, set(app.PETS))
            for call in send.call_args_list:
                self.assertIn(call.args[1].title() + ' was fed', call.args[0])
        self.assertTrue(all(info['sent'] for info in app.status()['pets'].values()))

    def test_undo_cannot_erase_other_pet_or_later_feed(self):
        slot = app.status()['slot']
        app.status(slot)
        ident = app.status(slot, 'lily')['pets']['lily']['id']
        self.assertIsNone(app.status(pet='cookie', undo=ident))
        result = app.status(pet='lily', undo=ident)
        self.assertIsNone(result['pets']['lily']['fed'])
        self.assertTrue(result['pets']['cookie']['fed'])
        with patch('app.publish') as send:
            app.deliver()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1], 'cookie')
        app.status(slot, 'lily')
        self.assertIsNone(app.status(pet='lily', undo=ident))
        self.assertTrue(app.status()['pets']['lily']['fed'])
        with patch('app.PAGE_SIZE', 1):
            first = app.history('lily')
            self.assertIsNone(first['entries'][0]['undone'])
            older = app.history('lily', first['before'])
            self.assertTrue(older['entries'][0]['undone'])
            self.assertIsNone(older['before'])
        self.assertIsNone(app.history('cookie')['entries'][0]['undone'])

    def test_admin_access(self):
        from io import BytesIO
        from unittest.mock import Mock
        import json

        def post(path, data='latest', token=''):
            body = data.encode()
            headers = (f'POST /admin/{path} HTTP/1.0\r\nX-Cookie-Action: admin\r\n'
                       f'Host: localhost:8765\r\nX-Admin-Token: {token}\r\n'
                       f'Content-Length: {len(body)}\r\n\r\n')
            sock = Mock()
            sock.makefile.return_value = BytesIO(headers.encode() + body)
            out = BytesIO()
            sock.sendall.side_effect = out.write
            app.Handler(sock, ('127.0.0.1', 1234), SimpleNamespace(server_port=8765))
            head, body = out.getvalue().split(b'\r\n\r\n', 1)
            return int(head.split()[1]), json.loads(body)

        self.assertEqual(post('login', 'no-password')[0], 503)
        password = 'test password only'
        app.set_password(password)
        slot = app.status()['slot']
        info = app.status(slot, 'lily')['pets']['lily']
        ident = str(info['id'])
        self.assertEqual(post('login', 'wrong')[0], 401)
        self.assertEqual(post('log/cookie')[0], 401)
        self.assertEqual(post('log/lily', token='fake')[0], 401)
        self.assertEqual(post('undo/lily', ident)[0], 401)
        self.assertTrue(app.status()['pets']['lily']['fed'])
        token = post('login', password)[1]['token']
        self.assertEqual(post('log/cookie', token=token)[1]['entries'], [])
        self.assertEqual(len(post('log/lily', token=token)[1]['entries']), 1)
        self.assertEqual(post('undo/lily', ident, token)[0], 200)
        self.assertEqual(post('undo/lily', ident, token)[0], 409)
        self.assertEqual(post('logout', token=token)[0], 200)
        self.assertEqual(post('log/lily', token=token)[0], 401)
        token = post('login', password)[1]['token']
        app.set_password('changed password')
        self.assertEqual(post('log/lily', token=token)[0], 401)
        token = post('login', 'changed password')[1]['token']
        with patch('app.time.monotonic', return_value=app.time.monotonic()+301):
            self.assertEqual(post('log/lily', token=token)[0], 401)

    def test_caddy_forwarding_requires_opt_in_and_loopback(self):
        handler = object.__new__(app.Handler)
        handler.server = SimpleNamespace(behind_caddy=False, server_port=8765)
        handler.client_address = ('127.0.0.1', 1234)
        handler.headers = Message()
        handler.headers['Host'] = 'localhost:8765'
        handler.headers['X-Forwarded-For'] = '192.0.2.10'
        self.assertTrue(handler.admin_allowed())
        self.assertEqual(handler.login_address(), '127.0.0.1')

        handler.server.behind_caddy = True
        self.assertFalse(handler.admin_allowed())
        handler.headers['X-Forwarded-Proto'] = 'https'
        self.assertTrue(handler.admin_allowed())
        self.assertEqual(handler.login_address(), '192.0.2.10')

        handler.client_address = ('192.0.2.20', 1234)
        self.assertFalse(handler.admin_allowed())
        self.assertEqual(handler.login_address(), '192.0.2.20')

        handler.client_address = ('127.0.0.1', 1234)
        handler.headers.replace_header('X-Forwarded-For', '192.0.2.10, 192.0.2.20')
        handler.headers['X-Forwarded-Proto'] = 'http'
        self.assertFalse(handler.admin_allowed())
        self.assertEqual(handler.login_address(), '127.0.0.1')

    @patch.dict(app.os.environ, COOKIE_TZ='')
    def test_first_run_browser_setup(self):
        from io import BytesIO
        import json
        from unittest.mock import Mock

        def request(path, body=None, host='localhost:8765', origin='http://localhost:8765',
                    peer='127.0.0.1'):
            method = 'GET' if body is None else 'POST'
            payload = b'' if body is None else json.dumps(body).encode()
            header = (f'{method} {path} HTTP/1.0\r\nHost: {host}\r\nOrigin: {origin}\r\n'
                      f'Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n')
            sock = Mock()
            sock.makefile.return_value = BytesIO(header.encode() + payload)
            output = BytesIO()
            sock.sendall.side_effect = output.write
            app.Handler(sock, (peer, 1234), SimpleNamespace(server_port=8765))
            head, data = output.getvalue().split(b'\r\n\r\n', 1)
            return int(head.split()[1]), data

        password = 'browser setup test password'
        settings = {'timeZone': 'Pacific/Kiritimati', 'password': password}
        self.assertIn(b'Set up Admin', request('/')[1])
        self.assertIn(b'id="admin" hidden', request('/', peer='192.0.2.10')[1])
        self.assertEqual(request('/setup')[0], 200)
        self.assertIn(settings['timeZone'], json.loads(request('/setup/time-zones')[1])['timeZones'])
        self.assertEqual(request('/setup', settings, peer='192.0.2.10')[0], 404)
        self.assertEqual(request('/setup', settings, host='kitchen.local:8765')[0], 404)
        self.assertEqual(request('/setup', settings, origin='null')[0], 403)
        self.assertEqual(request('/setup', {**settings, 'timeZone': 'invalid-zone'})[0], 400)
        self.assertEqual(request('/setup', {**settings, 'password': 'short'})[0], 400)
        self.assertFalse(app.admin_configured())
        self.assertEqual(request('/setup', settings)[0], 201)
        self.assertEqual(request('/setup', settings)[0], 409)
        self.assertEqual(request('/setup')[0], 404)
        self.assertNotIn(b'Set up Admin', request('/')[1])
        app.setup()
        self.assertTrue(app.status()['slot'].endswith('+14:00'))
        self.assertEqual(app.login('127.0.0.1', password)[0], 200)
        with sqlite3.connect(app.DB) as db:
            salt, stored = db.execute('SELECT salt,digest FROM admin').fetchone()
        self.assertEqual(len(salt), 16)
        self.assertEqual(stored, app.digest(password, salt))
        self.assertNotEqual(stored, password.encode())

    @patch.dict(app.os.environ, COOKIE_TZ='')
    def test_setup_preserves_meals_in_the_selected_window(self):
        zone = 'Pacific/Kiritimati' if app.ZONE.key != 'Pacific/Kiritimati' else 'UTC'
        old_slot = app.status()['slot']
        cookie = app.status(old_slot)['pets']['cookie']
        lily = app.status(old_slot, 'lily')['pets']['lily']
        app.status(pet='lily', undo=lily['id'])
        with patch('app.publish') as send:
            app.deliver()
            self.assertTrue(app.enroll_admin('first admin password', zone))
            current = app.status()
            self.assertEqual(current['pets']['cookie']['id'], cookie['id'])
            self.assertTrue(current['pets']['cookie']['sent'])
            self.assertIsNone(current['pets']['lily']['fed'])
            app.status(current['slot'])
            app.deliver()
            send.assert_called_once()
        self.assertEqual(len(app.history('cookie')['entries']), 1)
        self.assertIsNone(app.status(undo=cookie['id'])['fed'])

    @patch.dict(app.os.environ, COOKIE_TZ='')
    def test_only_one_browser_enrollment_can_claim_admin(self):
        passwords = ['first admin password', 'second admin password']
        zones = ['UTC', 'Pacific/Kiritimati']
        with ThreadPoolExecutor(2) as pool:
            completed = list(pool.map(app.enroll_admin, passwords, zones))
        self.assertEqual(sum(bool(code) for code in completed), 1)
        winner = next(i for i, code in enumerate(completed) if code)
        self.assertEqual(app.login('127.0.0.1', passwords[winner])[0], 200)
        self.assertTrue(app.status()['slot'].endswith(['+00:00', '+14:00'][winner]))

    def test_topic_migration(self):
        app.TOPIC.write_text('legacy-test-topic')
        app.ENV_FILE.write_text('# settings\nOTHER=unchanged')
        app.setup_topic()
        app.setup_topic()
        self.assertEqual(app.read_topic(), 'legacy-test-topic')
        self.assertEqual(app.ENV_FILE.read_text().count('NTFY_TOPIC='), 1)
        self.assertIn('OTHER=unchanged', app.ENV_FILE.read_text())

    def test_topic_config(self):
        app.TOPIC.write_text('old-test-topic')
        app.ENV_FILE.write_text('# NTFY_TOPIC=ignored\nOTHER=x\nNTFY_TOPIC = "new-test-topic"\n')
        app.setup_topic()
        self.assertEqual(app.read_topic(), 'new-test-topic')
        for invalid in ('', 'topic/extra', 'one\nNTFY_TOPIC=two'):
            app.ENV_FILE.write_text('NTFY_TOPIC=' + invalid)
            self.assertRaises(ValueError, app.setup_topic)

    def test_timezone_precedence(self):
        with patch.dict(app.os.environ, {}, clear=True):
            self.assertEqual(app.configured_zone().key, 'UTC')
            with app.ENV_FILE.open('a') as config:
                config.write('COOKIE_TZ="Etc/UTC"\n')
            self.assertEqual(app.configured_zone().key, 'Etc/UTC')
            self.assertTrue(app.read_topic())
            app.os.environ['COOKIE_TZ'] = 'UTC'
            self.assertEqual(app.configured_zone().key, 'UTC')

    @patch.dict(app.os.environ, COOKIE_TZ='')
    def test_recovery_code_reset_and_rotation(self):
        from io import BytesIO
        import json
        from unittest.mock import Mock

        def post(path, body, token=''):
            payload = json.dumps(body).encode() if isinstance(body, dict) else body.encode()
            headers = (f'POST {path} HTTP/1.0\r\nX-Cookie-Action: admin\r\n'
                       f'Host: localhost:8765\r\nX-Admin-Token: {token}\r\n'
                       f'Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n')
            sock = Mock()
            sock.makefile.return_value = BytesIO(headers.encode() + payload)
            out = BytesIO()
            sock.sendall.side_effect = out.write
            app.Handler(sock, ('127.0.0.1', 1234), SimpleNamespace(server_port=8765))
            head, data = out.getvalue().split(b'\r\n\r\n', 1)
            return int(head.split()[1]), json.loads(data)

        original_pw = 'initial admin password'
        code = app.enroll_admin(original_pw, 'UTC')
        self.assertRegex(code, r'^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$')
        with sqlite3.connect(app.DB) as db:
            rec_salt, rec_digest = db.execute(
                'SELECT recovery_salt,recovery_digest FROM admin WHERE id=1'
            ).fetchone()
        self.assertEqual(len(rec_salt), 16)
        self.assertNotEqual(rec_digest, code.encode())

        token = post('/admin/login', original_pw)[1]['token']
        self.assertEqual(post('/admin/recover', {'recoveryCode': 'BAD-CODE', 'newPassword': 'new admin password'})[0], 401)
        self.assertEqual(post('/admin/recover', {'recoveryCode': code, 'newPassword': 'short'})[0], 400)

        # Lowercase without hyphens works and rotates the recovery code.
        status_code, rotated = post('/admin/recover', {
            'recoveryCode': code.lower().replace('-', ''),
            'newPassword': 'new admin password',
        })
        self.assertEqual(status_code, 200)
        new_code = rotated['recoveryCode']
        self.assertNotEqual(new_code, code)

        # Old session and old password and old recovery code are invalidated.
        self.assertEqual(post('/admin/log/cookie', 'latest', token=token)[0], 401)
        self.assertEqual(post('/admin/login', original_pw)[0], 401)
        self.assertEqual(post('/admin/recover', {'recoveryCode': code, 'newPassword': 'another password'})[0], 401)

        # New password works and authenticated admin can regenerate a new recovery code.
        new_token = post('/admin/login', 'new admin password')[1]['token']
        self.assertEqual(post('/admin/recovery-code', 'rotate')[0], 401)
        status_code, regen = post('/admin/recovery-code', 'rotate', token=new_token)
        self.assertEqual(status_code, 200)
        self.assertNotEqual(regen['recoveryCode'], new_code)
        self.assertEqual(post('/admin/recover', {'recoveryCode': new_code, 'newPassword': 'third password'})[0], 401)

        # Legacy admin rows without recovery columns return a helpful 400.
        app.set_password('cli reset password', with_recovery=False)
        self.assertEqual(post('/admin/recover', {'recoveryCode': regen['recoveryCode'], 'newPassword': 'fourth password'})[0], 400)

    @patch.dict(app.os.environ, COOKIE_TZ='')
    def test_ntfy_setup_test_and_toggle(self):
        from io import BytesIO
        import json
        from unittest.mock import Mock

        def request(path, body=None, host='localhost:8765', origin='http://localhost:8765',
                    peer='127.0.0.1'):
            method = 'GET' if body is None else 'POST'
            payload = b'' if body is None else json.dumps(body).encode()
            header = (f'{method} {path} HTTP/1.0\r\nHost: {host}\r\nOrigin: {origin}\r\n'
                      f'Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n')
            sock = Mock()
            sock.makefile.return_value = BytesIO(header.encode() + payload)
            output = BytesIO()
            sock.sendall.side_effect = output.write
            app.Handler(sock, (peer, 1234), SimpleNamespace(server_port=8765))
            head, data = output.getvalue().split(b'\r\n\r\n', 1)
            return int(head.split()[1]), data

        setup_info = json.loads(request('/setup/time-zones')[1])
        self.assertEqual(setup_info['ntfyTopic'], app.read_topic())
        self.assertTrue(setup_info['ntfyEnabled'])

        # Test notification requires local browser, valid origin, and valid topic.
        self.assertEqual(request('/setup/test-ntfy', {'topic': 'my-test-topic'}, peer='192.0.2.10')[0], 404)
        self.assertEqual(request('/setup/test-ntfy', {'topic': 'my-test-topic'}, origin='null')[0], 403)
        self.assertEqual(request('/setup/test-ntfy', {'topic': 'bad/topic'})[0], 400)
        with patch('app.urllib.request.urlopen') as post:
            post.return_value.__enter__.return_value.status = 200
            self.assertEqual(request('/setup/test-ntfy', {'topic': 'my-test-topic'})[0], 200)
            req = post.call_args.args[0]
            self.assertEqual(req.full_url, 'https://ntfy.sh/my-test-topic')

        # Disabling ntfy skips delivery and exposes ntfyEnabled=False in status.
        self.assertEqual(request('/setup', {
            'timeZone': 'UTC',
            'password': 'valid setup password',
            'ntfyEnabled': False,
        })[0], 201)
        self.assertFalse(app.status()['ntfyEnabled'])
        app.status(app.status()['slot'])
        with patch('app.publish') as send:
            app.deliver()
            send.assert_not_called()

    def test_write_setting_replaces_single_entry(self):
        app.ENV_FILE.write_text('# comment\nOTHER=1\nNTFY_TOPIC=old-topic\n')
        app.write_setting('NTFY_TOPIC', 'new-topic')
        content = app.ENV_FILE.read_text()
        self.assertEqual(content.count('NTFY_TOPIC='), 1)
        self.assertIn('NTFY_TOPIC=new-topic', content)
        self.assertIn('# comment', content)
        self.assertIn('OTHER=1', content)
        self.assertEqual(app.read_topic(), 'new-topic')

    @patch.dict(app.os.environ, COOKIE_TZ='')
    def test_enroll_rolls_back_if_topic_write_fails(self):
        with patch('app.write_setting', side_effect=OSError('disk full')):
            self.assertRaises(OSError, app.enroll_admin, 'valid admin password', 'UTC', True, 'new-topic')
        self.assertFalse(app.admin_configured())
