"""Compact, bounded JSON only. Type references never contain code or paths."""
from copy import deepcopy

from .adaptation_format import DATA_FILES, MAX_TOTAL, PackageError, canonical, strict_json

TYPE_FILES = DATA_FILES - {'compatibility-baseline.json'}
CODEC = 'shared-types-v1'


def decode_files(files):
    try:
        return _decode_files(files)
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise PackageError('适配包共享类型结构无效。') from exc


def _decode_files(files):
    data = {name: strict_json(raw) for name, raw in files.items()}
    baseline = data['compatibility-baseline.json']
    if not isinstance(baseline, dict) or 'encoding' not in baseline:
        return data  # Earlier signed packages remain readable.
    if baseline['encoding'] != CODEC:
        raise PackageError('适配包数据编码不受支持。')
    pool = baseline.pop('shared_types', None)
    baseline.pop('encoding')
    if not isinstance(pool, list) or not 1 <= len(pool) <= 1024:
        raise PackageError('适配包共享类型表无效。')
    if any(not isinstance(t, dict) or not isinstance(t.get('name'), str)
           or not isinstance(t.get('fields'), list) for t in pool):
        raise PackageError('适配包共享类型无效。')
    sizes = [len(canonical(t)) for t in pool]
    count = expanded = 0

    def expand(ref):
        nonlocal count, expanded
        count += 1
        if count > 4096 or not isinstance(ref, dict) or set(ref) != {'type_ref'}:
            raise PackageError('适配包类型引用无效。')
        index = ref['type_ref']
        if type(index) is not int or not 0 <= index < len(pool):
            raise PackageError('适配包类型引用越界。')
        expanded += sizes[index]
        if expanded > MAX_TOTAL:
            raise PackageError('适配包展开后超出限制。')
        return deepcopy(pool[index])

    for name in TYPE_FILES:
        source = data[name]
        if name == 'game-actions-profile.json':
            source['types'] = {key: expand(ref) for key, ref in source['types'].items()}
        elif isinstance(source, dict):
            source['types'] = [expand(ref) for ref in source['types']]
        elif isinstance(source, list):
            data[name] = [expand(ref) for ref in source]
        else:
            raise PackageError('适配包类型结构无效。')
    return data


def encode_files(data):
    """Deduplicate types and omit the unused full metadata method listings."""
    data = deepcopy(data)
    pool, indices = [], {}

    def reference(t):
        t = dict(t)
        # Native action specifications live in the separate methods table.
        # Readers need fields, not every method exported by their classes.
        t.pop('methods', None)
        key = canonical(t)
        if key not in indices:
            indices[key] = len(pool)
            pool.append(t)
        return {'type_ref': indices[key]}

    for name in sorted(TYPE_FILES):
        source = data[name]
        if name == 'game-actions-profile.json':
            source['types'] = {key: reference(t) for key, t in source['types'].items()}
        elif isinstance(source, dict):
            source['types'] = [reference(t) for t in source['types']]
        else:
            data[name] = [reference(t) for t in source]
    data['compatibility-baseline.json'].update(encoding=CODEC, shared_types=pool)
    files = {name: canonical(value) for name, value in data.items()}
    decode_files(files)  # Validate bounds before signing.
    return files
