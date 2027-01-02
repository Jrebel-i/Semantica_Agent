"""Project grounded Markdown links in business prose without rewriting qualifications."""

import html
import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from urllib.parse import unquote

from semantica_agent.modules.semantics.extensions import (
    _SQL_LABELS,
    mask_title_separators,
    rule_has_expression,
)
from semantica_agent.modules.semantics.validator import StrictYamlError, load_strict_yaml
from semantica_agent.semantic_audit.grounding import validate_public_content
from semantica_agent.semantic_audit.public_text import (
    contains_sql_arithmetic,
    contains_sql_clause_or_operator,
    unsafe_public_text,
)


@dataclass(frozen=True)
class PublicProse:
    text: str
    removed_destinations: tuple[str, ...]


_KEY_PATH = re.compile(r"`([A-Za-z_][A-Za-z_0-9]*)\.([A-Za-z_][A-Za-z_0-9]*)`")


def frontmatter_mapping(lines):
    """Return the closing line and mapping only for an opening YAML block."""
    if not lines or lines[0] != "---":
        return None
    try:
        end = lines.index("---", 1)
        data = load_strict_yaml("\n".join(lines[1:end]))
    except (StrictYamlError, ValueError):
        return None
    return end + 1, data


_LIST_MARKER = re.compile(r"^(?:[-*+]|\d+[.)])[ \t]+")


def _grounded_rule(rule, excerpts):
    # Only punctuation separates obligations. A line break can continue a negation.
    def clauses(text):
        return tuple(part.strip() for part in re.split(r"[；;。]", text) if part.strip())

    fields = (rule.assertion, *rule.conditions, *rule.exceptions)
    parts = [clauses(text) for text in fields]
    expected = tuple(part for group in parts for part in group)
    if not excerpts or not all(parts):
        return False
    if all(clauses(raw) == expected for raw in excerpts):
        return True
    if rule.statement_type not in ("definition", "boundary", "exception", "filter"):
        return False
    assertion = rule.assertion.strip()
    body = _LIST_MARKER.sub("", assertion)
    if not all(raw.strip() == assertion or _LIST_MARKER.sub("", raw.strip()) == assertion
               for raw in excerpts):
        return False

    def unmarked(text):
        return _LIST_MARKER.sub("", text) if assertion.startswith(text) else text

    def assigned(fields):
        return tuple(part for text in fields for part in clauses(unmarked(text)))

    body_clauses = clauses(body)
    return bool(body_clauses) and (
        assigned(rule.conditions) == tuple(c for c in body_clauses if not _RESTRICTION.search(c))
        and assigned(rule.exceptions) == tuple(c for c in body_clauses if _RESTRICTION.search(c))
    )


_RESTRICTION = re.compile(
    r"不得将?|禁止|不可|不能|不应|不允许|不计入|不纳入|不参与|不含|不包括|排除|除外|不视为|不代表|无权|严禁|切勿|非"
)
_UNFINISHED = re.compile(
    rf"(?:{_RESTRICTION.pattern}|不|未|并非|没有|若|如果|只要|除非|只有|则|否则|当|[，,：:])$"
)


def _retained_clauses(assertion, fields, *, exclusions=None):
    # Definitions can stand alone. Companions must account for every clause and its role.
    def normalize(text):
        return text.strip().rstrip("。；;").rstrip()

    whole = normalize(assertion)
    clauses = {part.strip() for part in re.split(r"[；;。]", whole) if part.strip()}
    retained = {normalize(text) for text in fields}
    if not clauses or not retained <= clauses | {whole}:
        return False
    if exclusions is None:
        return True
    if whole not in retained and not clauses <= retained:
        return False
    exceptions = {normalize(text) for text in exclusions}
    required = {part for part in clauses if _RESTRICTION.search(part)}
    return whole in exceptions or exceptions == required


