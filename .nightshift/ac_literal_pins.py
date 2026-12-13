"""SPEC320 bounded AC-only inventory-pin classifier; no external inventories or CLI.

The lexical rules deliberately diagnose recognizable moving inventories rather
than guessing every number's semantics. Inline allowances explain a contractual
literal on that AC's declaration line. They never affect another criterion.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re
from typing import Any, Mapping

EXCERPT_LIMIT = 96
REASON_LIMIT = 240
_AC = re.compile(r'^\s*(?:[-+]\s+)?(?:\[[ xX]\]\s*)?(AC\d+)\s*(?:\([^\n)]*\))?\s*[:.]\s*', re.I)
_HEADING = re.compile(r'^\s*(#{1,6})\s+(.+?)\s*#*\s*$')
_FENCE = re.compile(r'^\s*(`{3,}|~{3,})')
_ALLOW = re.compile(r'\blint-allow\s*:', re.I)
_NUMBER = r'(?<![\w.])\d[\d,_]*(?!\w|\.\d)'
_SUBJECT = r'(?:(?:managed|canonical|protocol|payload)[ _-]+)?(?:test(?:[ _-]+cases?)?s?|files?|paths?)(?:[ _-]+(?:total|count)s?)?'
_COUNT_FORWARD = re.compile(r'(?P<value>'+_NUMBER+r')\s+(?P<subject>'+_SUBJECT+r')\b', re.I)
_COUNT_REVERSE = re.compile(r'\b(?P<subject>'+_SUBJECT+r')\s*(?:is|are|equals?|contains?|==|=|:|of)\s*(?:exactly\s+)?(?P<value>'+_NUMBER+r')', re.I)
_RESULT_COUNT = re.compile(r'(?P<value>'+_NUMBER+r')\s+(?P<subject>passed|collected|discovered)\b', re.I)
_TEST_CONTEXT = re.compile(r'\b(?:tests?|suite|pytest)\b', re.I)
_TOOLS = r'python|pytest|ruff|mypy|typescript|eslint|go|rustc|cargo|playwright|xctest|swiftlint|cmake|git|node(?:\.js)?|npm|uv|tlc|sany|tla2tools|java|jdk|temurin|swift|xcode|test[ _-]+(?:runner|framework)|tools?|toolchain|test[ _-]+suite|file[ _-]+(?:format|version)|managed[ _-]+(?:kit|payload|file)|kit(?:[ _-]+version)?'
_VERSION = re.compile(r'\b(?P<subject>'+_TOOLS+r')(?=\s|[=:]|\d|v\d)\s*(?:version\s*)?(?:(?:is|equals?)\s*|v\s*|(?:==|=|:)\s*)?(?P<value>\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.]+)?)(?!\w|\.\d)', re.I)
_COMPATIBILITY = re.compile(r'\b(?:supports?|compatible\s+with|compatibility\s+(?:contract|range|matrix)|minimum\s+supported)\b|\brequires?\b[^;.!?\n]{0,40}(?:>=|<=)', re.I)
_FIXED = re.compile(r'\b(?:at\s+most|up\s+to|maximum|minimum|max|min|limit|bounded)\b', re.I)
_CARRIER = re.compile(r'\b(?:per\s+(?:request|transaction|packet|batch|page|upload|download)|payload|retry|retries|attempts?|arguments?|chunk)\b', re.I)
_CONSTANT = re.compile(r'\b(?:protocol\s+constant|fixed\s+(?:wire|protocol|schema)\s+(?:field|constant)|contractual\s+(?:arity|cardinality)|closed\s+enumeration)\b', re.I)
_CONTRACT = re.compile(r'\b(?:contract(?:ual)?|protocol|compatibility|identity|constant|fixed|required\s+by\s+(?:the\s+)?standard)\b', re.I)
_CONTEXT = re.compile(r'\b(?:compatibility|protocol|wire|schema|fixture|arity|cardinality|identity|constant|standard)\b', re.I)
_HISTORICAL = frozenset({'done', 'closed', 'superseded', 'retired'})
_ACTIVE = frozenset({'planned', 'ready', 'in_progress'})


@dataclass(frozen=True)
class Criterion:
    identifier: str
    line: int
    lines: tuple[str, ...]

    @property
    def text(self) -> str:
        return '\n'.join(self.lines)


@dataclass(frozen=True)
class Pin:
    kind: str
    value: str
    subject: str
    matched: str
    line: int


def _plain(text: str) -> str:
    # Width-preserving formatting removal keeps matched positions meaningful.
    return text.translate(str.maketrans({'`': ' ', '*': ' '}))


def criteria(body: str) -> tuple[Criterion, ...]:
    """Only identifiable current AC items in the AC section; no prose/global escape."""
    result, current = [], None
    active, fence, gap = False, None, False
    def finish():
        nonlocal current
        if current is not None:
            identifier, line, content = current
            while content and not content[-1].strip():
                content.pop()
            result.append(Criterion(identifier, line, tuple(content)))
            current = None
    for number, line in enumerate(body.splitlines(), 1):
        marker = _FENCE.match(line)
        if marker:
            token = marker.group(1)
            if fence is None:
                if current is not None and not line.startswith((' ', '\t')):
                    finish()
                fence = (token[0], len(token))
            elif (fence[0] == token[0] and len(token) >= fence[1]
                    and not line[marker.end():].strip()):
                fence = None
            if active and current is not None:
                current[2].append(line)
            continue
        if fence:
            if active and current is not None:
                current[2].append(line)
            continue
        heading = _HEADING.match(line)
        if heading:
            finish()
            if len(heading.group(1)) <= 2:
                active = len(heading.group(1)) == 2 and re.match(r'^acceptance criteria\b', heading.group(2).strip(), re.I) is not None
            gap = False
            continue
        if not active:
            continue
        declaration = _AC.match(_plain(line))
        if declaration:
            finish()
            current = [declaration.group(1).upper(), number, [line]]
            gap = False
        elif current is not None:
            if line.strip() and (gap or re.match(r'^\S.*', line)) and not line.startswith((' ', '\t')):
                if gap or re.match(r'^\s*[-+]\s+', line):
                    finish()
                    continue
            current[2].append(line)
            gap = not line.strip()
    finish()
    return tuple(result)


def _clause(text: str, start: int, end: int) -> str:
    # Periods inside versions must not divide a compatibility sentence.
    boundaries = [match.start() for match in re.finditer(r';|\n|[.!?](?:\s|$)', text)]
    left = max((position + 1 for position in boundaries if position < start), default=0)
    right = min((position for position in boundaries if position >= end), default=len(text))
    return text[max(left, start - 120):min(right, end + 120)]


def pins(criterion: Criterion) -> tuple[Pin, ...]:
    raw = criterion.text
    # Allowance prose is not another pin and cannot add classification context.
    text = _plain('\n'.join(line[:marker.start()] + ' ' * (len(line) - marker.start())
        if (marker := _ALLOW.search(line)) else line for line in criterion.lines))
    matches = []
    for kind, pattern in [('count', _COUNT_FORWARD), ('count', _COUNT_REVERSE), ('count', _RESULT_COUNT), ('version', _VERSION)]:
        for match in pattern.finditer(text):
            clause = _clause(text, match.start(), match.end())
            if pattern is _RESULT_COUNT and not _TEST_CONTEXT.search(clause):
                continue
            if _CONSTANT.search(clause):
                continue
            if kind == 'version' and _COMPATIBILITY.search(clause):
                continue
            if kind == 'count' and _FIXED.search(clause) and _CARRIER.search(clause):
                continue
            matches.append((match.start(), match.end(), Pin(kind, match.group('value'), 'test total' if pattern is _RESULT_COUNT else match.group('subject').strip(),
                raw[match.start():match.end()][:EXCERPT_LIMIT], criterion.line + text[:match.start()].count('\n'))))
    result, occupied = [], []
    for start, end, pin in sorted(matches, key=lambda item: (item[0], -(item[1] - item[0]))):
        if not any(start < previous_end and end > previous_start for previous_start, previous_end in occupied):
            result.append(pin)
            occupied.append((start, end))
    return tuple(result)


def allowance(criterion: Criterion, found: tuple[Pin, ...]) -> tuple[bool, str | None, str | None]:
    markers = [(index, match) for index, line in enumerate(criterion.lines) for match in _ALLOW.finditer(line)]
    if not markers:
        return False, None, None
    if len(markers) != 1 or markers[0][0] != 0:
        return False, None, 'allowance must occur once on this AC declaration line'
    _, match = markers[0]
    reason = criterion.lines[0][match.end():].strip().removesuffix('-->').strip().strip('`')
    if not reason or reason in {'<reason>', 'reason'}:
        return False, reason, 'allowance needs a nonempty contractual explanation'
    reason = ' '.join(reason.split())
    if any(ord(char) < 32 for char in reason):
        return False, None, 'allowance explanation contains control characters'
    words = re.findall(r'[A-Za-z]+', reason.lower())
    subjects = {word.lower().rstrip('s') for pin in found for word in re.findall(r'[A-Za-z]+', pin.subject)}
    related = any(re.search(r'\b'+re.escape(word)+r's?\b', reason, re.I) for word in subjects)
    if (len(words) < 2 or not _CONTRACT.search(reason) or not (_CONTEXT.search(reason) or related)
            or re.search(r'\b(?:unrelated|ignore\s+all|skip\s+all)\b', reason, re.I)):
        return False, reason, 'allowance must explain the local fixed contract, protocol, identity or compatibility obligation'
    return True, reason, None


def decision(*, status: str, has_pin: bool, allowed: bool, unchanged: bool = False, promotion: bool = False) -> str:
    """Normalized finite admission policy, also compared with native model rows."""
    if not has_pin:
        return 'clear'
    if allowed:
        return 'allowed'
    if status in _HISTORICAL:
        return 'historical'
    if promotion and status in _ACTIVE:
        return 'error'
    if status == 'draft':
        return 'warning'
    if unchanged:
        return 'historical'
    return 'error' if status in _ACTIVE else 'warning'


def findings(frontmatter: Mapping[str, Any], body: str, *, baseline_body: str | None = None,
             baseline_status: str | None = None, promotion: bool = False) -> list[str]:
    """Emit bounded diagnostics. No document, evidence, count or status is rewritten."""
    status = str(frontmatter.get('status', '')).lower()
    old_items = criteria(baseline_body) if baseline_body is not None else ()
    old = {item.identifier: item.text for item in old_items}
    frequencies = Counter(item.identifier for item in old_items)
    duplicates = {identifier for identifier, count in frequencies.items() if count > 1}
    current_items = criteria(body)
    current_frequencies = Counter(item.identifier for item in current_items)
    result = []
    for item in current_items:
        found = pins(item)
        allowed, reason, invalid = allowance(item, found)
        unchanged = (item.identifier not in duplicates and current_frequencies[item.identifier] == 1
                     and old.get(item.identifier) == item.text
                     and baseline_status == status)
        classification = decision(status=status, has_pin=bool(found), allowed=allowed, unchanged=unchanged, promotion=promotion)
        warning = classification != 'error'
        prefix = 'WARNING: ' if warning else ''
        if invalid:
            result.append(prefix + f'ac-literal-pin-allow-invalid: {item.identifier} line {item.line}: {invalid}')
        if classification == 'allowed':
            display_reason = reason[:REASON_LIMIT] + ('…' if len(reason) > REASON_LIMIT else '')
            result.append('WARNING: ac-literal-pin-allowed: ' + f'{item.identifier} line {item.line}: contractual allowance accepted: {display_reason}')
        elif classification != 'clear':
            for pin in found:
                excerpt = ' '.join(pin.matched.split())[:EXCERPT_LIMIT]
                qualifier = 'historical unchanged criterion; evidence not rejudged; ' if classification == 'historical' else ''
                result.append(prefix + f'ac-literal-pin: {item.identifier} line {pin.line}: {qualifier}moving {pin.kind} literal {excerpt!r}; derive the inventory or explain its fixed contract inline')
    return result
