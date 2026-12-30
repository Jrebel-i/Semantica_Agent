"""Join S04 mapping candidates to their exact A span and the same release's B schema."""

from collections import defaultdict
from functools import cached_property

from semantica_agent.modules.documents.semantic_extraction import MAPPING_FIELDS, _fold, _matches

from .sql_variant_admission import _table_parts


def _position(item, term):
    return (
        _fold(term).strip(),
        item["section_id"],
        item["start_line"],
        item["end_line"],
        item.get("start_offset"),
        item.get("end_offset"),
    )


class CandidateIndex:
    def __init__(self, manifest):
        self.manifest = manifest
        self.candidates = defaultdict(list)

    def load_document(self, data):
        self.candidates.clear()
        for item in data.get("candidates", []):
            if item.get("physical_mapping_blocked") or any(
                item.get(k) is not None for k in MAPPING_FIELDS
            ):
                self.candidates[_position(item, item["term"])].append(item)

    @cached_property
    def tables(self):
        # Only build this index for a release with explicit physical declarations.
        tables = defaultdict(list)
        quarantine = self.manifest["quarantine"]
        for node in self.manifest["graph"]:
            if node["zone"] != "B" or node["kind"] != "table" or node["id"] in quarantine:
                continue
            payload = node["payload"]
            name = _table_parts(payload["table_fqn"])
            if name and payload["query_policy"] == "queryable":
                for key in {name, name[-2:]}:
                    tables[key].append(payload)
        for ref in quarantine:
            if ref.startswith("table:"):
                name = _table_parts(ref[6:])
                tables.pop(name, None)
                tables.pop(name[-2:], None)
        return tables

    def _project(self, item, text):
        blocked = {"physical_mapping_blocked": True}
        if item.get("physical_mapping_blocked"):
            return blocked
        fields = {k: item[k] for k in MAPPING_FIELDS if item.get(k) is not None}
        if not all(k in fields for k in ("proposed_table_ref", "proposed_column")):
            return blocked
        folded = _fold(text)
        if any(
            not isinstance(v, str) or not _matches(v, folded, identifier=k != "proposed_predicate")
            for k, v in fields.items()
        ):
            return blocked
        if condition := fields.get("proposed_predicate"):
            from .semantic_verify import _grounded_filter_expression

            if not _grounded_filter_expression(condition, text):
                return blocked
        matches = self.tables.get(_table_parts(fields["proposed_table_ref"]), ())
        column = fields["proposed_column"].strip().split(".")[-1].casefold()
        if (
            len(matches) != 1
            or sum(c["name"].casefold() == column for c in matches[0]["columns"]) != 1
        ):
            return blocked
        return dict(fields, b_column_verified=True)

    def enrich(self, mention, text):
        if mention.get("statement_type") != "definition":
            return mention
        key = _position(mention, mention["normalized_term"])
        candidates = []
        for item in self.candidates.get(key, ()):
            evidence = self._project(item, text)
            if evidence not in candidates:
                candidates.append(evidence)
        return dict(mention, physical_candidates=candidates) if candidates else mention


def receipts_for(sources, fingerprint):
    result = []
    for row in sources:
        ids = {
            mid
            for link in row.rules
            if link["fingerprint"] == fingerprint
            for mid in link["mention_ids"]
        }
        for mention in row.mentions:
            if mention["mention_id"] in ids:
                result.extend(mention.get("physical_candidates", ()))
    return result
