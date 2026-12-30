"""Resolve a unique manifest dependency chain and its ordered ZIP parts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from .archive_index import index_zip_names

VERSION = re.compile(r"^\d+\.\d+\.\d+$")
ARCHIVE = re.compile(r"^pinball-(\d+\.\d+\.\d+)-(\d+\.\d+\.\d+)-(\d+)-.+\.zip$")


def version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError(f"invalid version: {value!r}")
    return tuple(int(part) for part in value.split("."))


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def archive_names(entry):
    """Order the parts of one entry; a bundle may span consecutive edges.

    A plain edge keeps the historical requirement that every part names the
    entry's own ``depends_on -> version``. A bundle lists consecutive
    sub-edges (for example ``1.4.90 -> 1.4.91`` parts inside an entry that
    declares ``1.4.90 -> 1.4.102``); the parts still have to start at
    ``depends_on``, end at ``version`` and chain without holes.
    """
    names = entry.get("chain") or [entry.get("archive")]
    if not isinstance(names, list) or not names:
        raise ValueError("manifest patch requires an archive or chain")
    sequences, order = {}, []
    for name in names:
        match = ARCHIVE.fullmatch(name) if isinstance(name, str) else None
        if match is None:
            raise ValueError(f"archive name does not match manifest edge: {name!r}")
        edge = match.group(1), match.group(2)
        if edge not in sequences:
            sequences[edge] = []
            order.append(edge)
        sequences[edge].append((int(match[3]), name))
    for edge, parts in sequences.items():
        parts.sort()
        if [number for number, _ in parts] != list(range(1, len(parts) + 1)):
            raise ValueError(f"duplicate or missing archive seq: {names}")
    if (order[0][0] != entry["depends_on"] or order[-1][1] != entry["version"]
            or any(order[index - 1][1] != order[index][0] for index in range(1, len(order)))):
        raise ValueError(f"archive name does not match manifest edge: {names[0]!r}")
    return [name for edge in order for _, name in sequences[edge]]


def archive_edges(entry):
    """Split an entry into its ordered ``from -> to`` sub-edges."""
    edges = {}
    for name in archive_names(entry):
        match = ARCHIVE.fullmatch(name)
        edges.setdefault(match.group(1, 2), []).append(name)
    return [(source, target, parts) for (source, target), parts in edges.items()]


def manifest_entries(manifest, directories, manifests=None):
    files = {Path(manifest)}
    if manifests is None:
        for directory in directories:
            files.update(path for path in directory.glob("manifest*.json")
                         if not path.name.startswith("manifest-entry-"))
    else:
        files.update(manifests)
    entries = []
    for filename in sorted(files):
        data = json.loads(filename.read_text(encoding="utf-8-sig"))
        patches = data.get("patches", [data]) if isinstance(data, dict) else None
        if not isinstance(patches, list):
            raise ValueError(f"invalid manifest patches: {filename}")
        for entry in patches:
            if not isinstance(entry, dict):
                raise ValueError(f"invalid manifest entry: {filename}")
            if entry.get("type", "patch") == "patch":
                entries.append(entry)
    return entries


def manifest_tip(manifest, directories, base_version, manifests=None):
    """Use the highest enabled manifest version; never fall back across a gap."""
    versions = [base_version]
    for entry in manifest_entries(manifest, directories, manifests):
        if entry.get("enabled", True) is False:
            continue
        target = entry.get("version")
        if target is not None:
            version(target)  # Invalid enabled versions must not be silently skipped.
            versions.append(target)
    tip = max(versions, key=version)
    resolve_chain(manifest, directories, base_version, tip, manifests)
    return tip


def _chain_graph(manifest, directories, base_version, tip, manifests=None):
    """Collect every enabled edge in range and the versions reachable from base.

    Edges are keyed by ``(depends_on, version)`` so that one version may carry a
    second, declared entry edge (a compatibility ingress). Only the edge whose
    source is reachable from ``base_version`` becomes the chain edge.
    """
    lower, upper = version(base_version), version(tip)
    if upper < lower:
        raise ValueError("tip precedes the configured store base version")
    edges, enabled_states = {}, {}
    for entry in manifest_entries(manifest, directories, manifests):
        target = entry.get("version")
        # Disabled authoring templates can contain a version placeholder. They
        # are not chain edges; real disabled versions still participate in
        # conflict detection so an older manifest cannot resurrect them.
        if entry.get("enabled") is False and (not isinstance(target, str) or not VERSION.fullmatch(target)):
            continue
        if target is None or not (lower < version(target) <= upper):
            continue
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"manifest enabled must be boolean: {target}")
        if target in enabled_states and enabled_states[target] != enabled:
            raise ValueError(f"conflicting manifest enabled state for {target}")
        enabled_states[target] = enabled
        if not enabled:
            continue
        previous = entry.get("depends_on")
        if version(previous) >= version(target):
            raise ValueError(f"non-forward manifest edge: {previous} -> {target}")
        names = archive_names(entry)
        integrity = {}
        for item in entry.get("archive_integrity", []):
            name = item.get("name")
            if name not in names:
                raise ValueError(f"integrity references archive outside edge: {name}")
            for field in ("sha256", "size"):
                if field not in item:
                    continue
                old = integrity.setdefault(name, {}).setdefault(field, item[field])
                if old != item[field]:
                    raise ValueError(f"conflicting manifest {field}: {name}")
        for source, sub_target, parts in archive_edges(entry):
            if version(source) < lower:
                continue  # Below the configured baseline: out of scope, not a chain edge.
            key = source, sub_target
            edge = edges.get(key)
            if edge is None:
                edge = edges[key] = {"version": sub_target, "depends_on": source,
                                     "names": list(parts), "integrity": {}}
            elif edge["names"] != list(parts):
                raise ValueError(f"ambiguous manifest edge for {sub_target}")
            for name in parts:
                expected = edge["integrity"].setdefault(name, {})
                for field, value in integrity.get(name, {}).items():
                    if expected.setdefault(field, value) != value:
                        raise ValueError(f"conflicting manifest {field}: {name}")
    reachable, pending = {base_version}, [base_version]
    while pending:
        current = pending.pop()
        for source, target in edges:
            if source == current and target not in reachable:
                reachable.add(target)
                pending.append(target)
    return edges, reachable


def resolve_chain(manifest, directories, base_version, tip, manifests=None):
    edges, reachable = _chain_graph(manifest, directories, base_version, tip, manifests)
    if tip not in reachable:
        raise ValueError(f"manifest chain gap: cannot reach {tip} from {base_version}")
    reverse, current = [], tip
    while current != base_version:
        incoming = [key for key in edges if key[1] == current and key[0] in reachable]
        if len(incoming) > 1:
            raise ValueError(f"ambiguous manifest edge for {current}")
        if not incoming:
            raise ValueError(f"manifest chain gap: cannot reach {current} from {base_version}")
        edge = edges[incoming[0]]
        reverse.append(edge)
        current = edge["depends_on"]
    return list(reversed(reverse))


def compat_edges(manifest, directories, base_version, tip, manifests=None):
    """Declared edges that enter a reachable version from outside the chain.

    These are compatibility ingresses: a client already sitting on the edge's
    source version can jump straight to the reachable target. They are not part
    of the chain, but their archives still belong to the release inventory.
    """
    edges, reachable = _chain_graph(manifest, directories, base_version, tip, manifests)
    return [edge for (source, target), edge in edges.items()
            if source not in reachable and target in reachable]


def resolve_archives(edges, directories):
    archives, records = [], []
    # A discovery pass often finds several hard links to one physical archive.
    # Hash each physical input once within this call, never across verifications.
    physical_hashes = {}

    def identity(stat):
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    def candidate_digest(candidate, stat):
        key = identity(stat)
        shareable = stat.st_dev and stat.st_ino and stat.st_nlink > 1
        if shareable and key in physical_hashes:
            return physical_hashes[key]
        value = digest(candidate)
        if identity(candidate.stat()) != key:
            raise ValueError(f"archive changed while hashing: {candidate.name}")
        if shareable:
            physical_hashes[key] = value
        return value

    found = index_zip_names(directories, {name for edge in edges for name in edge["names"]})
    for edge in edges:
        for name in edge["names"]:
            candidates = list(dict.fromkeys(found.get(name, [])))
            if not candidates:
                raise FileNotFoundError(f"manifest archive not found in configured directories: {name}")
            expected = edge["integrity"].get(name, {})
            if "sha256" in expected and (not isinstance(expected["sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", expected["sha256"])):
                raise ValueError(f"invalid manifest SHA-256: {name}")
            if "size" in expected and (type(expected["size"]) is not int or expected["size"] < 0):
                raise ValueError(f"invalid manifest archive size: {name}")
            matching = []
            for candidate in candidates:
                stat = candidate.stat()
                if "size" in expected and stat.st_size != expected["size"]:
                    continue
                sha256 = candidate_digest(candidate, stat)
                if "sha256" in expected and sha256 != expected["sha256"]:
                    continue
                matching.append((candidate, sha256))
            if not matching:
                raise ValueError(f"manifest archive integrity mismatch: {name}")
            hashes = {sha256 for _, sha256 in matching}
            if len(hashes) != 1:
                raise ValueError(f"same-named archive has conflicting bytes: {name}")
            sha256 = hashes.pop()
            archives.append(matching[0][0])
            records.append({"name": name, "sha256": sha256})
    return archives, records
