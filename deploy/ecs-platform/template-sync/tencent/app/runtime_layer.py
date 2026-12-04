"""Deterministic, daemon-free init adaptation of a digest-pinned OCI image.

No source files are extracted or executed. The original layer descriptors and
uncompressed diff IDs remain an exact prefix. Only a collision-checked new
top-level directory is added. This module performs no network operations.
"""
import copy
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import struct
import shutil
import tarfile
import uuid

REVISION = 'aries-tencent-static-init-v1'
PINS = {
    'envd': {'sha256': '0287fa6b6b1e727ad4b420a102fe79618b8cd8248806d9cef49af5fab2ca0587', 'bytes': 11141246},
    'tini': {'sha256': '91d7ee6af31b344e16231ff242cc643dcc3a7b6812ce095ab1ae4075c12c967b', 'bytes': 708080},
}
DIGEST = re.compile(r'sha256:[a-f0-9]{64}\Z')
DOCKER_MANIFEST = 'application/vnd.docker.distribution.manifest.v2+json'
OCI_MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
GZIP_LAYERS = {'application/vnd.docker.image.rootfs.diff.tar.gzip', 'application/vnd.oci.image.layer.v1.tar+gzip'}
RAW_LAYERS = {'application/vnd.oci.image.layer.v1.tar'}

class RuntimeLayerError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)

def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()

def sha(value):
    return hashlib.sha256(value).hexdigest()

def identity():
    return {'revision': REVISION, 'binaries': copy.deepcopy(PINS)}

