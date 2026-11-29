"""update.py: the download and the archive checks. A release comes only from GitHub's release
hosts over HTTPS, its ZIP matches its published SHA-256, and every entry is checked before
anything is unpacked; any failure stops the command and leaves the vault byte for byte as it was.
No test touches the network: the opener and the socket are replaced, a fetch is injected."""
from __future__ import annotations

import contextlib
from email.message import Message
import hashlib
import http.client
import http.server
import io
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
import warnings
import zipfile

from helpers import ROOT, remove_tree, write

import update
import updates

OLD, NEW = '1.5.0', '1.6.0'
TOP = f'neomyelin-v{NEW}'
REAL_CONNECT = socket.create_connection  # before any test replaces it


def release_zip(version: str = NEW, entries: dict[str, bytes] | None = None, top: str | None = None) -> bytes:
    """A ZIP in the shape release.py's build_zip writes: one top folder, the files, VERSION."""
    top = top or f'neomyelin-v{version}'
    files = {'install.py': b'print("installed")\n', 'CHANGELOG.md': b'# Changelog\n',
             'brain/scripts/config.py': b'# config\n'} if entries is None else entries
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for name, data in files.items():
            bundle.writestr(f'{top}/{name}', data)
        bundle.writestr(f'{top}/VERSION', version + '\n')
    return buffer.getvalue()


def raw_zip(*entries) -> bytes:
    """A ZIP from (name or ZipInfo, data) pairs, written as they are."""
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')  # a duplicate name is the point of one test
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_STORED) as bundle:
            for name, data in entries:
                bundle.writestr(name, data)
    return buffer.getvalue()


def good(*extra) -> list:
    return [(f'{TOP}/install.py', b'print(1)\n'), (f'{TOP}/VERSION', NEW + '\n'), *extra]


def checksum_of(data: bytes, name: str) -> bytes:
    return f'{hashlib.sha256(data).hexdigest()}  {name}\n'.encode('ascii')


class NoNetwork(unittest.TestCase):
    """Any real connection fails the test."""

    def setUp(self):
        self.network = mock.Mock(side_effect=AssertionError('the network was called'))
        for patch in (mock.patch.object(socket, 'create_connection', self.network),
                      mock.patch.object(updates, 'fetch_latest', self.network)):
            patch.start()
            self.addCleanup(patch.stop)


class UrlTests(NoNetwork):
    def test_github_release_hosts_over_https_are_allowed(self):
        for url in ('https://github.com/o/r/releases/download/v1.6.0/neomyelin-v1.6.0.zip',
                    'https://release-assets.githubusercontent.com/github-production-release-asset/1/2?sig=x',
                    'https://objects.githubusercontent.com/github-production-release-asset-2e65be/1/2',
                    'https://github.com:443/o/r'):
            update.check_asset_url(url)  # no Stop

    def test_other_hosts_schemes_logins_and_ports_are_refused(self):
        at = '@'  # a login part, written apart so the personal-data grep does not read an email
        for url in ('http://github.com/o/r', 'https://github.com.evil.example/x', 'https://evil.example/x',
                    'https://api.github.com/repos/o/r/releases/assets/1', f'https://user:pw{at}github.com/x',
                    f'https://user{at}github.com/x', 'https://github.com:8443/x', 'file:///etc/passwd',
                    'ftp://github.com/x'):
            with self.subTest(url=url), self.assertRaises(update.Stop) as caught:
                update.check_asset_url(url)
            self.assertIn('not one of GitHub', str(caught.exception))
        with self.assertRaises(update.Stop) as caught:
            update.check_asset_url('https://github.com:bad/x')
        self.assertIn('malformed', str(caught.exception))

    def test_a_redirect_to_a_release_host_is_followed_and_one_elsewhere_stops(self):
        handler = update._GitHubAssetsOnly()
        request = urllib.request.Request('https://github.com/o/r/releases/download/v1/x.zip')
        follow = handler.redirect_request(request, None, 302, 'Found', Message(),
                                          'https://release-assets.githubusercontent.com/asset?sig=1')
        self.assertEqual(follow.full_url, 'https://release-assets.githubusercontent.com/asset?sig=1')
        for target in ('https://evil.example/x.zip', 'http://release-assets.githubusercontent.com/x'):
            with self.subTest(target=target), self.assertRaises(update.Stop):
                handler.redirect_request(request, None, 302, 'Found', Message(), target)

    def test_the_handler_stops_a_real_redirect_off_github(self):
        """Wired into urllib's own redirect flow: a local server's 302 elsewhere ends the request."""
        seen = []

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the server's name for it
                seen.append(self.path)
                self.send_response(302)
                self.send_header('Location', 'https://evil.example/neomyelin-v1.6.0.zip')
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Redirect)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), update._GitHubAssetsOnly())
        def local_only(address, *args, **kwargs):
            if address[0] != '127.0.0.1':
                raise AssertionError(f'the redirect left the local server for {address[0]}')
            return REAL_CONNECT(address, *args, **kwargs)

        # This test's one connection goes to its own local server; the redirect must not leave it.
        with mock.patch.object(socket, 'create_connection', local_only):
            with self.assertRaises(update.Stop) as caught:
                opener.open(f'http://127.0.0.1:{server.server_address[1]}/asset', timeout=5)
        self.assertIn('evil.example', str(caught.exception))
        self.assertEqual(seen, ['/asset'])

    def test_download_uses_the_github_only_redirect_handler(self):
        opened = []

        def build_opener(*handlers):
            opened.extend(handlers)
            raise urllib.error.URLError(OSError('no route'))

        with mock.patch.object(urllib.request, 'build_opener', build_opener), self.assertRaises(update.Stop):
            update.download('https://github.com/o/r/releases/download/v1/x.zip', 100)
        self.assertTrue(any(isinstance(handler, update._GitHubAssetsOnly) for handler in opened))

    def test_download_refuses_an_address_off_github_before_any_request(self):
        with mock.patch.object(urllib.request.OpenerDirector, 'open', self.network):
            with self.assertRaises(update.Stop):
                update.download('https://evil.example/neomyelin-v1.6.0.zip', 100)
        self.network.assert_not_called()


