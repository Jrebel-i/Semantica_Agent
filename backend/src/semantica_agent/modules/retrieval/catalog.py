"""Project a single verified release into authorized search and citation units."""

import json
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date

from semantica_agent.modules.builds.dimensions import binding_literal
from semantica_agent.modules.builds.public_assets import aliases as asset_aliases
from semantica_agent.modules.builds.public_assets import definition, sections


@dataclass(frozen=True)
class Unit:
    ref: str
    zone: str
    kind: str
    title: str
    text: str
    source: str
    links: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    eligible: bool = False
    anchor: str | None = None
    start_line: int | None = None
    end_line: int | None = None


def visible_sections(view, node):
    """Order verified, authorized chapters by source position, independently of heading text."""
    blocked = view.get("quarantine", {})
    ref = node["id"]
    if ref in blocked:
        return []
    return sorted(
        (
            (s, body)
            for s, body in sections(view, node)
            if ref + "#" + s["section_anchor"] not in blocked
        ),
        key=lambda item: (item[0]["start_line"], item[0]["end_line"], item[0]["section_anchor"]),
    )


def _assets(view, zones, table_refs):
    blocked = view.get("quarantine", {})
    nodes = {
        n["id"]: n
        for n in view["graph"]
        if n["zone"] == "C"
        and n["id"] not in blocked
        and (n["kind"] != "knowledge" or visible_sections(view, n))
    }
    for node in view["graph"]:
        ref = node["id"]
        zone = node["zone"]
        if zone not in zones or zone == "A" or ref in blocked:
            continue
        if zone == "B" and table_refs is not None and ref not in table_refs:
            continue
        data = node["payload"]
        title = data.get("display_name") or node.get("name") or ref
        source = node.get("file_path") or ref
        if node["kind"] == "knowledge":
            for section, body in visible_sections(view, node):
                anchor = section["section_anchor"]
                yield Unit(
                    ref + "#" + anchor,
                    zone,
                    "knowledge",
                    " / ".join(section["heading_path"]) or title,
                    body,
                    source,
                    tuple(node["reverse_refs"]),
                    (ref, title, *section["heading_path"]),
                    anchor=anchor,
                    start_line=section["start_line"],
                    end_line=section["end_line"],
                )
            continue
        aliases = asset_aliases(node, nodes)
        if zone == "C":
            data = definition(node, nodes)
        if literal := binding_literal(node):
            aliases = [literal.casefold()]
        links = node["sources"] + node["reverse_refs"]
        yield Unit(
            ref,
            zone,
            node["kind"],
            title,
            json.dumps(data, ensure_ascii=False, sort_keys=True),
            source,
            tuple(links),
            tuple(aliases),
            bool(node.get("sql_eligible")),
        )


def catalog(view, zones, *, candidates=None):
    table_refs = None
    if "B" in zones and candidates is not None:
        # B hits come from PG or a visible link. Link targets also appear in
        # paths, even when the target itself never reaches the shortlist.
        table_refs = {ref for scores in candidates.values() for ref in scores}
        for node in view["graph"]:
            if node["zone"] in zones and node["zone"] != "A":
                table_refs.update(node.get("sources", ()))
                table_refs.update(node["reverse_refs"])
    units = {item.ref: item for item in _assets(view, zones, table_refs)}
    # Graph edges name whole topics, while search units name chapters. Project
    # each visible topic to its first published chapter to bound one-hop expansion.
    topics = {}
    for ref, unit in units.items():
        if unit.zone == "C" and unit.kind == "knowledge":
            topics.setdefault(ref.partition("#")[0], ref)
    for ref, unit in units.items():
        if unit.zone == "C" and any(link.startswith("knowledge:") for link in unit.links):
            links = tuple(
                topics.get(link, link)
                for link in unit.links
                if not link.startswith("knowledge:") or link in topics or link in units
            )
            units[ref] = replace(unit, links=links)
    if "A" in zones:
        for c in view["chunks"]:
            if c["zone"] == "A":
                source = f"{c['doc_id']}@{c['version_id']} · {c['section_id']}"
                source += f" · L{c['start_line']}–{c['end_line']}"
                units[c["id"]] = Unit(
                    c["id"], "A", "document", c["text"].splitlines()[0][:120], c["text"], source
                )
    return units


def _active(mention, today):
    try:
        return (
            not mention["effective_from"] or date.fromisoformat(mention["effective_from"]) <= today
        ) and (not mention["effective_to"] or date.fromisoformat(mention["effective_to"]) >= today)
    except (TypeError, ValueError):
        return False


def supplements(view, units, direct, today, query):
    """Use an unambiguous passage, explicit scope or an approved mention link as the seed."""
    sections = defaultdict(list)
    for c in view["chunks"]:
        if c["zone"] == "A" and c["id"] in units:
            sections[c["source"]].append(c)
    approved = defaultdict(set)
    for ref in direct:
        for link in units[ref].links:
            approved[link].add(ref)
    terms = defaultdict(dict)
    choices = defaultdict(set)
    seeds = defaultdict(set)
    paths = defaultdict(set)
    for m in view["mentions"]:
        if not _active(m, today) or not m["normalized_term"]:
            continue
        key = (m["normalized_term"], m["business_domain"], m["applicable_scope"])
        for c in sections[m["version_id"] + ":" + m["section_id"]]:
            if c["start_line"] > m["end_line"] or c["end_line"] < m["start_line"]:
                continue
            ref = c["id"]
            for origin in approved[m["mention_id"]]:
                paths[ref].add(f"{origin} → {m['mention_id']} → {ref}")
                seeds[key].add(origin)
            if all(key):
                terms[key][ref] = m
                if ref in direct:
                    choices[ref].add(key)
    for ref, keys in choices.items():
        if len(keys) == 1:
            seeds[next(iter(keys))].add(ref)
            continue
        matched = {k for k in keys if k[0].casefold() in query}
        scoped = {k for k in matched if k[2].casefold() in query}
        if len(scoped or matched) == 1:
            seeds[next(iter(scoped or matched))].add(ref)
    for key, origins in seeds.items():
        for ref, m in terms[key].items():
            validity = f"{m['effective_from'] or '不限'}–{m['effective_to'] or '不限'}"
            paths[ref].add(
                f"{min(origins)} → {' · '.join(key)} · {validity} → {m['mention_id']} → {ref}"
            )
    return {ref: p for ref, p in paths.items() if ref not in direct}