def static_amd64(data):
    try:
        if len(data) < 64 or data[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', data, 18)[0] != 62:
            return False
        offset = struct.unpack_from('<Q', data, 32)[0]
        size, count = struct.unpack_from('<HH', data, 54)
        if size < 56 or not count or offset + size * count > len(data):
            return False
        return all(struct.unpack_from('<I', data, offset + i * size)[0] != 3 for i in range(count))
    except (struct.error, ValueError):
        return False

def load_bundle(directory):
    root = Path(directory)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise RuntimeLayerError('runtime_bundle_unavailable')
    result = {}
    for name, pin in PINS.items():
        p = root / name
        if p.is_symlink() or not p.is_file() or p.stat().st_size != pin['bytes']:
            raise RuntimeLayerError('runtime_' + name + '_unavailable')
        raw = p.read_bytes()
        if sha(raw) != pin['sha256']:
            raise RuntimeLayerError('runtime_' + name + '_sha256_mismatch')
        if not static_amd64(raw):
            raise RuntimeLayerError('runtime_' + name + '_not_static_amd64')
        result[name] = raw
    return result

def build_metadata(manifest, config, source_digest, bundle):
    if not DIGEST.fullmatch(source_digest):
        raise RuntimeLayerError('runtime_source_digest_invalid')
    if manifest.get('schemaVersion') != 2 or manifest.get('mediaType') not in (DOCKER_MANIFEST, OCI_MANIFEST):
        raise RuntimeLayerError('runtime_source_manifest_format_unsupported')
    if config.get('architecture') != 'amd64' or config.get('os') != 'linux':
        raise RuntimeLayerError('runtime_source_architecture_unsupported')
    layers = manifest.get('layers')
    diff_ids = config.get('rootfs', {}).get('diff_ids')
    if (not isinstance(layers, list) or not isinstance(diff_ids, list) or len(layers) != len(diff_ids)
            or config.get('rootfs', {}).get('type') != 'layers'):
        raise RuntimeLayerError('runtime_source_rootfs_invalid')
    for descriptor, diff_id in zip(layers, diff_ids):
        if (not isinstance(descriptor, dict) or not DIGEST.fullmatch(descriptor.get('digest', ''))
                or type(descriptor.get('size')) is not int or descriptor['size'] < 0
                or descriptor.get('mediaType') not in GZIP_LAYERS | RAW_LAYERS
                or not isinstance(diff_id, str) or not DIGEST.fullmatch(diff_id)):
            raise RuntimeLayerError('runtime_source_layer_format_unsupported')
    cfg = config.get('config')
    if not isinstance(cfg, dict):
        raise RuntimeLayerError('runtime_source_config_invalid')
    original = {key: copy.deepcopy(cfg.get(key)) for key in ('Entrypoint', 'Cmd', 'WorkingDir', 'User')}
    for key in ('Entrypoint', 'Cmd'):
        if original[key] is not None and (not isinstance(original[key], list) or not all(isinstance(x, str) for x in original[key])):
            raise RuntimeLayerError('runtime_source_entry_invalid')
    for key in ('WorkingDir', 'User'):
        if original[key] is not None and not isinstance(original[key], str):
            raise RuntimeLayerError('runtime_source_entry_invalid')
    bundle_id = sha(encoded(identity()))
    dirname = '.aries-tencent-runtime-v1-' + bundle_id[:16]
    command = ['/' + dirname + '/tini', '-g', '--', '/' + dirname + '/envd', '-isnotfc', '-port', '49983']
    entry_fingerprints = {key: {'present': key in cfg, 'sha256': sha(encoded(value))} for key, value in original.items()}
    entry = encoded({'source_platform_digest': source_digest, 'source_config_digest': manifest['config']['digest'],
                     'original_oci_entry': entry_fingerprints,
                     'runtime': identity(), 'business_entry_autostarted': False}) + b'\n'
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w', format=tarfile.USTAR_FORMAT) as archive:
        info = tarfile.TarInfo(dirname)
        info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, 0
        archive.addfile(info)
        for name, raw in sorted({**bundle, 'source-entry.json': entry}.items()):
            info = tarfile.TarInfo(dirname + '/' + name)
            info.mode, info.size, info.mtime = (0o444 if name.endswith('.json') else 0o555), len(raw), 0
            archive.addfile(info, io.BytesIO(raw))
    layer_tar = data.getvalue()
    compressed = io.BytesIO()
    # Explicit filename and mtime avoid gzip wall-clock and pathname variation.
    with gzip.GzipFile(fileobj=compressed, mode='wb', filename='', mtime=0, compresslevel=6) as zipper:
        zipper.write(layer_tar)
    layer_blob = compressed.getvalue()
    derived_config = copy.deepcopy(config)
    derived_config['rootfs']['diff_ids'].append('sha256:' + sha(layer_tar))
    derived_config['config'].update(Entrypoint=command, Cmd=[], User='0:0')
    labels = derived_config['config'].setdefault('Labels', {})
    if labels is None:
        labels = derived_config['config']['Labels'] = {}
    if not isinstance(labels, dict):
        raise RuntimeLayerError('runtime_source_labels_invalid')
    labels.update({'io.aries.runtime.revision': REVISION, 'io.aries.source.platform-digest': source_digest,
                   'io.aries.runtime.bundle-sha256': bundle_id})
    history = derived_config.setdefault('history', [])
    if not isinstance(history, list):
        raise RuntimeLayerError('runtime_source_history_invalid')
    history.append({'created': '1970-01-01T00:00:00Z', 'created_by': REVISION,
                    'comment': 'Append isolated static init; preserve source business layers.'})
    config_blob = encoded(derived_config)
    derived_manifest = copy.deepcopy(manifest)
    derived_manifest['config'].update(digest='sha256:' + sha(config_blob), size=len(config_blob))
    # Inline descriptor data belongs to the original blob, not its replacement.
    for key in ('data', 'urls'):
        derived_manifest['config'].pop(key, None)
    layer_type = ('application/vnd.docker.image.rootfs.diff.tar.gzip' if manifest['mediaType'] == DOCKER_MANIFEST
                  else 'application/vnd.oci.image.layer.v1.tar+gzip')
    derived_manifest['layers'].append({'mediaType': layer_type, 'digest': 'sha256:' + sha(layer_blob), 'size': len(layer_blob)})
    manifest_blob = encoded(derived_manifest)
    summary = {'revision': REVISION, 'bundle_sha256': bundle_id, 'binary_sha256': {k: sha(v) for k, v in bundle.items()},
               'source_platform_digest': source_digest, 'target_digest': 'sha256:' + sha(manifest_blob),
               'source_config_digest': manifest['config']['digest'], 'target_config_digest': 'sha256:' + sha(config_blob),
               'source_rootfs_diff_ids': diff_ids, 'target_rootfs_diff_ids': derived_config['rootfs']['diff_ids'],
               'source_compressed_bytes': sum(x['size'] for x in layers), 'added_layer_bytes': len(layer_blob),
               'runtime_directory': '/' + dirname, 'command': command, 'args': [], 'user': '0:0',
               'original_oci_entry': entry_fingerprints, 'source_entry_record': '/' + dirname + '/source-entry.json',
               'business_layers_preserved': True, 'source_paths_collision_check': 'performed_before_push',
               'business_entry_autostarted': False, 'sandbox_runtime_verified': False}
    return {'summary': summary, 'manifest': manifest_blob, 'config': config_blob, 'layer': layer_blob}

def _blob(directory, descriptor):
    digest = descriptor.get('digest', '')
    if not DIGEST.fullmatch(digest):
        raise RuntimeLayerError('runtime_blob_descriptor_invalid')
    path = directory / digest[7:]
    if path.is_symlink() or not path.is_file() or path.stat().st_size != descriptor['size']:
        raise RuntimeLayerError('runtime_source_blob_missing')
    checksum = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(4 << 20), b''):
            checksum.update(block)
    if checksum.hexdigest() != digest[7:]:
        raise RuntimeLayerError('runtime_source_blob_digest_mismatch')
    return path