def _joint_frontmatter_grounding(rule, excerpts, companion, restricted):
    if (companion is None or len(excerpts) != 1 or len(excerpts[0].splitlines()) != 1
            or rule.statement_type != "definition" or rule.exceptions
            or not _KEY_PATH.search(rule.assertion)
            or companion.statement_type not in ("exception", "boundary") or companion.formula
            or any(getattr(rule, key) != getattr(companion, key) for key in (
                "target", "business_domain", "applicable_scope", "effective_from", "effective_to"
            ))):
        return False
    fields = (*companion.conditions, *companion.exceptions)
    if not fields or (companion.statement_type == "exception" and not companion.exceptions):
        return False
    assertion = companion.assertion.strip()
    if (not _retained_clauses(rule.assertion, rule.conditions)
            or not _retained_clauses(assertion, fields, exclusions=companion.exceptions)
            or any(_KEY_PATH.search(text) for text in (assertion, *fields))
            or not attributed_fields_safe(companion, restricted)):
        return False
    first = _LIST_MARKER.sub("", rule.assertion.strip())
    tail = first.rstrip("。；; \t")
    if (not first.endswith(("。", "；", ";")) or _UNFINISHED.search(tail)
            or re.search(
                r"(?:^|[。；;])\s*(?:若|如果|除非|只有|只要|仅当|仅在|只在|当)[^，,。；;]*$",
                tail,
            )
            or re.match(r"[，,。；;：:]|则|才|否则|并且|或者|从而|且|但|而|时[，,]", assertion)):
        return False
    return bool(re.fullmatch(
        rf"{re.escape(first)}[ \t]*{re.escape(assertion)}", _LIST_MARKER.sub("", excerpts[0])
    ))


def project_frontmatter(rule, excerpts, metadata, restricted, *, companion=None):
    """Replace only evidenced inline references in prose, preserving the private rule."""
    if rule.formula or rule.statement_type == "formula" or not excerpts:
        return None
    paths = {key for text in (rule.assertion, *rule.conditions, *rule.exceptions)
             for key in _KEY_PATH.findall(text)}
    if (len(paths) != 1 or (any(_KEY_PATH.search(text) for text in rule.exceptions)
                            and not all(raw.strip() == rule.assertion.strip() for raw in excerpts))
            or not (_grounded_rule(rule, excerpts)
                    or _joint_frontmatter_grounding(rule, excerpts, companion, restricted))):
        return None
    projected = []
    for text in (rule.assertion, *rule.conditions, *rule.exceptions):
        if _LIST_MARKER.match(text) and all(raw.startswith(text) for raw in excerpts):
            text = _LIST_MARKER.sub("", text)
        keys = _KEY_PATH.findall(text)
        if keys:
            # Keep the operand in place while checking SQL context.
            context = unicodedata.normalize("NFKC", _KEY_PATH.sub(" placeholder_id ", text))
            public_context = unicodedata.normalize("NFKC", _KEY_PATH.sub(" x ", text))
            if (
                rule_has_expression(context)
                or unsafe_public_text(public_context)
                or re.search(
                    r"\b(?:NOT|AND|OR|DIV|MOD|XOR|DISTINCT|SELECT)\b|%",
                    context,
                    re.I | re.ASCII,
                )
            ):
                return None
            prose = _KEY_PATH.sub("", text)
            if (not any(char.isalpha() for char in prose)
                    or re.search(r"[`=<>+*/^()\[\]{}|\\-]", unicodedata.normalize("NFKC", prose))
                    or re.search(r"\.`|`\.[\w`]", text, re.ASCII)
                    or unsafe_public_text(prose) or rule_has_expression(prose)):
                return None
            for parent, child in keys:
                nested = metadata.get(parent)
                if (not isinstance(nested, dict) or child not in nested
                        or parent.casefold() in restricted or child.casefold() in restricted
                        or f"{parent}.{child}".casefold() in restricted):
                    return None
            text = _KEY_PATH.sub("前文元数据项", text)
        projected.append(text)
    return _projected_rule(rule, projected, restricted)


def _projected_rule(rule, projected, restricted):
    split = 1 + len(rule.conditions)
    public = rule.model_copy(update={"assertion": projected[0], "conditions": projected[1:split],
                                     "exceptions": projected[split:]})
    return public if attributed_fields_safe(public, restricted) else None


def _closing(text: str, start: int, left: str, right: str) -> int | None:
    depth = 1
    escaped = False
    for index in range(start + 1, len(text)):
        char = text[index]
        if char in "\r\n":
            return None
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == left:
            depth += 1
        elif char == right:
            depth -= 1
            if not depth:
                return index
    return None


# Fold compatibility forms and common cross-script lookalikes before token matching.
_LOOKALIKES = str.maketrans(
    {
        **dict(zip("авсԁеіјкӏмнорѕтху", "abcdeijklmhopstxy", strict=True)),
        **dict(zip("αβεικμνορτυχ", "abeikmvoptyx", strict=True)),
        "ո": "n",
    }
)
_INLINE_MARKS = str.maketrans("", "", "*`")


