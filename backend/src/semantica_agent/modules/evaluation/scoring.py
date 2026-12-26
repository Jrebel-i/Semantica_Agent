"""Score a completed attempt against frozen review labels, without running either query."""

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal, localcontext
from itertools import zip_longest

from .gold import Gold


def score(gold: Gold, *, refs: list[str], choices: list[str], answer: str, k: int) -> dict:
    """Choices must come from the actual clarification step before answering."""
    if type(k) is not int or k < 1:
        raise ValueError("K must be a positive integer")
    expected = dict.fromkeys(gold.references)
    top = refs[:k]
    hits = set(top)
    # A paragraph satisfies its parent topic, never a sibling or an extra rank.
    hits.update(ref.partition("#")[0] for ref in top if ref.startswith("knowledge:"))
    missing = [ref for ref in expected if ref not in hits]
    offered = set(choices)
    absent = [key for key in dict.fromkeys(gold.clarifications) if key not in offered]
    return {
        "recall": (len(expected) - len(missing)) / len(expected) if expected else None,
        "missing_refs": missing,
        "clarification_ok": not absent if gold.clarifications else None,
        "missing_choices": absent,
        "answer_ok": answer.strip() == gold.expected_answer if gold.expected_answer else None,
    }


def _cell(value):
    if value is None or isinstance(value, str):
        return value
    if type(value) is bool:
        # Python's True == 1 must not merge a boolean with a numeric column.
        return (value,)
    if type(value) is int and value.bit_length() > 1024:
        raise ValueError("Unexpected integer precision")
    if type(value) not in (int, float, Decimal):
        raise ValueError("Unsupported result type")
    number = Decimal(str(value)) if type(value) is float else Decimal(value)
    if not number.is_finite() or abs(number.as_tuple().exponent) > 512 or number.adjusted() > 512:
        raise ValueError("Unsupported number")
    return number


def _near(left, right, tolerance):
    return all(
        x == y or isinstance(x, Decimal) and isinstance(y, Decimal) and abs(x - y) <= tolerance
        for x, y in zip(left, right, strict=True)
    )


def _group(row, groups):
    # Records can only match if text, booleans, nulls and numeric positions agree.
    key = tuple(Decimal if isinstance(v, Decimal) else v for v in row)
    groups[key].append(tuple(v for v in row if isinstance(v, Decimal)))


def _bijection(expected, actual, tolerance):
    # Both sides are sorted. Only the first-coordinate window can contain partners.
    start = end = 0
    edges = []
    for row in expected:
        lo, hi = row[0] - tolerance, row[0] + tolerance
        while start < len(actual) and actual[start][0] < lo:
            start += 1
        while end < len(actual) and actual[end][0] <= hi:
            end += 1
        neighbors = [i for i in range(start, end) if _near(row, actual[i], tolerance)]
        if not neighbors:
            return False
        edges.append(neighbors)
    owner = {}

    def augment(index, seen):
        # Move an earlier row when this is the only remaining compatible partner.
        for i in edges[index]:
            if i in seen:
                continue
            seen.add(i)
            if i not in owner or augment(owner[i], seen):
                owner[i] = index
                return True
        return False

    return all(augment(index, set()) for index in range(len(expected)))


def _unordered(left, right, tolerance):
    if left.keys() != right.keys():
        return False
    budget = 1_000_000
    for key, expected in left.items():
        actual = right[key]
        if len(expected) != len(actual):
            return False
        expected.sort()
        actual.sort()
        if all(_near(a, b, tolerance) for a, b in zip(expected, actual, strict=True)):
            continue
        # For a single numeric column any crossing match can be uncrossed under
        # absolute tolerance. With multiple columns a sorted mismatch is inconclusive.
        if not tolerance or len(expected[0]) <= 1:
            return False
        budget -= len(expected) ** 2 * len(expected[0])
        if len(expected) > 128 or budget < 0:
            raise ValueError("Ambiguous comparison too large")
        if not _bijection(expected, actual, tolerance):
            return False
    return True


def compare(
    gold: Gold,
    expected_columns: list[str],
    expected_rows: Iterable[dict],
    actual_columns: list[str],
    actual_rows: Iterable[dict],
) -> bool:
    """Compare every row against the approved projection and absolute numeric tolerance."""
    spec = gold.comparison
    if spec is None or len({name.casefold() for name in spec.columns}) != len(spec.columns):
        raise ValueError("Missing or ambiguous comparison rule")
    if expected_columns != spec.columns or actual_columns != spec.columns:
        return False
    tolerance = Decimal(str(spec.tolerance))
    keys = set(spec.columns)
    left, right = defaultdict(list), defaultdict(list)
    remaining = 4 * 1024 * 1024
    # Supports exact subtraction across the bounded exponent range above.
    with localcontext(prec=1030):
        for count, (expected, actual) in enumerate(zip_longest(expected_rows, actual_rows), 1):
            if not isinstance(expected, dict) or not isinstance(actual, dict):
                return False
            if expected.keys() != keys or actual.keys() != keys:
                return False
            pair = [tuple(_cell(row[c]) for c in spec.columns) for row in (expected, actual)]
            if spec.ordered:
                if not _near(*pair, tolerance):
                    return False
                continue
            remaining -= sum(len(v) for row in pair for v in row if isinstance(v, str))
            if count > 10000 or count * len(keys) > 65536 or remaining < 0:
                raise ValueError("Unordered result too large")
            _group(pair[0], left)
            _group(pair[1], right)
        return spec.ordered or _unordered(left, right, tolerance)