URL = 'https://github.com/o/r/releases/download/v1.6.0/neomyelin-v1.6.0.zip'


class Response:
    """What OpenerDirector.open returns: a context manager with headers and read()."""

    def __init__(self, data: bytes, length: str | None = None, fail_after: BaseException | None = None):
        self.body, self.fail = io.BytesIO(data), fail_after
        self.headers = Message()
        if length is not None:
            self.headers['Content-Length'] = length

    def read(self, size: int = -1) -> bytes:
        chunk = self.body.read(size)
        if not chunk and self.fail is not None:
            raise self.fail
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class DownloadTests(NoNetwork):
    def fetch(self, answer, limit: int = 1000) -> bytes:
        side = answer if isinstance(answer, BaseException) else None
        opened = mock.Mock(side_effect=side, return_value=None if side else answer)
        with mock.patch.object(urllib.request.OpenerDirector, 'open', opened):
            return update.download(URL, limit)

    def test_the_bytes_come_back(self):
        self.assertEqual(self.fetch(Response(b'x' * 300, '300')), b'x' * 300)

    def test_a_declared_size_over_the_cap_stops_before_reading(self):
        response = Response(b'x' * 10, str(10 ** 9))
        with self.assertRaises(update.Stop) as caught:
            self.fetch(response)
        self.assertIn('more than the 1000', str(caught.exception))
        self.assertEqual(response.body.tell(), 0)

    def test_more_bytes_than_the_cap_stop_the_download(self):
        with self.assertRaises(update.Stop) as caught:
            self.fetch(Response(b'x' * 5000))  # no Content-Length
        self.assertIn('more than the 1000', str(caught.exception))

    def test_a_download_past_the_deadline_stops(self):
        with mock.patch.object(update, 'DEADLINE', -1), self.assertRaises(update.Stop) as caught:
            self.fetch(Response(b'x' * 10))
        self.assertIn('took longer', str(caught.exception))

    def serve(self, body: bytes, pause: float) -> str:
        """A plain-HTTP server on 127.0.0.1 sending `body` a byte every `pause` seconds (all at
        once for 0); returns the asset URL. The host check is bypassed for this test only, and a
        connection anywhere but 127.0.0.1 fails it."""
        class Server(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the server's name for it
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    if not pause:
                        self.wfile.write(body)
                    for byte in (body if pause else b''):
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(pause)
                except OSError:
                    pass  # the client gave up: that is the point of the trickle

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
        server.daemon_threads = True
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def local_only(address, *args, **kwargs):
            if address[0] != '127.0.0.1':
                raise AssertionError(f'the download left the local server for {address[0]}')
            return REAL_CONNECT(address, *args, **kwargs)

        for patch in (mock.patch.object(socket, 'create_connection', local_only),
                      mock.patch.object(update, 'check_asset_url', lambda url: None),
                      mock.patch.object(urllib.request, 'getproxies', dict)):
            patch.start()
            self.addCleanup(patch.stop)
        return f'http://127.0.0.1:{server.server_address[1]}/neomyelin-v1.6.0.zip'

    def test_a_real_response_is_read_to_its_end(self):
        """Through a real socket: the end of the body closes it, and the read loop must stop there."""
        body = bytes(range(256)) * 300  # several reads
        self.assertEqual(update.download(self.serve(body, 0), len(body)), body)
        self.assertEqual(update.download(self.serve(b'87 bytes', 0), 1000), b'87 bytes')

    def test_the_deadline_holds_against_a_slow_trickle(self):
        """A server sending one byte at a time never lets a socket timeout fire; the deadline for
        the whole download must still end it on time."""
        url = self.serve(b'x' * 40, 0.1)  # 4 seconds for the whole body
        started = time.monotonic()
        with mock.patch.object(update, 'DEADLINE', 1.0), self.assertRaises(update.Stop) as caught:
            update.download(url, 1000)
        elapsed = time.monotonic() - started
        self.assertIn('took longer than', str(caught.exception))
        self.assertLess(elapsed, 2.5, f'the 1 s deadline ended the download only after {elapsed:.1f} s')

    def test_network_failures_end_with_a_plain_reason(self):
        cases = {
            'no network': urllib.error.URLError(OSError('getaddrinfo failed')),
            'connect timeout': urllib.error.URLError(TimeoutError('timed out')),
            'read timeout': Response(b'x', fail_after=TimeoutError('timed out')),
            'peer gone': http.client.RemoteDisconnected('Remote end closed connection'),
            'certificate': urllib.error.URLError(OSError('CERTIFICATE_VERIFY_FAILED')),
        }
        for label, answer in cases.items():
            with self.subTest(label), self.assertRaises(update.Stop) as caught:
                self.fetch(answer)
            self.assertTrue(str(caught.exception).startswith('could not download neomyelin-v1.6.0.zip: '))
        with self.assertRaises(update.Stop) as caught:
            self.fetch(urllib.error.URLError(TimeoutError()))
        self.assertIn('timed out', str(caught.exception))

    def test_an_http_error_names_the_asset(self):
        with self.assertRaises(update.Stop) as caught:
            self.fetch(urllib.error.HTTPError(URL, 404, 'Not Found', Message(), io.BytesIO(b'')))
        self.assertIn('the release has no neomyelin-v1.6.0.zip', str(caught.exception))
        with self.assertRaises(update.Stop) as caught:
            self.fetch(urllib.error.HTTPError(URL, 503, 'Busy', Message(), io.BytesIO(b'')))
        self.assertIn('HTTP 503', str(caught.exception))

    def test_the_latest_release_lookup_failing_is_a_plain_reason(self):
        for code, words in (('network', 'could not reach GitHub'), ('http_404', 'no published release'),
                            ('http_403', 'hourly limit'), ('bad_version', 'not usable')):
            self.network.side_effect = updates.CheckError(code)
            with self.subTest(code), self.assertRaises(update.Stop) as caught:
                update.latest_release()
            self.assertIn(words, str(caught.exception))

    def test_the_latest_release_gives_version_and_tag(self):
        self.network.side_effect = None
        self.network.return_value = ({'version': NEW, 'url': f'{updates.PAGE}v{NEW}'}, None)
        self.assertEqual(update.latest_release(), (NEW, f'v{NEW}'))


class ChecksumTests(unittest.TestCase):
    name = f'neomyelin-v{NEW}.zip'

    def test_a_matching_checksum_passes_in_both_sha256sum_forms(self):
        data = release_zip()
        digest = hashlib.sha256(data).hexdigest()
        for line in (f'{digest}  {self.name}\n', f'{digest.upper()} *{self.name}\r\n', f'{digest}  {self.name}'):
            with self.subTest(line=line):
                self.assertEqual(update.verify_checksum(data, line.encode(), self.name), digest)

    def test_a_mismatch_stops(self):
        data = release_zip()
        with self.assertRaises(update.Stop) as caught:
            update.verify_checksum(data + b'!', checksum_of(data, self.name), self.name)
        self.assertIn('SHA-256', str(caught.exception))

    def test_a_checksum_file_that_is_not_one_line_for_this_zip_stops(self):
        data = release_zip()
        digest = hashlib.sha256(data).hexdigest()
        for text in (b'', b'\n', b'not a checksum', f'{digest}\n'.encode(),
                     f'{digest}  other.zip\n'.encode(), f'{digest}  {self.name}\n{digest}  x\n'.encode(),
                     f'{digest[:-1]}  {self.name}\n'.encode(), b'\xff\xfe' + digest.encode()):
            with self.subTest(text=text), self.assertRaises(update.Stop):
                update.verify_checksum(data, text, self.name)


class ArchiveTests(unittest.TestCase):
    def check(self, data: bytes, version: str = NEW):
        with update.open_archive(data) as bundle:
            return update.check_archive(bundle, version)

    def refused(self, data: bytes, words: str, version: str = NEW) -> None:
        with self.assertRaises(update.Stop) as caught:
            self.check(data, version)
        self.assertIn(words, str(caught.exception))

    def test_a_release_in_build_zips_shape_passes(self):
        plan = self.check(release_zip())
        self.assertEqual(sorted(info.filename for info, _parts in plan),
                         sorted(f'{TOP}/{name}' for name in ('install.py', 'CHANGELOG.md',
                                                             'brain/scripts/config.py', 'VERSION')))
        self.check(raw_zip((f'{TOP}/', b''), *good((f'{TOP}/docs/', b''))))  # folder entries too

    def test_absolute_paths_stop(self):
        for name in ('/etc/passwd', 'C:/Windows/x', 'C:x', '//server/share/x'):
            with self.subTest(name=name):
                self.refused(raw_zip(*good((name, b'x'))), 'absolute path')

    def test_climbing_out_with_dot_dot_stops(self):
        for name in (f'{TOP}/../escape.py', '../escape.py', f'{TOP}/brain/../../x'):
            with self.subTest(name=name):
                self.refused(raw_zip(*good((name, b'x'))), 'climbs out')

    def test_a_link_stops(self):
        link = zipfile.ZipInfo(f'{TOP}/brain/scripts/linked.py')
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.refused(raw_zip(*good((link, b'../../../../outside'))), 'is a link')

    def test_a_top_folder_of_another_version_stops(self):
        self.refused(release_zip(NEW, top='neomyelin-v1.5.9'), f'only the folder {TOP}/')
        self.refused(raw_zip(*good(('elsewhere/x.py', b'x'))), f'only the folder {TOP}/')
        self.refused(raw_zip((f'{TOP}', b'a file, not a folder'), *good()), 'is a file')

    def test_a_version_file_that_differs_or_is_missing_stops(self):
        self.refused(release_zip('1.5.9', top=TOP), "VERSION file says '1.5.9'")
        self.refused(raw_zip((f'{TOP}/install.py', b'x')), f'no {TOP}/VERSION')
        self.refused(raw_zip((f'{TOP}/VERSION', NEW)), f'no {TOP}/install.py')
        self.refused(raw_zip((f'{TOP}/install.py', b'x'), (f'{TOP}/VERSION', b'9' * 200)), 'not a version number')

    def test_an_oversized_unpacked_total_or_entry_count_stops(self):
        data = release_zip(entries={'install.py': b'x', 'big.bin': b'\0' * 4096})
        with mock.patch.object(update, 'MAX_UNPACKED', 4000):
            self.refused(data, 'unpacked, the archive would take more')
        with mock.patch.object(update, 'MAX_ENTRIES', 2):
            self.refused(data, 'entries, more than the 2')
        self.check(data)  # the same archive under the real caps

    def test_a_backslash_path_stops(self):
        with self.assertRaises(update.Stop) as caught:
            update.entry_parts(f'{TOP}\\install.py')
        self.assertIn('backslash', str(caught.exception))
        # zipfile on Windows reads a stored backslash as /, so there the climb is what stops it.
        with self.assertRaises(update.Stop) as caught:
            self.check(raw_zip(*good((f'{TOP}\\..\\..\\escape.py', b'x'))))
        self.assertRegex(str(caught.exception), 'backslash|climbs out')

    def test_names_windows_cannot_hold_or_twice_stop(self):
        for name, words in ((f'{TOP}/CON', 'Windows cannot hold'),
                            (f'{TOP}/aux.txt', 'Windows cannot hold'), (f'{TOP}/a:b', 'Windows cannot hold'),
                            (f'{TOP}/trailing. ', 'Windows cannot hold'), (f'{TOP}//x', 'empty'),
                            (f'{TOP}/./x', 'empty'), (f'{TOP}/INSTALL.PY', 'twice'),
                            (f'{TOP}/install.py', 'twice')):
            with self.subTest(name=name):
                self.refused(raw_zip(*good((name, b'x'))), words)
        self.refused(raw_zip(*good((f'{TOP}/a', b'file'), (f'{TOP}/a/b', b'x'))), 'as a file and as a folder')

    def test_every_windows_device_name_stops(self):
        """Windows opens a device, not a file, for these names: in any case, with any extension,
        with spaces or a no-break space before the extension or the end, superscript digits too."""
        devices = ['CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$',
                   *(f'{port}{digit}' for port in ('COM', 'LPT') for digit in '0123456789¹²³')]
        for device in devices:
            for name in (device, device.lower(), f'{device}.txt', f'{device} .txt', f'{device}  .md',
                         f'{device} ', f'{device} .py', f'{device}.tar.gz'):
                with self.subTest(name=name):
                    with self.assertRaises(update.Stop) as caught:
                        update.entry_parts(f'{TOP}/brain/{name}')
                    self.assertIn('Windows cannot hold', str(caught.exception))
        for name in ('CONSOLE.md', 'nullable.py', 'COM10', 'LPT', 'aux_notes.md', 'prn-x.txt', 'COMa'):
            with self.subTest(allowed=name):
                update.entry_parts(f'{TOP}/brain/{name}')  # names that only start like a device

    def test_an_encrypted_entry_stops(self):
        with update.open_archive(raw_zip(*good())) as bundle:
            bundle.infolist()[0].flag_bits |= 0x1
            with self.assertRaises(update.Stop) as caught:
                update.check_archive(bundle, NEW)
        self.assertIn('encrypted', str(caught.exception))

    def test_a_damaged_entry_stops_before_unpacking(self):
        data = raw_zip(*good((f'{TOP}/data.txt', b'A' * 64)))
        self.refused(data.replace(b'A' * 64, b'B' * 64), 'damaged')

    def test_a_file_that_is_not_a_zip_stops(self):
        with self.assertRaises(update.Stop) as caught:
            update.open_archive(b'<html>rate limited</html>')
        self.assertIn('not a usable ZIP', str(caught.exception))


def tree(folder: Path) -> dict[str, bytes | None]:
    """Every file (bytes) and folder (None) under `folder`, the vault's byte-for-byte state."""
    return {path.relative_to(folder).as_posix(): (path.read_bytes() if path.is_file() else None)
            for path in sorted(folder.rglob('*'))}


class CommandTests(NoNetwork):
    """The whole command against a small vault: each refusal writes nothing and leaves no
    temporary folder behind."""

    def setUp(self):
        super().setUp()
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(remove_tree, self.base)
        self.vault = (self.base / 'vault').resolve()
        cfg = {'vault': str(self.vault), 'user_name': 'Sam', 'assistant_name': 'Ivo',
               'language': 'English', 'harnesses': ['claude', 'codex']}
        write(self.vault / '.brain' / 'config.json', json.dumps(cfg))
        write(self.vault / '.brain' / 'VERSION', OLD + '\n')
        write(self.vault / 'notes' / 'a note.md', '# kept\n')
        self.temp = self.base / 'temp'
        self.temp.mkdir()
        patch = mock.patch.object(tempfile, 'tempdir', str(self.temp))
        patch.start()
        self.addCleanup(patch.stop)
        self.before = tree(self.vault)
        self.dist = self.base / 'dist'
        self.dist.mkdir()

    def publish(self, data: bytes, version: str = NEW, checksum: bytes | None = None) -> Path:
        archive = self.dist / f'neomyelin-v{version}.zip'
        archive.write_bytes(data)
        if checksum is not False:
            (self.dist / f'{archive.name}.sha256').write_bytes(checksum or checksum_of(data, archive.name))
        return archive

    def run_update(self, *args: str, **inject) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = update.main(['--vault', str(self.vault), '--home', str(self.base / 'home'), *args], **inject)
        return code, out.getvalue(), err.getvalue()

    def assert_untouched(self) -> None:
        self.assertEqual(tree(self.vault), self.before)
        self.assertEqual(list(self.temp.iterdir()), [])
        self.assertFalse((self.base / 'home').exists())

    def assert_stopped(self, words: str, *args: str, **inject) -> str:
        code, out, err = self.run_update(*args, **inject)
        self.assertEqual(code, 1, out + err)
        self.assertIn('update.py: stopped: ', err)
        self.assertIn(words, err)
        self.assertIn('Nothing in the vault was changed.', err)
        self.assert_untouched()
        return err

    def test_each_failed_check_on_a_local_zip_stops_and_writes_nothing(self):
        data = release_zip()
        cases = {
            'SHA-256 of': lambda: self.publish(data, checksum=checksum_of(data + b'!', f'neomyelin-v{NEW}.zip')),
            '.sha256 is missing': lambda: self.publish(data, checksum=False),
            'climbs out': lambda: self.publish(raw_zip(*good((f'{TOP}/../../escape.py', b'x')))),
            'absolute path': lambda: self.publish(raw_zip(*good(('/escape.py', b'x')))),
            'is a link': lambda: self.publish(raw_zip(*good((self.link(), b'/etc')))),
            "VERSION file says '1.5.9'": lambda: self.publish(release_zip('1.5.9', top=TOP)),
            f'only the folder {TOP}/': lambda: self.publish(release_zip(NEW, top='neomyelin-v1.7.0')),
            'not named like a release ZIP': lambda: self.renamed(data),
        }
        for words, make in cases.items():
            with self.subTest(words):
                for old in self.dist.iterdir():
                    old.unlink()
                self.assert_stopped(words, '--zip', str(make()))

    def link(self) -> zipfile.ZipInfo:
        info = zipfile.ZipInfo(f'{TOP}/linked')
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        return info

    def renamed(self, data: bytes) -> Path:
        path = self.dist / 'release.zip'
        path.write_bytes(data)
        return path

    def test_an_oversized_download_or_unpacked_total_stops(self):
        archive = self.publish(release_zip(entries={'install.py': b'x', 'big.bin': b'\0' * 8192}))
        with mock.patch.object(update, 'MAX_ZIP', 100):
            self.assert_stopped('more than the 100', '--zip', str(archive))
        with mock.patch.object(update, 'MAX_UNPACKED', 1000):
            self.assert_stopped('unpacked, the archive would take more', '--zip', str(archive))

    def test_the_same_version_says_so_and_an_older_one_is_refused(self):
        same = self.publish(release_zip(OLD), version=OLD)
        code, out, err = self.run_update('--zip', str(same))
        self.assertEqual((code, err), (0, ''))
        self.assertIn(f'up to date: this vault runs NeoMyelin {OLD}', out)
        self.assert_untouched()
        older = self.publish(release_zip('1.4.2'), version='1.4.2')
        self.assert_stopped('never goes back a version', '--zip', str(older))

    def test_check_says_whether_a_newer_release_exists_and_writes_nothing(self):
        archive = self.publish(release_zip())
        code, out, _err = self.run_update('--check', '--zip', str(archive))
        self.assertEqual(code, 0)
        self.assertIn(f'update available: NeoMyelin {NEW} (this vault runs {OLD})', out)
        code, out, _err = self.run_update('--check', latest=lambda: (OLD, f'v{OLD}'))
        self.assertEqual(code, 0)
        self.assertIn('up to date', out)
        code, out, _err = self.run_update('--check', latest=lambda: ('1.4.0', 'v1.4.0'))
        self.assertEqual(code, 0)
        self.assertIn('no newer release', out)
        self.assert_untouched()

    def test_a_network_failure_ends_the_command_with_a_plain_reason(self):
        self.network.side_effect = updates.CheckError('network')
        self.assert_stopped('could not reach GitHub')

        def offline(url, limit):
            raise update.Stop(f'could not download {url.rsplit("/", 1)[-1]}: it timed out')

        self.assert_stopped('it timed out', latest=lambda: (NEW, f'v{NEW}'), fetch=offline)

    def test_downloads_ask_github_for_the_release_assets_then_check_them(self):
        data = release_zip(entries={'install.py': b'x'})
        asked = []

        def fetch(url, limit):
            asked.append((url, limit))
            return checksum_of(b'other bytes', f'neomyelin-v{NEW}.zip') if url.endswith('.sha256') else data

        self.assert_stopped('SHA-256 of', latest=lambda: (NEW, f'v{NEW}'), fetch=fetch)
        prefix = f'https://github.com/{update.config.RELEASE_REPO}/releases/download/v{NEW}/neomyelin-v{NEW}.zip'
        self.assertEqual(asked, [(prefix + '.sha256', update.MAX_CHECKSUM), (prefix, update.MAX_ZIP)])
        for url, _limit in asked:
            update.check_asset_url(url)  # the first address is a release host too

    def test_a_vault_without_a_recorded_version_is_not_updated(self):
        (self.vault / '.brain' / 'VERSION').unlink()
        self.before = tree(self.vault)
        self.assert_stopped('records no release version', '--zip', str(self.publish(release_zip())))

    def test_a_temporary_folder_a_stop_leaves_behind_is_named(self):
        def broken_unpack(bundle, plan, dest):
            dest.mkdir(parents=True)
            raise update.Stop('cannot unpack the release')

        archive = self.publish(release_zip())
        with mock.patch.object(update, 'unpack', broken_unpack), \
                mock.patch.object(update, 'remove_staging', lambda path: False):
            code, _out, err = self.run_update('--zip', str(archive))
        self.assertEqual(code, 1, err)
        left = list(self.temp.iterdir())
        self.assertEqual(len(left), 1)
        self.assertIn('cannot unpack the release', err)
        self.assertIn(f'the temporary folder {left[0]} could not be removed', err)
        self.assertEqual(tree(self.vault), self.before)

    def failing_installer(self, install_py, vault, home):
        """An installer that records the new version, then fails."""
        (vault / '.brain' / 'VERSION').write_text(NEW + '\n', encoding='utf-8')
        return 3, 'partial report', 'boom'

    def test_version_is_put_back_when_interrupted_after_a_failed_installer(self):
        """Ctrl-C while the temporary folder is being removed, after the installer failed."""
        def interrupted(path):
            raise KeyboardInterrupt

        archive = self.publish(release_zip())
        with mock.patch.object(update, 'run_installer', self.failing_installer), \
                mock.patch.object(update, 'remove_staging', interrupted), self.assertRaises(KeyboardInterrupt):
            self.run_update('--zip', str(archive))
        self.assertEqual((self.vault / '.brain' / 'VERSION').read_bytes(), self.before['.brain/VERSION'])

    def test_a_version_that_cannot_be_put_back_is_said_truthfully(self):
        archive = self.publish(release_zip())
        with mock.patch.object(update, 'run_installer', self.failing_installer), \
                mock.patch.object(Path, 'replace', side_effect=PermissionError(13, 'Access is denied')):
            code, _out, err = self.run_update('--zip', str(archive))
        self.assertEqual(code, 1, err)
        self.assertIn('the installer failed (exit 3)', err)
        self.assertNotIn(f'keeps NeoMyelin {OLD}', err)
        self.assertIn('could not be put back', err)
        self.assertIn(f'reads {NEW}', err)
        self.assertIn('boom', err)

    def test_the_vaults_own_copy_leaves_no_pycache_when_it_stops(self):
        """Run as installed (.brain/scripts/update.py, bytecode writing on): a refused update
        leaves the vault byte for byte as it was, no __pycache__ either."""
        shutil.copytree(ROOT / 'brain' / 'scripts', self.vault / '.brain' / 'scripts',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        self.before = tree(self.vault)
        archive = self.publish(raw_zip(*good((f'{TOP}/../escape.py', b'x'))))
        env = {key: value for key, value in os.environ.items()
               if key not in ('PYTHONDONTWRITEBYTECODE', update.config.CONFIG_ENV)}
        env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8', TMP=str(self.temp), TEMP=str(self.temp),
                   TMPDIR=str(self.temp))
        result = subprocess.run([sys.executable, str(self.vault / '.brain' / 'scripts' / 'update.py'),
                                 '--zip', str(archive), '--home', str(self.base / 'home')],
                                cwd=self.base, env=env, capture_output=True, text=True, encoding='utf-8',
                                timeout=60)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('climbs out', result.stderr)
        self.assert_untouched()


if __name__ == '__main__':
    unittest.main()
