"""Console selections and public receipts for the existing ARIES collectors."""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

TOOLS = ('perf', 'vmstat', 'iostat', 'mpstat', 'sar', 'pidstat')


def selection(value=None):
    if value is None:
        return {'enabled': False}
    if not isinstance(value, dict) or set(value) - {'enabled', 'tools'} or type(value.get('enabled')) is not bool:
        raise ValueError('invalid_profiling_selection')
    if not value['enabled']:
        if value.get('tools'):
            raise ValueError('disabled_profiling_has_tools')
        return {'enabled': False}
    names = value.get('tools', list(TOOLS))
    if not isinstance(names, list) or not names or any(not isinstance(n, str) or n not in TOOLS for n in names) or len(set(names)) != len(names):
        raise ValueError('invalid_profiling_tools')
    return {'enabled': True, 'tools': [n for n in TOOLS if n in names]}


def profile_config(selected):
    return {
        'enabled': True, 'external_harness': True, 'frequency_hz': 99,
        'call_graph': 'fp', 'max_file_bytes': 2 << 30,
        'archive_url': 'http://127.0.0.1:8090/v1/archives',
        'archive_public_url': 'https://8.222.193.197',
        'archive_token_env': 'ARIES_PROFILING_ARCHIVE_TOKEN',
        'tools': [dict(name=n, enabled=True, scope='runtime' if n in ('perf', 'pidstat') else 'guest',
                       **({'mode': 'record'} if n == 'perf' else {'interval_seconds': 1})) for n in selected['tools']],
    }


def archive_environment(path):
    # Read the service's existing secret in place; do not duplicate it in profiles.
    p = Path(path)
    if not p.is_file() or p.is_symlink() or p.stat().st_mode & 0o077:
        raise ValueError('profiling_archive_secret_unavailable')
    values = {}
    for line in p.read_text().splitlines():
        key, sep, value = line.partition('=')
        if sep and key.strip() == 'ARIES_PROFILING_ARCHIVE_TOKEN':
            value = value.strip().strip('\"\'')
            if value:
                values['ARIES_PROFILING_ARCHIVE_TOKEN'] = value
    if not values:
        raise ValueError('profiling_archive_secret_missing')
    return values


def capture_receipt(directory):
    """Use the final export attempt in this execution domain, not a stale stop retry."""
    manifests = []
    for path in directory.glob('export-manifest*.json'):
        match = re.fullmatch(r'export-manifest(?:-([2-9][0-9]*|1[0-9]+))?\.json', path.name)
        if match and not path.is_symlink():
            manifests.append((int(match.group(1) or 1), path))
    attempt, path = max(manifests, default=(1, None))
    artifact_root = directory if attempt == 1 else directory / f'stop-attempt-{attempt}'
    exported = False
    try:
        manifest = json.loads(path.read_text()) if path else {}
        files = manifest.get('files')
        exported = (manifest.get('collector_stopped') is True
                    and manifest.get('artifact_root') == ('.' if attempt == 1 else f'stop-attempt-{attempt}')
                    and isinstance(files, list) and bool(files))
        for item in files if isinstance(files, list) else []:
            target = artifact_root / item['path']
            exported = exported and (item.get('status') == 'exported' and target.is_file()
                                     and not target.is_symlink() and artifact_root.resolve() in target.resolve().parents
                                     and target.stat().st_size == item.get('bytes'))
        index = artifact_root / 'profile-index.json'
        if index.is_symlink() or directory.resolve() not in index.resolve().parents:
            raise ValueError('invalid capture index')
        record = json.loads(index.read_text())
        if not isinstance(record, dict):
            raise ValueError('invalid capture index')
        return record, bool(exported)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {'status': 'unreadable'}, False


def public_receipt(root, requested):
    selected = selection(requested)
    if not selected['enabled']:
        return {'enabled': False, 'status': 'disabled'}
    result = {**selected, 'status': 'no_artifacts', 'tool_statuses': {}}
    root = Path(root).resolve()
    records = []
    exports = []
    for p in root.rglob('command-profile'):
        if not p.is_dir() or p.is_symlink() or root not in p.resolve().parents:
            continue
        index, exported = capture_receipt(p)
        records.append(index)
        exports.append(exported)
        # Keep every execution domain's result: one successful capture cannot hide another failure.
        captures = index.get('tools', [])
        if isinstance(captures, dict):
            captures = list(captures.values())
        for capture in captures:
            if not isinstance(capture, dict):
                continue
            name = capture.get('name')
            if name not in selected['tools']:
                continue
            item = result['tool_statuses'].setdefault(name, {'status': 'completed', 'captures': 0})
            item['captures'] += 1
            if capture.get('status') != 'completed':
                item['status'] = 'partial'
    for name in selected['tools']:
        result['tool_statuses'].setdefault(name, {'status': 'not_observed', 'captures': 0})
    receipt_path = root / 'profiling-archive.json'
    if not receipt_path.is_file() or receipt_path.is_symlink():
        if records:
            result.update(status='archive_failed', error='已发现采集记录，但未生成可下载的归档回执。')
        return result
    try:
        receipt = json.loads(receipt_path.read_text())
    except (OSError, ValueError):
        return {**result, 'status': 'archive_failed', 'error': '归档回执读取失败。'}
    url = urlsplit(receipt.get('url', ''))
    if (receipt.get('status') != 'uploaded' or url.netloc not in ('8.222.193.197', '8.222.193.197:443') or url.scheme != 'https'
            or not re.fullmatch(r'/v1/archives/[a-zA-Z0-9_-]+/download', url.path)
            or url.query or url.fragment or not re.fullmatch(r'[a-f0-9]{64}', receipt.get('sha256', ''))):
        return {**result, 'status': 'archive_failed', 'error': '采集归档未成功发布；详细原因见本次私有运行日志。'}
    complete = bool(records) and all(exports) and all(r.get('status') == 'completed' for r in records)
    complete = complete and all(r['status'] == 'completed' for r in result['tool_statuses'].values())
    result.update(status='archived' if complete else 'partial', download_url=url.path,
                  sha256=receipt['sha256'], bytes=receipt.get('bytes'), name=receipt.get('name'))
    return result