def _fold(text):
    normalized = unicodedata.normalize("NFKC", text).casefold().translate(_LOOKALIKES)
    return "".join(c for c in normalized if unicodedata.category(c) != "Cf")


def identifier_tokens(text):
    return set(re.findall(r"[a-z0-9_]+", _fold(text)))


def _rendered(text):
    decoded = html.unescape(text)
    return re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", decoded)


def inline_physical_identifiers(text: str) -> set[str]:
    """Inline SQL identifiers are evidence even when no SQL peer survives."""
    return set(re.findall(r"`\s*([a-z_][a-z0-9_]*_[a-z0-9]+)\s*`", _fold(_rendered(text))))


class InferredDimension(str):
    """Unconfirmed declaration. Preserve origin through the planner's set copies."""


def disclosure_identifiers(*groups):
    """Resolve provenance before equal str and InferredDimension values can collapse."""
    confirmed, inferred = set(), set()
    for group in groups:
        for name in group:
            if isinstance(name, InferredDimension):
                inferred.add(name.casefold())
            else:
                confirmed.add(name)
    inferred.difference_update(name.casefold() for name in confirmed)
    return confirmed | {InferredDimension(name) for name in inferred}


_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_PHYSICAL_REF = re.compile(rf"{_NAME}(?:\.{_NAME})*")
_QUOTED_PART = re.compile(rf'([`"\'])({_NAME})\1')
_QUOTED_REF = re.compile(rf'([`"\'])({_PHYSICAL_REF.pattern})\1')
_QUOTED_SPECIAL = re.compile(r'([`"\'])([A-Za-z0-9_]*[A-Za-z][A-Za-z0-9_ -]*)\1')
_SPECIAL_IDENT = re.compile(r"[A-Za-z0-9_]*[A-Za-z][A-Za-z0-9_]*(?:[ -][A-Za-z0-9_]+){1,2}")
_DOCUMENT_CODE = re.compile(
    r"(?<![A-Za-z0-9_.`\"'-])[A-Z]+(?:-[A-Z0-9]+)+-[0-9]+(?![A-Za-z0-9_`\"'-]|\.[A-Za-z_])"
)


def physical_restrictions(values: Collection[str]) -> set[str]:
    """Retain complete SQL names and ASCII hyphen/space identifiers, never non-ASCII prose."""
    names = set()
    for value in values:
        name = value.strip()
        if quoted := _QUOTED_REF.fullmatch(name):
            name = quoted[2]
        elif "." in name:
            name = ".".join(
                match[2] if (match := _QUOTED_PART.fullmatch(part)) else part
                for part in name.split(".")
            )
        if _PHYSICAL_REF.fullmatch(name):
            names.add(name)
        elif special := _QUOTED_SPECIAL.fullmatch(name):
            names.add(special[2])
        elif _SPECIAL_IDENT.fullmatch(name):
            names.add(name)
    return names


def _identifier_forms(text: str) -> set[str]:
    raw = _fold(text)
    forms = {raw}
    if any(mark in raw for mark in "&*`_\\"):
        decoded = _fold(_rendered(text))
        visible = decoded.translate(_INLINE_MARKS)
        # Preserve literal underscores as well as the visible emphasized words.
        unwrapped = re.sub(r"[a-z0-9_]+", lambda match: match[0].strip("_"), visible)
        forms.update((decoded, visible, unwrapped))
    return forms


def _tokens(forms: Collection[str]) -> set[str]:
    return {token for form in forms for token in re.findall(r"[a-z0-9_]+", form)}


def _restricted(text: str, identifiers: Collection[str]) -> bool:
    if ("`" in text or "&" in text or "｀" in text) and inline_physical_identifiers(text):
        return True
    if not identifiers:
        return False
    forms = _identifier_forms(text)
    tokens = _tokens(forms)
    outside_codes = None
    for identifier in identifiers:
        special = _QUOTED_SPECIAL.fullmatch(identifier)
        is_special = bool(special or _SPECIAL_IDENT.fullmatch(identifier))
        if not is_special and not _PHYSICAL_REF.fullmatch(identifier):
            continue
        name = (special[2] if special else identifier).casefold()
        if is_special:
            if any(
                re.search(rf"(?<!\w){re.escape(name)}(?!\w)", form.replace('"', ""), re.ASCII)
                for form in forms
            ):
                return True
            continue
        if name in tokens:
            if not isinstance(identifier, InferredDimension):
                return True
            if outside_codes is None:
                # Decode HTML entities and compatibility forms before excising doc codes
                # so encoded backticks or dots (&#96;, &#46;) cannot hide an identifier.
                decoded_text = unicodedata.normalize("NFKC", _rendered(text))
                outside_codes = _tokens(_identifier_forms(_DOCUMENT_CODE.sub(" ", decoded_text)))
            if name in outside_codes:
                return True
        if "." in name and any(
            re.search(rf"(?<!\w){re.escape(name)}(?!\w)", form.replace('"', ''), re.ASCII)
            for form in forms
        ):
            return True
    return False


