"""Resolve stable reader field keys through the verified in-memory profile."""
from .native_memory import MemoryReadError


def field_offset(source, owner, key):
    types = getattr(source, 'types', None)
    if not isinstance(types, dict):
        profile = getattr(source, 'profile', None)
        types = profile.get('types', {}) if isinstance(profile, dict) else {}
    row = types.get(owner, {})
    fields = row.get('fields', [])
    if not any('legacyOffset' in field for field in fields):
        return key  # Original profile; also supports minimal pure-test stubs.
    found = [field for field in fields if not field.get('isStatic') and field.get('legacyOffset') == key]
    if len(found) != 1:
        raise MemoryReadError(f'{owner} 读取字段未由适配包唯一映射。')
    offset = found[0].get('rawRegistrationOffset')
    if type(offset) is not int or not 0 <= offset < 1 << 20:
        raise MemoryReadError(f'{owner} 读取字段偏移无效。')
    return offset


def reader_field_offset(reader, owner, key):
    from .game_compatibility import resolved_profile
    if not isinstance(getattr(reader, 'profile', None), dict) and not isinstance(getattr(reader, 'resolved_profiles', None), dict):
        return key  # Minimal readers without a profile retain the legacy layout.
    class Context:
        profile = resolved_profile(reader, 'runtime-type-hints.json')
    Context.types = {row.get('logicalName', row['name']): row for row in Context.profile['types']}
    return field_offset(Context, owner, key)
