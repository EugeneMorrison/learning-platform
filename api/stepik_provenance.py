"""Small, private identity payloads. Never retain tokens or raw author sources."""
from .stepik_import import CONVERTER_VERSION


def positive_identifier(value):
    # bool, strings and integers outside SQLite's signed 64-bit range are not IDs.
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def source_identity(source, method, *, lesson_id=None, position=None, course_id=None):
    identity = {
        'source_step_id': positive_identifier(source.get('id')),
        'source_lesson_id': positive_identifier(lesson_id if lesson_id is not None else source.get('lesson')),
        'source_position': positive_identifier(position if position is not None else source.get('position')),
        'source_course_id': positive_identifier(course_id if course_id is not None else source.get('course')),
    }
    status = 'api_verified' if method == 'link' else ('file_asserted' if any(identity.values()) else 'unknown')
    return {**identity, 'method': method, 'identity_status': status, 'converter_version': CONVERTER_VERSION}