_DESTINATION = re.compile(r"(?:https?://|[./#?]|[\w~-]+[./#?])[\w~:/?#@!$&'*+,=%().-]+")


_GROUPING = re.compile(
    r"\|[ \t]*(`?)([A-Za-z_][A-Za-z0-9_]*)\1[ \t]*\|[ \t]*✅[ \t]*\|[ \t]*"
    r"GROUP[ \t]+BY[ \t]*\|([ \t]*[—-]?[ \t]*\|)?",
    re.I | re.ASCII,
)


@dataclass(frozen=True)
class AttributedDefinition:
    description: str
    reference: str


_ATTRIBUTION = re.compile(
    r"(?P<separator>[,，(（])[ \t]*"
    r"(?:对应|来自|映射到|(?:mapped[ \t]+to|from|correspond(?:s|ing)[ \t]+to)(?=[ \t]))"
    r"[ \t]*(?P<tick>`?)(?P<reference>[a-z_]\w*(?:\.[a-z_]\w*){1,2})(?P=tick)[ \t]*"
    r"(?P<close>[)）]?)[。.]?\Z",
    re.I | re.ASCII,
)


_DEPENDENT_END = re.compile(
    r"(?:[,;:、(]|(?:不|非|未|无|否|并非|不是|不为|不能|或者|以及|但是|而|且|与|或)"
    r"|\b(?:when|otherwise|and|or|but|nor|only)"
    r"|\b(?:is|are|was|were|does|do|did|with|from|to|of|for|by|as|on|in|without|may|might|can|"
    r"could|should|would|must|will|has|have|had|either|neither)"
    r"|\b(?:if|unless|whether|except|provided|assuming)\b[^,;.!?]*"
    r"|(?:如果|除非|仅当|若|假如|倘若|只有|否则)[^,;。]*"
    r"|(?:不|未|非|无)(?:是|应|能|可)?(?:对应|映射|来自|使用|关联|适用)(?:到|于)?"
    r"|\b(?:not|no|never|cannot|\w+n['’]t)(?:\s+[a-z]+)*)$",
    re.ASCII,
)


def _unsafe_attributed_text(text):
    folded = _fold(_rendered(text)).translate(_INLINE_MARKS)
    return (
        re.search(r"[a-z_]\w*\s*\.\s*[a-z_]|[a-z_]\w*_\w+|\bselect\b", folded, re.ASCII)
        or contains_sql_clause_or_operator(folded)
        or unsafe_public_text(folded)
    )


def attributed_fields_safe(rule, restricted):
    for text in (
        rule.assertion, rule.display_label or rule.target, rule.business_domain, rule.object,
        rule.applicable_scope, rule.grain, rule.precision, rule.unit,
        rule.effective_from, rule.effective_to,
        *rule.conditions, *rule.exceptions,
    ):
        if not text:
            continue
        prose = project_public_prose(
            text, source_text=rule.assertion, restricted_identifiers=restricted
        )
        if not prose or _unsafe_attributed_text(text) or _unsafe_attributed_text(prose.text):
            return False
    return True


_PROSE_COLUMN = re.compile(rf"(?<![\w`])(`?)({_NAME})\1(?![\w`])", re.ASCII)


_COLUMN_WORD = re.compile(
    r"字段|列名|物理列|数据列|来源表|数据表|数据库|(?<=[\s`A-Za-z0-9_])列|\b(?:field|column)\b",
    re.I | re.ASCII,
)


def _public_qualifier(token, restricted):
    return (token[2].casefold() not in restricted and not token[1]
            and token[2] not in _SQL_LABELS and re.fullmatch(r"[A-Z]{2,6}", token[2]))


def _column_syntax(token):
    if token[1] or "_" in token[2]:
        return True
    left = token.string[:token.start()].rstrip()
    right = token.string[token.end():].lstrip()
    return bool(left.endswith((".", "字段", "列")) or right.startswith((".", "字段", "列"))
                or re.search(r"\b(?:field|column)$", left, re.I | re.ASCII)
                or re.match(r"(?:field|column)\b", right, re.I | re.ASCII))