class _HashReader:
    def __init__(self, raw):
        self.raw, self.checksum = raw, hashlib.sha256()
    def read(self, size=-1):
        value = self.raw.read(size)
        self.checksum.update(value)
        return value

def verify_source_layers(directory, manifest, config, runtime_directory):
    namespace = runtime_directory.lstrip('/')
    for descriptor, expected_diff in zip(manifest['layers'], config['rootfs']['diff_ids']):
        path = _blob(directory, descriptor)
        opener = gzip.open if descriptor['mediaType'] in GZIP_LAYERS else open
        with opener(path, 'rb') as raw:
            stream = _HashReader(raw)
            try:
                with tarfile.open(fileobj=stream, mode='r|') as archive:
                    for member in archive:
                        member_parts = PurePosixPath(member.name.lstrip('/')).parts
                        if '..' in member_parts:
                            raise RuntimeLayerError('runtime_source_layer_path_unsafe')
                        paths = [member_parts]
                        if member.issym() or member.islnk():
                            # A symlink is relative to its parent; a tar
                            # hardlink is relative to the archive root. Debian
                            # legitimately uses ../usr/lib/os-release, etc.
                            parent = posixpath.dirname('/' + member.name.lstrip('/')) if member.issym() else '/'
                            target = posixpath.normpath(posixpath.join(parent, member.linkname))
                            paths.append(PurePosixPath(target.lstrip('/')).parts)
                        for parts in paths:
                            if parts and parts[0] in (namespace, '.wh.' + namespace):
                                raise RuntimeLayerError('runtime_directory_conflicts_with_source')
                for _ in iter(lambda: stream.read(4 << 20), b''):
                    pass
            except (tarfile.TarError, EOFError, OSError):
                raise RuntimeLayerError('runtime_source_layer_invalid') from None
            if 'sha256:' + stream.checksum.hexdigest() != expected_diff:
                raise RuntimeLayerError('runtime_source_diff_id_mismatch')

