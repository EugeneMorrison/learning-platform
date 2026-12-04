"""
Block content as students see it, and server-side grading.

The course author gets a block's full `content`. Everyone else who can read the
block (enrolled students) gets `student_content()`: no answers, no hidden tests.
Grading (QUIZ, FILL here; SORT/MATCH in their modules; CODE in RunTestsView) happens only on the server, and
`feedback()` decides what a student may learn from their own answer.

Answer-bearing fields per type:
- CODE: `solution`; `tests` (each {input, expected, visible?}, or a legacy string
  meaning expected output with empty stdin); `header` / `footer`, hidden code
  run before / after the student's (api/runner.py), missing = "".
- QUIZ: `correct_answer` (option index), or `correct_answers` (indices) when
  `multiple_answers` is true; `explanation`.
- FILL: the answers inside `{{a|b}}` in `template`, `explanation`.
- SORT: the order of `items`, `feedback_correct`, `feedback_incorrect`.
- MATCH: the associations in `pairs`, `feedback_correct`, `feedback_incorrect`.
- TABLE: `correct_cells`, `feedback_correct`, `feedback_incorrect`.
"""

import random
import re
from .matching import student_content as matching_student_content
from .number_tasks import parse_number, INVALID_NUMBER
from .table_tasks import student_content as table_student_content

# Gap markers in FILL templates. Same pattern as the frontend's parseTemplate():
# non-greedy, no newlines inside a gap.
FILL_GAP_RE = re.compile(r'\{\{(.*?)\}\}')

# When no test in a CODE block carries a `visible` flag, the first N are visible.
DEFAULT_VISIBLE_TESTS = 2

# Blocks that are tasks: solved or not, counted in "Решено X из Y задач".
# TEXT is theory. Same set as the lesson viewer's TASK_TYPES.
TASK_TYPES = ('QUIZ', 'CODE', 'FILL', 'SORT', 'MATCH', 'TABLE', 'NUMBER')


# -----------------------------------------------------------------------------
# CODE tests
# -----------------------------------------------------------------------------

def normalize_test(test):
    """(stdin, expected) for a test; legacy string tests are expected output only."""
    if isinstance(test, dict):
        return test.get('input', '') or '', test.get('expected', '') or ''
    return '', test or ''


def test_visibility(tests):
    """One bool per test: explicit `visible` flags if any test has one, else the
    first DEFAULT_VISIBLE_TESTS are visible (so existing and imported blocks work)."""
    tests = tests or []
    if any(isinstance(t, dict) and 'visible' in t for t in tests):
        return [isinstance(t, dict) and t.get('visible') is True for t in tests]
    return [i < DEFAULT_VISIBLE_TESTS for i in range(len(tests))]


# -----------------------------------------------------------------------------
# Student view of content
# -----------------------------------------------------------------------------

def sample_indices(content, rng):
    size = content['sample_size']
    correct = content['correct_answers']
    key = set(correct)
    wrong = [i for i in range(len(content['options'])) if i not in key]
    # Stepik draws the correct count uniformly, then samples each group.
    count = rng.randint(max(1, size - len(wrong)), min(size, len(correct)))
    indices = rng.sample(correct, count) + rng.sample(wrong, size - count)
    if content.get('shuffle_options', True):
        rng.shuffle(indices)
    else:
        indices.sort()
    return indices


