"""Сборка сайта Hop из двух проверенных ZIP. Входные файлы не исполняются."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

MODES = ('release', 'dev')
LIMIT = 1_000_000_000
REPO = 'sx1n90/hop-play'
URL = 'https://sx1n90.github.io/hop-play/'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def inventory(mode, archive):
    stem = 'webgl-dev' if mode == 'dev' else 'webgl'
    suffix = '' if mode == 'dev' else '.unityweb'
    required = {'index.html', 'TemplateData/style.css', 'TemplateData/Tektur-Bold.woff2',
                'TemplateData/start-backdrop.webp', f'Build/{stem}.loader.js'}
    required.update(f'Build/{stem}.{ext}{suffix}' for ext in ('wasm', 'data', 'framework.js'))
    allowed = required | ({'TemplateData/profiler.js'} if mode == 'dev' else set())
    entries = archive.infolist()
    names = {item.orig_filename for item in entries}
    require(len(entries) == len(names) and required <= names <= allowed, f'Неверный состав ZIP: {mode}')
    for item in entries:
        require(item.filename == item.orig_filename and not item.flag_bits & 1 and item.file_size > 0
                and item.compress_type in (ZIP_STORED, ZIP_DEFLATED)
                and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG), 'Недопустимая запись ZIP')
    return sum(item.file_size for item in entries)


def assemble(pair, paths, site, limit=LIMIT):
    manifest = {}
    total = 0
    for mode in MODES:
        path = paths[mode]
        require(path.stat().st_size <= limit and digest(path) == pair[mode], f'Проверить ZIP: {mode}')
        with ZipFile(path) as archive:
            size = inventory(mode, archive)
            total += size
            require(total < limit, 'Сайт превышает лимит Pages')
            manifest[mode] = dict(sha256=pair[mode], site_bytes=size, files={})

    site.mkdir()
    for mode in MODES:
        base = site if mode == 'release' else site / 'dev'
        with ZipFile(paths[mode]) as archive:
            inventory(mode, archive)
            for item in archive.infolist():
                target = base / item.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, target.open('xb') as dest:
                    while chunk := source.read(1024 * 1024):
                        dest.write(chunk)
                require(target.stat().st_size == item.file_size, 'Неполный файл')
                manifest[mode]['files'][item.filename] = digest(target)
        require(b'__LOADING_TEXTS__' not in (base / 'index.html').read_bytes(), 'Нет текстов загрузчика')
    data = json.dumps(manifest, sort_keys=True).encode()
    require(total + len(data) < limit, 'Сайт с манифестом превышает лимит Pages')
    (site / 'manifest.json').write_bytes(data)
    return manifest


def guard(pair, previous, live, bootstrap):
    require(all(re.fullmatch('[0-9a-f]{64}', pair[m]) for m in MODES), 'Ожидается SHA-256 ZIP')
    if bootstrap:
        require(live is None and not any(previous.values()), 'Повторная инициализация запрещена')
        return
    require(live is not None, 'Нет опубликованного манифеста')
    for mode in MODES:
        require(re.fullmatch('[0-9a-f]{64}', previous[mode]) and previous[mode] == live[mode]['sha256'],
                f'Устаревший или неполный план: {mode}')


def resolve(pair, assets):
    ids = {}
    for mode, value in pair.items():
        matches = [asset for asset in assets if asset['name'] == f'{mode}-{value}.zip']
        require(len(matches) == 1, f'Нужен ровно один архив: {mode}')
        asset = matches[0]
        require(asset['state'] == 'uploaded' and 0 < asset['size'] <= LIMIT and type(asset['id']) is int
                and asset['digest'] == 'sha256:' + value, f'Проверить архив: {mode}')
        ids[mode] = asset['id']
    return ids


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def public(name):
    url = URL + name + '?check=' + str(time.time_ns())
    response = build_opener(NoRedirect).open(url, timeout=30)
    if response.status != 200 or response.url != url:
        response.close()
        raise ValueError('Неожиданный ответ Pages')
    return response


def stream_digest(stream, limit):
    hasher = hashlib.sha256()
    count = 0
    while chunk := stream.read(1024 * 1024):
        count += len(chunk)
        require(count <= limit, 'Превышен ожидаемый размер ответа Pages')
        hasher.update(chunk)
    return hasher.hexdigest(), count


def current():
    try:
        with public('manifest.json') as stream:
            data = stream.read(65537)
            require(len(data) <= 65536, 'Слишком большой манифест')
    except HTTPError as error:
        if error.code == 404 and error.url.partition('?')[0] == URL + 'manifest.json':
            error.close()
            return None
        raise
    result = json.loads(data)
    require(isinstance(result, dict) and set(result) == set(MODES), 'Неверный манифест')
    return result


def verify(expected, read):
    with read('manifest.json') as stream:
        data = stream.read(65537)
    require(hashlib.sha256(data).hexdigest() == expected, 'На Pages другой манифест')
    manifest = json.loads(data)
    for mode in MODES:
        remaining = manifest[mode]['site_bytes']
        for name, key in manifest[mode]['files'].items():
            relative = 'dev/' + name if mode == 'dev' else name
            with read(relative) as stream:
                actual, size = stream_digest(stream, remaining)
            require(actual == key, f'Не совпадает {relative}')
            remaining -= size
        require(remaining == 0, 'Не совпадает размер сайта')


def prepare():
    pair = {m: os.environ[m.upper() + '_SHA256'] for m in MODES}
    previous = {m: os.environ['PREVIOUS_' + m.upper()] for m in MODES}
    bootstrap = os.environ['BOOTSTRAP'] == 'true'
    guard(pair, previous, current(), bootstrap)
    api = ['gh', 'api', '--hostname', 'github.com']
    releases = f'repos/{REPO}/releases'
    release = json.loads(subprocess.check_output([*api, releases + '/tags/webgl-builds']))
    require(not release['draft'] and release['prerelease'] and release['tag_name'] == 'webgl-builds',
            'Нужен публичный предварительный релиз webgl-builds')
    endpoint = f"{releases}/{int(release['id'])}/assets?per_page=100"
    batches = json.loads(subprocess.check_output([*api, endpoint, '--paginate', '--slurp']))
    ids = resolve(pair, [asset for batch in batches for asset in batch])
    site = Path('_site')
    with tempfile.TemporaryDirectory() as tmp:
        paths = {m: Path(tmp) / (m + '.zip') for m in MODES}
        for mode, asset_id in ids.items():
            with paths[mode].open('xb') as dest:
                subprocess.run([*api, f'{releases}/assets/{asset_id}', '-H', 'Accept: application/octet-stream'],
                               stdout=dest, check=True)
        assemble(pair, paths, site)
    guard(pair, previous, current(), bootstrap)
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf8') as output:
        print('manifest=' + digest(site / 'manifest.json'), file=output)


if __name__ == '__main__':
    require(os.environ.get('GITHUB_REPOSITORY') == REPO and os.environ.get('GITHUB_REF') == 'refs/heads/main'
            and os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch', 'Только ручной запуск на main')
    if sys.argv[1:] == ['prepare']:
        prepare()
    elif sys.argv[1:] == ['verify']:
        for attempt in range(6):
            try:
                verify(os.environ['EXPECTED'], public)
                break
            except (OSError, ValueError):
                if attempt == 5:
                    raise
                time.sleep(10)
    else:
        raise SystemExit('prepare | verify')