def _ordinary_word(token):
    return re.fullmatch(r"[A-Z][a-z]+", token[2]) and not _column_syntax(token)


def physical_prose_names(text, restricted):
    # A qualified metadata key has a separate proof path. It cannot supply a column.
    rendered = _KEY_PATH.sub(" ", unicodedata.normalize("NFKC", _rendered(text)))
    restricted = disclosure_identifiers(restricted)
    # Keep confirmed names visible even within codes. An inferred name only
    # participates when it occurs independently of a complete document ID.
    tentative = {str(name) for name in restricted if isinstance(name, InferredDimension)}
    names = set()
    for match in _PROSE_COLUMN.finditer(rendered):
        if match[2].casefold() in tentative and not _restricted(
            rendered, (InferredDimension(match[2].casefold()),)
        ):
            continue
        if _ordinary_word(match) or _public_qualifier(match, restricted):
            continue
        folded = match[2].casefold()
        if folded in restricted or _column_syntax(match):
            names.add(folded)
    return names


ARITHMETIC_WORDS = re.compile(r"计算公式|公式为|除以|相除|乘以|加上|减去|之商|之比|比值|比率|占比")
_PROSE_OPERATOR = re.compile(
    r"\b(?:AND|OR|NOT|IN|IS|LIKE|BETWEEN|CASE|WHEN|THEN|ELSE|END|DIV|MOD|XOR|"
    r"SELECT|FROM|WHERE|GROUP|HAVING|ORDER|UNION)\b", re.I | re.ASCII,
)
_LITERAL = re.compile(r'''“[^”]*”|‘[^’]*’|"[^"]*"|'[^']*'|「[^」]*」|『[^』]*』''')


def _column_expression(text):
    return (
        ARITHMETIC_WORDS.search(text) or _PROSE_OPERATOR.search(text)
        or re.search(r"[.()=<>+*/%&|^~!\[\]{}\\−×÷≤≥≠-]|::|可拆|依赖字段", text)
        or contains_sql_clause_or_operator(text) or contains_sql_arithmetic(text)
        or rule_has_expression(text)
    )


def project_column_prose(rule, excerpts, restricted, resolve):
    """Preserve the complete obligation and substitute only individually pinned names."""
    if (rule.formula or rule.statement_type not in {"definition", "boundary", "exception", "filter"}
            or not _grounded_rule(rule, excerpts)
            or (any(physical_prose_names(text, restricted) for text in rule.exceptions)
                and not all(raw.strip() == rule.assertion.strip() for raw in excerpts))):
        return None
    projected = []
    substituted = False
    for index, text in enumerate((rule.assertion, *rule.conditions, *rule.exceptions)):
        if index == 0 and all(raw.strip() == text.strip() for raw in excerpts):
            text = _LIST_MARKER.sub("", text)
        normalized = unicodedata.normalize("NFKC", _rendered(text))
        if (not re.search(r"[\u3400-\u9fff]{2}", text) or _column_expression(normalized)
                or any(_PROSE_COLUMN.search(m[0]) for m in _LITERAL.finditer(normalized))):
            return None
        replacements = {}
        for token in _PROSE_COLUMN.finditer(text):
            name = token[2].casefold()
            if _ordinary_word(token) or _public_qualifier(token, restricted):
                continue
            if name not in restricted or not (_column_syntax(token) or token[2].isupper()):
                return None
            label = resolve(name)
            if not label or not re.search(r"[\u3400-\u9fff]", label):
                return None
            replacements[token.start()] = label
            substituted = True
        value = _PROSE_COLUMN.sub(lambda m, refs=replacements: refs.get(m.start(), m[0]), text)
        normalized = unicodedata.normalize("NFKC", _rendered(value))
        if (_column_expression(normalized) or unsafe_public_text(normalized)
                or validate_public_content(normalized, restricted_identifiers=restricted)):
            return None
        projected.append(value)
    return _projected_rule(rule, projected, restricted) if substituted else None


def attributed_definition(rule) -> AttributedDefinition | None:
    """Split only a complete two-cell definition with a terminal provenance clause."""
    if rule.statement_type != "definition" or rule.formula or "|" not in rule.assertion:
        return None
    if len(rule.assertion.splitlines()) != 1:
        return None
    row = rule.assertion.strip().removeprefix("|").removesuffix("|")
    cells = [cell.strip() for cell in row.split("|")]
    if len(cells) != 2 or not cells[0] or cells[0] not in (rule.target, rule.object):
        return None
    return _attributed_body(rule, cells[1])