def student_content(block_type, content):
    """A copy of `content` without anything that reveals answers."""
    content = dict(content or {})
    if block_type == 'CODE':
        tests = content.get('tests') or []
        flags = test_visibility(tests)
        for field in ('solution', 'header', 'footer'):
            content.pop(field, None)
        content['tests'] = [t for t, visible in zip(tests, flags) if visible]
        content['hidden_test_count'] = flags.count(False)
    elif block_type == 'QUIZ':
        if 'sample_size' in content:
            indices = sample_indices(content, random.SystemRandom())
            content['options'] = [content['options'][i] for i in indices]
            content['shuffle_options'] = False
        content.pop('correct_answer', None)
        content.pop('correct_answers', None)
        content.pop('explanation', None)
    elif block_type == 'FILL':
        content['template'] = FILL_GAP_RE.sub('{{}}', content.get('template', '') or '')
        content.pop('explanation', None)
    elif block_type == 'NUMBER':
        return {'prompt': content.get('prompt', '')}
    elif block_type == 'TABLE':
        return table_student_content(content)
    elif block_type == 'MATCH':
        return matching_student_content(content)
    elif block_type == 'SORT':
        # Opaque UUIDs identify items; their stored order is the answer. Never
        # send that order (even to chat snapshots or nested lesson endpoints).
        items = content.get('items') or []
        content = {key: content[key] for key in ('prompt', 'html') if key in content}
        content['items'] = sorted(
            [{'id': item['id'], 'text': item['text']} for item in items],
            key=lambda item: item['id'],
        )
    return content


# -----------------------------------------------------------------------------
# Grading (QUIZ, FILL)
# -----------------------------------------------------------------------------

def grade_quiz(content, answer):
    selected = answer.get('selected') if isinstance(answer, dict) else None
    if content.get('multiple_answers') is True:
        correct = content.get('correct_answers')
        return (isinstance(selected, list) and bool(selected)
                and all(type(index) is int for index in selected)
                and len(set(selected)) == len(selected)
                and isinstance(correct, list) and bool(correct)
                and set(selected) == set(correct))
    return type(selected) is int and selected == content.get('correct_answer')


def dropdown_error(content, gaps):
    if 'blank_options' not in content:
        return None
    menus = content['blank_options']
    if not isinstance(menus, list) or len(menus) != len(gaps):
        return 'Для каждого пропуска нужен список вариантов.'
    for menu, gap in zip(menus, gaps):
        if (not isinstance(menu, list) or len(menu) < 2 or
                any(not isinstance(s, str) or not s.strip() or s.strip() != s or len(s.splitlines()) != 1 for s in menu)):
            return 'Выпадающие списки должны содержать минимум два непустых однострочных варианта.'
        labels = menu if content.get('case_sensitive') else [s.lower() for s in menu]
        if len(set(labels)) != len(menu) or not set(gap.split('|')).issubset(menu):
            return 'Варианты в списке должны различаться и включать каждый ответ из шаблона.'
    return None


def fill_blank_results(content, answer):
    """One bool per gap, or [] when the answer doesn't have one value per gap.

    Gaps are {{answer}} or {{a|b}} (alternatives); compared trimmed and, unless
    content['case_sensitive'], case-insensitively.
    """
    gaps = FILL_GAP_RE.findall(content.get('template', '') or '')
    submitted = answer.get('blanks') if isinstance(answer, dict) else None
    if not gaps or not isinstance(submitted, list) or len(submitted) != len(gaps):
        return []
    case_sensitive = content.get('case_sensitive', False)
    results = []
    menus = content.get('blank_options')
    for index, (raw, sub) in enumerate(zip(gaps, submitted)):
        if menus is not None and sub not in menus[index]:
            results.append(False)
            continue
        accepted = [a.strip() for a in raw.split('|') if a.strip()]
        value = str(sub or '').strip()
        if not case_sensitive:
            value = value.lower()
            accepted = [a.lower() for a in accepted]
        results.append(value in accepted)
    return results


def grade_fill(content, answer):
    results = fill_blank_results(content, answer)
    return bool(results) and all(results)


def feedback(block_type, content, answer, is_correct):
    """What a student may see about their own answer. The explanation only after
    a correct answer; for FILL also which gaps are right (never the answers)."""
    result = {}
    if block_type == 'NUMBER' and isinstance(answer, dict) and parse_number(answer.get('number')) is None:
        result['comment'] = INVALID_NUMBER
    if block_type in ('SORT', 'MATCH', 'TABLE'):
        field = 'feedback_correct' if is_correct else 'feedback_incorrect'
        if content.get(field):
            result['comment'] = content[field]
    if block_type == 'FILL':
        result['blanks_correct'] = fill_blank_results(content, answer)
    if block_type in ('QUIZ', 'FILL') and is_correct and content.get('explanation'):
        result['explanation'] = content['explanation']
    return result