def adapt_directory(directory, source_digest, bundle, expected):
    """Verify a skopeo dir image, then append files without rewriting base blobs."""
    directory = Path(directory)
    p = directory / 'manifest.json'
    if p.is_symlink() or not p.is_file():
        raise RuntimeLayerError('runtime_source_manifest_missing')
    source_bytes = p.read_bytes()
    if 'sha256:' + sha(source_bytes) != source_digest:
        raise RuntimeLayerError('runtime_source_manifest_digest_mismatch')
    manifest = json.loads(source_bytes)
    config = json.loads(_blob(directory, manifest['config']).read_bytes())
    built = build_metadata(manifest, config, source_digest, bundle)
    if built['summary'] != expected:
        raise RuntimeLayerError('runtime_plan_changed_since_preview')
    verify_source_layers(directory, manifest, config, expected['runtime_directory'])
    for data in (built['config'], built['layer']):
        path = directory / sha(data)
        if path.exists() or path.is_symlink():
            if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
                raise RuntimeLayerError('runtime_derived_blob_conflict')
        else:
            with path.open('xb') as f:
                f.write(data)
    # This private temporary dir is not published until all checks above pass.
    p.write_bytes(built['manifest'])
    signatures = list(directory.glob('signature-*'))
    for signature in signatures:
        if not re.fullmatch(r'signature-[0-9]+', signature.name) or signature.is_symlink() or not signature.is_file():
            raise RuntimeLayerError('runtime_source_signature_file_invalid')
        signature.unlink()
    return {**expected, 'source_paths_collision_check': 'passed', 'all_source_blob_hashes_verified': True,
            'all_source_diff_ids_verified': True, 'business_layers_preserved': True,
            'source_signatures_not_reused': len(signatures)}

def _process_identity(pid):
    """Return proven process identity, None for absence, or unknown on doubt."""
    try:
        raw = Path('/proc/' + str(pid) + '/stat').read_text()
        start_ticks = raw.rsplit(')', 1)[1].split()[19]
        boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        return {'pid': pid, 'start_ticks': start_ticks, 'boot_id': boot_id}
    except FileNotFoundError:
        try: os.kill(pid, 0)
        except ProcessLookupError: return None
        except (OSError, ValueError): pass
        return {'pid': pid, 'unknown': True}
    except (OSError, IndexError, ValueError):
        return {'pid': pid, 'unknown': True}

def _staging_root(state):
    root = Path(state) / 'runtime-staging'
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or not root.is_dir():
        raise RuntimeLayerError('runtime_staging_path_invalid')
    return root

def cleanup_stale_staging(state):
    """Remove only exact owned directories whose old holder is proven gone."""
    root = _staging_root(state)
    cleaned = []
    for directory in sorted(root.iterdir())[:128]:
        if not re.fullmatch(r'stage-[a-f0-9]{32}', directory.name) or directory.is_symlink() or not directory.is_dir():
            continue
        marker = directory / 'owner.json'
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 4096:
            continue
        try:
            owner = json.loads(marker.read_bytes())
            process = owner['process']
            if (owner.get('owner') != REVISION or owner.get('directory') != directory.name
                    or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', owner.get('request_id', ''))
                    or type(process.get('pid')) is not int or process['pid'] <= 0):
                continue
            actual = _process_identity(process['pid'])
            if actual is not None and (actual.get('unknown') or process.get('unknown') or actual == process):
                continue
            # Different Linux boot/start identity proves PID reuse; matching or
            # unconfirmed live holders are left alone. Never inspect/delete a
            # cloud sandbox or another worker's temporary directory here.
            shutil.rmtree(directory)
            cleaned.append(directory.name)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return cleaned

@contextmanager
def owned_staging(state, request_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', request_id):
        raise RuntimeLayerError('runtime_staging_request_invalid')
    root = _staging_root(state)
    directory = root / ('stage-' + uuid.uuid4().hex)
    directory.mkdir(mode=0o700)
    owner = {'owner': REVISION, 'directory': directory.name, 'request_id': request_id,
             'process': _process_identity(os.getpid())}
    marker = directory / 'owner.json'
    with marker.open('xb') as f:
        f.write(encoded(owner)); f.flush(); os.fsync(f.fileno())
    image = directory / 'image'; image.mkdir(mode=0o700)
    try:
        yield image
    finally:
        if not directory.is_symlink() and not marker.is_symlink() and marker.is_file() and marker.read_bytes() == encoded(owner):
            shutil.rmtree(directory)