def _attributed_body(rule, body):
    if re.search(r"\bselect\b", _fold(_rendered(body)), re.ASCII):
        return None
    match = _ATTRIBUTION.search(body)
    if not match or match["close"] != {"(": ")", "（": "）"}.get(match["separator"], ""):
        return None
    description = body[:match.start()].strip()
    reference = match["reference"]
    rendered = _fold(_rendered(description)).translate(_INLINE_MARKS).strip()
    if (
        sum(ch.isalpha() for ch in rendered) < 2
        or rendered.count("(") != rendered.count(")")
        or description in (rule.target, rule.object)
        or re.fullmatch(r"[a-z_][a-z0-9_]*|暂无|未知|不适用|待确认", description, re.I | re.ASCII)
        or _DEPENDENT_END.search(rendered.rstrip("。.!? "))
        or _unsafe_attributed_text(description)
        or not project_public_prose(
            description, source_text=rule.assertion, restricted_identifiers=reference.split(".")
        )
    ):
        return None
    return AttributedDefinition(description, reference)


def has_physical_attribution(text):
    """Detect evidence requiring proof even if the source cannot be verified."""
    normalized = _fold(_rendered(text)).replace("`", "")
    return bool(
        re.search(
            r"(?<![A-Za-z0-9_])[a-z_]\w*\s*\.\s*[a-z_]\w*(?![A-Za-z0-9_])",
            normalized,
            re.ASCII,
        )
    )


_INLINE_ATTR_INTRO = re.compile(
    r"(?:来自|来源于|源自|取自|对应|映射到|位于|存储在|引自|依据|基于|按|由|从|在|字段|表)"
    r"\s*[(\[「【“\"]?$|[(「【“\"]$"
)
_INLINE_ATTR_FOLLOW = re.compile(
    r"^[)」】”\"]?(?:$|[,，。;；:：、]|的|中|内|上|等|字段|表|列)"
)


def equivalent_definition(rule, excerpts) -> AttributedDefinition | None:
    """Keep the representative prose. Only a separate attribution can name its source."""
    assertion = rule.assertion.strip()
    if (
        rule.statement_type != "definition" or rule.formula or "|" in assertion
        or len(assertion.splitlines()) != 1 or assertion not in excerpts
    ):
        return None
    references = set()
    for line in set(excerpts) - {assertion}:
        if "|" in line:
            cells = line.removeprefix("|").removesuffix("|").split("|")
            if len(cells) != 2 or cells[0].strip() not in (rule.target, rule.object):
                return None
            body = cells[1].strip()
        else:
            body = line
        # A bare attribution can corroborate provenance but supplies no public prose.
        if bare := _ATTRIBUTION.fullmatch("，" + body):
            if bare["close"]:
                return None
            references.add(bare["reference"].casefold())
        elif attribution := _attributed_body(rule, body):
            references.add(attribution.reference.casefold())
        else:
            return None
    if len(references) != 1:
        return None
    reference = references.pop()
    table, _, column = reference.rpartition(".")
    names = {reference, column}
    if "." in table:
        names.update((table, reference.partition(".")[2]))
    qualified_names = [
        r"\s*[.．]\s*".join(map(re.escape, name.split(".")))
        for name in sorted(names, key=len, reverse=True)
    ]
    token = re.compile(
        r"(?<![\w.`])(`?)(" + "|".join(qualified_names) + r")\1(?![\w.`])",
        re.I | re.ASCII,
    )
    matches = list(token.finditer(assertion))
    if len(matches) != 1:
        return None
    physical = matches[0]
    left = _fold(_rendered(assertion[:physical.start()])).rstrip()
    right = _fold(_rendered(assertion[physical.end():])).lstrip()
    if re.search(r"[\w.`]$", left, re.ASCII) or re.match(r"^[\w.`]", right, re.ASCII):
        return None
    # A terminal attribution may be omitted. Inside a sentence retain the relation,
    # including any negation and all following qualifications.
    qualified = assertion[:physical.start()] + reference + assertion[physical.end():]
    if projected := _attributed_body(rule, qualified):
        return projected
    # The clause detector also flags dotted names. Keep the verified operand
    # and all surrounding syntax, folding only its internal separators.
    operand = re.sub(r"\s*[.．]\s*", "_", physical[0])
    original = _fold(_rendered(assertion[:physical.start()] + operand + assertion[physical.end():]))
    if (
        not re.search(r"[\u3400-\u9fff]{2}", assertion)
        or not (_INLINE_ATTR_INTRO.search(left) and _INLINE_ATTR_FOLLOW.match(right))
        or contains_sql_clause_or_operator(original)
        or contains_sql_arithmetic(original)
        or re.search(
            r"::|[=<>+*/%&|^~\[\]~\-]|\b(?:in|is|between|like|where|and|or|div|mod|cast|xor)\b",
            original, re.ASCII,
        )
    ):
        return None
    matched = re.sub(r"\s+", "", _fold(physical[2]))
    label = "来源表" if matched == table else "来源字段"
    description = token.sub(label, assertion)
    if _unsafe_attributed_text(description):
        return None
    return AttributedDefinition(description, reference)


