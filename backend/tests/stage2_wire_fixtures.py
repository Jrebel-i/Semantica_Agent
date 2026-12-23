"""Encode canonical rule fixtures as model replies at the V3 gateway boundary."""

import json


def source_text(source):
    return "\n".join(text for _, text in source["rows"])


def pointer(source, text):
    if text:
        for line, row in source["rows"]:
            if text in row:
                return {"lines": [line, line]}
        if text in source_text(source):
            return {"lines": [source["rows"][0][0], source["rows"][-1][0]]}
    return {"lines": [0, 0]}


class WireGateway:
    def complete(self, *, request, **kwargs):
        payload = json.loads(json.loads(request)["messages"][1]["content"])
        result = self.respond(request=request, **kwargs)
        if not isinstance(result, dict) or "core_definitions" not in result:
            return result
        sources = {s["id"]: s for s in payload["sources"]}
        first = payload["sources"][0]
        claims = []
        ids = {}
        for group in (
            "core_definitions",
            "formulas_and_grains",
            "filters_and_exclusions",
            "exceptions_and_boundaries",
        ):
            for row in result.pop(group):
                claim = row.copy()
                ids[claim.pop("id")] = len(claims)
                claim.update(
                    pointer(sources.get(claim.get("source_id"), first), claim.pop("quote"))
                )
                claims.append(claim)
        result["claims"] = claims
        result.pop("source_coverage")
        result.pop("intra_batch_conflicts")
        for item in result.get("physical_evidence", []):
            i = item["claim_index"] = ids.get(item.pop("candidate_id", None), len(claims))
            source = sources.get(claims[i].get("source_id"), first) if i < len(claims) else first
            item["evidence"] = pointer(source, item.pop("formula_span", None))
            for f in item.get("filters", []):
                f["evidence"] = pointer(source, f.pop("source_span", None))
        return result
