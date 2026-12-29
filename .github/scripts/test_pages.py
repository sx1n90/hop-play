"""Автономные проверки подготовки Pages без GitHub и Unity."""
import hashlib
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile, ZipInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pages


def archive(path, mode, extra=None):
    stem = 'webgl-dev' if mode == 'dev' else 'webgl'
    suffix = '' if mode == 'dev' else '.unityweb'
    with ZipFile(path, 'w') as z:
        z.writestr('index.html', mode)
        z.writestr('Build/' + stem + '.loader.js', 'loader')
        for ext in ('data', 'wasm', 'framework.js'):
            z.writestr(f'Build/{stem}.{ext}{suffix}', mode)
        for name in ('style.css', 'Tektur-Bold.woff2', 'start-backdrop.webp'):
            z.writestr('TemplateData/' + name, 'template')
        if extra:
            z.writestr(extra, 'unexpected')
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Pages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.site = self.root / 'site'
        self.paths = {mode: self.root / (mode + '.zip') for mode in ('release', 'dev')}
        self.pair = {mode: archive(path, mode) for mode, path in self.paths.items()}

    def test_guard(self):
        current = {key: {'sha256': value} for key, value in self.pair.items()}
        empty = dict(release='', dev='')
        pages.guard(self.pair, self.pair, current, False)
        pages.guard(self.pair, empty, None, True)
        for old, live, bootstrap in [(empty, None, False), (empty, current, True),
                                     (self.pair, None, False), (dict(self.pair, dev=''), current, False),
                                     (dict(self.pair, dev='b' * 64), current, False)]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                pages.guard(self.pair, old, live, bootstrap)
        with self.assertRaises(ValueError):
            pages.guard(dict(self.pair, dev='../bad'), self.pair, current, False)

    def test_assets(self):
        records = [{'name': f'{mode}-{key}.zip', 'id': i, 'state': 'uploaded', 'size': 200,
                    'digest': 'sha256:' + key} for i, (mode, key) in enumerate(self.pair.items(), 1)]
        self.assertEqual(pages.resolve(self.pair, records), {'release': 1, 'dev': 2})
        for bad in (records[:1], records + records, [records[0], dict(records[1], digest='sha256:bad')]):
            with self.assertRaises(ValueError):
                pages.resolve(self.pair, bad)

    def test_http_errors(self):
        for status in (302, 404, 500):
            with patch('pages.public', side_effect=HTTPError('https://wrong.invalid/', status, '', {}, None)):
                with self.assertRaises(HTTPError):
                    pages.current()
        with patch('pages.public', side_effect=HTTPError(pages.URL + 'manifest.json?check=1', 404, '', {}, None)):
            self.assertIsNone(pages.current())

    def test_stream_limit(self):
        with self.assertRaises(ValueError):
            pages.stream_digest(io.BytesIO(b'abc'), 2)
        data = b'x' * 2000000
        self.assertEqual(pages.stream_digest(io.BytesIO(data), len(data)),
                         (hashlib.sha256(data).hexdigest(), len(data)))

    def test_live(self):
        pages.assemble(self.pair, self.paths, self.site)
        expected = pages.digest(self.site / 'manifest.json')
        def read(name):
            return (self.site / name).open('rb')
        pages.verify(expected, read)
        with self.assertRaises(ValueError):
            pages.verify('b' * 64, read)
        (self.site / 'dev/Build/webgl-dev.data').write_bytes(b'old')
        with self.assertRaises(ValueError):
            pages.verify(expected, read)

    def test_site(self):
        result = pages.assemble(self.pair, self.paths, self.site)
        self.assertEqual(json.loads((self.site / 'manifest.json').read_bytes()), result)
        for mode, base in [('release', self.site), ('dev', self.site / 'dev')]:
            self.assertEqual((base / 'index.html').read_text(), mode)
            self.assertEqual(result[mode]['sha256'], self.pair[mode])
            files = result[mode]['files']
            self.assertEqual(len(files), 8)
            self.assertEqual(result[mode]['site_bytes'], sum((base / n).stat().st_size for n in files))
            for name, digest in files.items():
                self.assertEqual(hashlib.sha256((base / name).read_bytes()).hexdigest(), digest)
        with self.assertRaises(FileExistsError):
            pages.assemble(self.pair, self.paths, self.site)

    def test_wrong_digest(self):
        with self.assertRaises(ValueError):
            pages.assemble(dict(self.pair, dev='a' * 64), self.paths, self.site)
        self.assertFalse(self.site.exists())

    def test_unsafe(self):
        link = ZipInfo('link')
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for extra in ('../outside', '/root', 'Build/secret', 'dev/index.html', 'INDEX.HTML', link):
            self.pair['dev'] = archive(self.paths['dev'], 'dev', extra)
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                pages.assemble(self.pair, self.paths, self.site)
            self.assertFalse(self.site.exists())

    def test_size(self):
        with self.assertRaises(ValueError):
            pages.assemble(self.pair, self.paths, self.site, limit=100)
        self.assertFalse(self.site.exists())


if __name__ == '__main__':
    unittest.main()