_DIMENSION_HEADER = re.compile(r"\|\s*维度\s*\|\s*可拆\s*\|\s*来源\s*\|\s*限制\s*\|")


def grouping_table_row(assertion):
    """Extract only the last row of a complete, single-row dimension table."""
    parts = assertion.strip().splitlines()
    if len(parts) == 4 and re.fullmatch(r"#{1,6}[ \t]+[^|\s][^|]*", parts[0]):
        parts = parts[1:]
    if (len(parts) == 3 and _DIMENSION_HEADER.fullmatch(parts[0].strip())
            and re.fullmatch(r"\|(?:\s*:?-{3,}:?\s*\|){4}", parts[1].strip())
            and (row := _GROUPING.fullmatch(parts[2].strip())) and row[3]):
        return row
    return None


def grouping_field(rule, *, include_formula: bool = False):
    if rule.statement_type != "definition" or (rule.formula and not include_formula):
        return None
    if row := _GROUPING.fullmatch(rule.assertion.strip()) or grouping_table_row(rule.assertion):
        # A three-cell capability row without field-specific ownership is physical dimension
        # evidence. Field-specific assertions and explicit four-cell declarations carry prose.
        if (
            row[3] is None
            and (rule.object or "").strip().strip("`").casefold() != row[2].casefold()
        ):
            return None
        return row[2].casefold()
    return None


def project_grouping(rule, field, label):
    # Include ticks in the boundaries so a qualified quoted name cannot match bare.
    token = re.compile(rf"(?<![\w.`])(`?){re.escape(field)}\1(?![\w.`])", re.I | re.ASCII)
    def replace(match):
        left = unicodedata.normalize("NFKC", match.string[:match.start()]).rstrip()
        right = unicodedata.normalize("NFKC", match.string[match.end():]).lstrip()
        if left.endswith(".") or right.startswith("."):
            return match[0]
        return label

    updates = {"assertion": f"可按{label}分组。"}
    for key in ("object", "applicable_scope", "display_label"):
        value = getattr(rule, key)
        if key == "display_label" and not value:
            value = rule.target
        if value:
            projected = token.sub(replace, value)
            if projected != value:
                updates[key] = re.sub(r" {2,}", " ", projected.strip())
    return rule.model_copy(update=updates)


