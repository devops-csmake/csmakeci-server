"""
csmakefile / .csmakeci parser.

csmakefiles are INI-ish: sections are [Type@id], values can span lines.
Aspect sections use [&Type@id target-name] format.
Special sections use [~~name~~] format.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from typing import Any

SECTION_RE = re.compile(r"^\[(?P<type>[^@&~\]]+)@(?P<id>[^\]]*)\]\s*$")
ASPECT_RE  = re.compile(r"^\[&(?P<type>[^@\]]+)@(?P<id>[^\]]*)\]\s*$")
SPECIAL_RE = re.compile(r"^\[~~(?P<name>[^~]+)~~\]\s*$")


def parse_csmake(path_or_text, is_text: bool = False) -> list[dict[str, Any]]:
    """Parse a csmakefile / .csmakeci file into ordered sections."""
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    last_key: str | None = None

    if is_text:
        lines = path_or_text.splitlines()
    else:
        import pathlib
        p = pathlib.Path(path_or_text)
        if not p.exists():
            return []
        lines = p.read_text().splitlines()

    for raw in lines:
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue

        m_special = SPECIAL_RE.match(line)
        m_aspect  = ASPECT_RE.match(line)
        m_section = SECTION_RE.match(line)

        if m_special:
            if current:
                sections.append(current)
            current = {
                "type": f"~~{m_special['name']}~~",
                "id": "",
                "kind": "special",
                "options": OrderedDict(),
            }
            last_key = None
            continue

        if m_aspect:
            if current:
                sections.append(current)
            full_id = m_aspect["id"]
            parts = full_id.split(None, 1)
            current = {
                "type": m_aspect["type"],
                "id": full_id,
                "target": parts[0] if len(parts) == 2 else None,
                "aspect_name": parts[1] if len(parts) == 2 else full_id,
                "kind": "aspect",
                "options": OrderedDict(),
            }
            last_key = None
            continue

        if m_section:
            if current:
                sections.append(current)
            current = {
                "type": m_section["type"],
                "id": m_section["id"],
                "kind": "section",
                "options": OrderedDict(),
            }
            last_key = None
            continue

        if current is None:
            continue

        if "=" in line and not line.startswith((" ", "\t")):
            key, _, value = line.partition("=")
            key = key.strip()
            current["options"][key] = value.strip()
            last_key = key
        elif last_key:
            current["options"][last_key] += "\n" + line.strip()

    if current:
        sections.append(current)
    return sections


def extract_flow(section: dict[str, Any]) -> list[list[list[str]]]:
    """Extract the step flow from a command/subcommand section.

    Returns a list of sequential groups (one per ordered key).
    Each sequential group is a list of parallel groups.
    Each parallel group is a list of step IDs (& = parallel).
    """
    step_keys = sorted(
        [k for k in section["options"]
         if k not in ("description", "**default", "**phases", "**sequences")],
        key=lambda x: (len(x), x),
    )
    result = []
    for k in step_keys:
        value = section["options"].get(k, "") or ""
        groups = [g.strip() for g in value.split(",") if g.strip()]
        seq_group = []
        for group in groups:
            parallel = [n.strip() for n in group.split("&") if n.strip()]
            if parallel:
                seq_group.append(parallel)
        if seq_group:
            result.append(seq_group)
    return result


def extract_buckets(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract file bucket declarations from **files and **maps options."""
    buckets: list[dict] = []
    seen: set = set()
    for s in sections:
        src_id = f"{s['type']}@{s['id']}"
        files_opt = s["options"].get("**files", "")
        if files_opt:
            for m in re.finditer(r"<\s*([\w\-]+)\s*\(([^)]+)\)\s*>", files_opt):
                bid = m.group(1).strip()
                btype = m.group(2).strip()
                key = (bid, src_id)
                if key not in seen:
                    seen.add(key)
                    buckets.append({"id": bid, "type": btype, "origin": src_id, "kind": "declared"})
        maps_opt = s["options"].get("**maps", "")
        if maps_opt:
            for m in re.finditer(r"<\s*([\w\-]+)?\s*(?:\(([^)]+)\))?\s*>", maps_opt):
                bid = (m.group(1) or "").strip()
                btype = (m.group(2) or "").strip()
                if bid:
                    key = (bid, src_id)
                    if key not in seen and not any(b["id"] == bid for b in buckets):
                        seen.add(key)
                        buckets.append({"id": bid, "type": btype, "origin": src_id, "kind": "derived"})
    return buckets


def build_section_map(sections: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {s["id"]: s for s in sections if s["kind"] not in ("special", "aspect")}


def get_phases(sections: list[dict[str, Any]]) -> list[str]:
    for s in sections:
        if s["kind"] == "special":
            return [k for k in s["options"]
                    if not k.startswith("**") and k != "description"]
    return ["clean", "build", "test", "package"]


def get_aspects_by_target(sections: list[dict[str, Any]]) -> dict[str, list[dict]]:
    result: dict[str, list] = {}
    for s in sections:
        if s["kind"] == "aspect" and s.get("target"):
            result.setdefault(s["target"], []).append(s)
    return result


def collect_referenced_ids(cmd_section: dict, section_map: dict) -> set[str]:
    referenced: set[str] = set()
    def walk(sec):
        for groups in extract_flow(sec):
            for parallel in groups:
                for step_id in parallel:
                    if step_id not in referenced:
                        referenced.add(step_id)
                        child = section_map.get(step_id)
                        if child and child["type"] == "subcommand":
                            walk(child)
    walk(cmd_section)
    return referenced


def build_flow_tree(cmd_section: dict, section_map: dict, depth: int = 0) -> list:
    """Convert a flow into a nested tree ready for template rendering.

    Returns list of sequential columns.
    Each column is a list of parallel groups.
    Each group is a list of node dicts: {type, section, children?}.
    """
    flow = extract_flow(cmd_section)
    result = []
    for groups in flow:
        col = []
        for parallel in groups:
            pg = []
            for step_id in parallel:
                sec = section_map.get(step_id)
                if sec is None:
                    pg.append({"kind": "missing", "id": step_id})
                elif sec["type"] == "subcommand" and depth < 4:
                    pg.append({
                        "kind": "subcommand",
                        "section": sec,
                        "children": build_flow_tree(sec, section_map, depth + 1),
                    })
                else:
                    pg.append({"kind": "step", "section": sec})
            if pg:
                col.append(pg)
        if col:
            result.append(col)
    return result
