"""Stepik-compatible decimal inputs. Keep the original text throughout JSON and editing."""
from decimal import MAX_EMAX, MIN_EMIN, Decimal, DecimalException, localcontext


_NORMALIZE = str.maketrans({**dict.fromkeys('‐‑‒–—―−', '-'), ',': '.', ' ': None})
INVALID_NUMBER = 'Введите конечное число. Для дробной части можно использовать точку или запятую.'
MAX_INPUT_LENGTH = 4096


def parse_number(raw):
    if not isinstance(raw, str) or len(raw) > MAX_INPUT_LENGTH:
        return None
    try:
        value = Decimal(raw.translate(_NORMALIZE))
    except DecimalException:
        return None
    return value if value.is_finite() and abs(value.adjusted()) <= 999999 else None


def options_error(options):
    if not isinstance(options, list) or not options:
        return 'Добавьте хотя бы один численный ответ.'
    for option in options:
        if not isinstance(option, dict) or set(option) != {'answer', 'max_error'}:
            return 'Для каждого ответа укажите число и допустимую погрешность.'
        if parse_number(option['answer']) is None:
            return 'Некорректный правильный ответ. ' + INVALID_NUMBER
        tolerance = parse_number(option['max_error'])
        if tolerance is None or tolerance < 0:
            return 'Допустимая погрешность должна быть конечным неотрицательным числом.'
    return None


def grade_number(content, raw):
    value = parse_number(raw)
    if value is None:
        return False
    with localcontext() as ctx:
        # Stepik uses 50 significant digits for subtraction, not a fixed scale.
        ctx.prec = 50
        # Leave room for differences between the largest opposite-signed inputs.
        ctx.Emax, ctx.Emin = MAX_EMAX, MIN_EMIN
        return any(abs(value - parse_number(option['answer'])) <= parse_number(option['max_error'])
                   for option in content['options'])
