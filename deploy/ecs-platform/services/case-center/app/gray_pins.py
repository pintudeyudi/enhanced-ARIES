"""Resolve the selected template/build at the fixed gray origin without enumerating the catalog."""
import time


def _pairs(provider, arch):
    pairs = {}
    for group in (provider.templates, provider.native_templates):
        row = group.get(arch)
        if row:
            pairs[(row['template_id'], row['build_id'])] = row
    return pairs


def _read(provider, operation):
    """Retry at most one transient GET. A successful, mismatched identity stays rejected."""
    for attempt in range(2):
        try:
            return operation()
        except Exception:
            last = getattr(getattr(provider, '_request_context', None), 'last', None) or {}
            status = last.get('http_status')
            if attempt or last.get('method') != 'GET' or status not in (404, 408, 429, 500, 502, 503, 504):
                raise
            time.sleep(.65)


def resolve(catalog, provider, arch, profile, tid, bid):
    detail = _read(provider, lambda: catalog._detail(tid))
    pinned = (tid, bid) in _pairs(provider, arch)
    if not pinned and bid not in catalog._build_ids(detail):
        raise ValueError('gray_build_not_listed_for_selected_template')
    item = _read(provider, lambda: catalog._build(detail, bid))
    if (item['template_id'], item['build_id'], item['architecture']) != (tid, bid, arch):
        raise ValueError('selected_gray_template_identity_mismatch')
    if profile == 'harness':
        if item['harness_compatibility'] == 'unsupported_resources':
            raise ValueError('gray_template_harness_resources_unsupported')
        item['role'] = 'ppt'
    return item


def install_exact_resolution(provider):
    current = provider._template_catalog
    if getattr(current, 'resolves_exact_builds', False):
        return
    class Catalog(type(current)):
        resolves_exact_builds = True
        def resolve(self, arch, profile, tid, bid):
            return resolve(self, provider, arch, profile, tid, bid)
    provider._template_catalog = Catalog(provider)


def selected_row(provider, arch, profile, tid, bid):
    catalog = provider._template_catalog
    definition = resolve(catalog, provider, arch, profile, tid, bid)
    return dict(catalog._row(definition), id=tid)


def supplement(provider, arch, listed):
    rows = list(listed)
    indexes = {(r.get('template_id') or r.get('id'), r.get('build_id')): i for i,r in enumerate(rows)}
    for (tid,bid), definition in _pairs(provider,arch).items():
        index = indexes.get((tid,bid))
        if index is not None and rows[index].get('ready') is True:
            continue
        try:
            row = selected_row(provider, arch, 'resources', tid, bid)
        except Exception as exc:
            # Configured specs describe the selected fixed pair even if this GET fails.
            row = {k: definition[k] for k in ('name','cpu_count','memory_mb','image') if k in definition}
            row.update(id=tid,template_id=tid,build_id=bid,architecture=arch,ready=False,
                       reason=getattr(exc,'code','configured_gray_build_verification_failed'))
        if index is None:
            rows.append(row)
        else:
            rows[index] = row
    return rows