def _technical_position(path):
    """Only schema-defined scalar bindings and references may contain physical names."""
    if not path:
        return False
    if path in (("name",), ("version",), ("ref",), ("content_sha256",)):
        return True
    parent, key = path[:-1], path[-1]
    if parent == ("sections",):
        return key in {"content_sha256", "section_anchor"}
    if parent == ("datasets",):
        return key in {"name", "source"}
    if parent == ("relationships",):
        return key in {"name", "from", "to", "from_columns", "to_columns", "cardinality"}
    if parent == ("ontology",):
        return key in {"concept", "extends", "type", "identify_by"}
    if parent == ("ontology", "relationships", "roles"):
        return key in {"name", "concept"}
    if parent == ("ontology", "relationships"):
        return key in {"name", "multiplicity"}
    if path[:2] == ("annotations", "semantica"):
        if parent[2:] in (("scenarios",), ("rules",), ("pending_metrics",)):
            return key in {"ref", "concept_refs", "depends_on_metrics", "overview_metrics"}
        if parent[2:] == ("scenarios", "metric_groups"):
            return key == "metrics"
    if parent == ("ontology", "annotations", "semantica") and key == "ref":
        return True
    if parent[-1:] == ("knowledge_refs",) and key in {"ref", "purpose"}:
        return parent[:-1] in {
            ("ontology", "annotations", "semantica"),
            ("annotations", "semantica", "pending_metrics"),
            ("annotations", "semantica", "scenarios"),
            ("metrics", "nonportable_extensions", "data"),
            ("datasets", "metrics", "nonportable_extensions", "data"),
        }
    relative = path[1:] if path[0] == "datasets" else path
    if relative and relative[0] in {"metrics", "fields"}:
        relative = relative[1:]
        if relative in (("name",), ("expression", "sql")):
            return True
        if relative[:-1] == ("expression", "nonportable_dialects"):
            return key in {"dialect", "expression"}
    if relative[:1] == ("relationships",):
        relative = relative[1:]
    if relative == ("nonportable_extensions", "vendor_name"):
        return True
    if relative[:2] != ("nonportable_extensions", "data"):
        return False
    binding = relative[2:]
    if len(binding) == 1:
        return key in {
            "ref", "grain", "required_filters", "supported_dimensions", "unsupported_dimensions",
            "depends_on_metrics", "approval_policy", "quality_report_sha256",
        }
    return (
        binding in (("metric_variants", "sql"), ("deprecated", "replacement_ref"))
        or len(binding) == 2 and binding[0] in {"dimension_roles", "partition_alignment"}
    )


def exposes_identifier(doc, restricted, *, executable_lines=None):
    """Inspect public prose, including nested annotations, independently of SQL bindings."""

    def unsafe(value, path=(), owner=None):
        if isinstance(value, dict):
            if path in (("metrics",), ("datasets", "metrics")):
                extensions = value.get("nonportable_extensions") or [{}]
                owner = extensions[0].get("data", {}).get("ref")
            return any(unsafe(item, (*path, key), owner) for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(unsafe(item, path, owner) for item in value)
        if not isinstance(value, str) or _technical_position(path):
            return False
        if path == ("markdown",):
            owner = doc.get("ref")
        elif path not in (("metrics", "description"), ("datasets", "metrics", "description")):
            owner = None
        for line in value.splitlines():
            # Executable facts can use an admitted logical alias. Only its exact
            # rendered field position is authorized, never values or notes.
            if executable_lines and owner:
                line = line.removeprefix(executable_lines.get((owner, value, line), ""))
            if _restricted(line, restricted):
                return True
        return False

    return unsafe(doc)


def project_public_prose(
    text: str,
    *,
    source_text: str | Sequence[str],
    restricted_identifiers: Collection[str] = (),
    allow_expression: bool = False,
    strict_sql: bool = True,
) -> PublicProse | None:
    parts, removed = [], []
    offset = 0
    while (start := text.find("[", offset)) != -1:
        end = _closing(text, start, "[", "]")
        if end is None:
            return None
        parts.append(text[offset:start])
        label = text[start + 1 : end]
        if not text.startswith("(", end + 1):
            parts.append(text[start : end + 1])
            offset = end + 1
            continue
        close = _closing(text, end + 1, "(", ")")
        if (
            close is None
            or (start and text[start - 1] in "!\\")
            or not any(ch.isalnum() for ch in label)
            or "](" in label
        ):
            return None
        destination = text[end + 2 : close]
        if not _DESTINATION.fullmatch(destination):
            return None
        parts.append(label)
        removed.append(destination)
        offset = close + 1
    projected = ("".join(parts) + text[offset:]).strip()
    normalized = unicodedata.normalize("NFKC", projected)
    excerpts = (source_text,) if isinstance(source_text, str) else source_text
    disallowed = (
        r"`|~~~|\]\s*[\[(]|\[\s*\]|\.md(?![a-z0-9_])"
        if strict_sql
        else r"~~~|\]\s*[\[(]|\[\s*\]|\.md(?![a-z0-9_])"
    )
    if (
        not any(ch.isalnum() for ch in projected)
        or (removed and not any(text.strip() in excerpt for excerpt in excerpts))
        or re.search(disallowed, unquote(normalized), re.I | re.ASCII)
        or (removed and projected.count("(") != projected.count(")"))
        or _restricted(normalized, restricted_identifiers)
        or validate_public_content(projected, restricted_identifiers=restricted_identifiers)
        or (strict_sql and unsafe_public_text(mask_title_separators(normalized)))
        or (not allow_expression and rule_has_expression(projected))
    ):
        return None
    return PublicProse(projected, tuple(removed))
