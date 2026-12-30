"""Chain resolution accepts bundle entries and declared compatibility ingresses."""
import json

import pytest

from wf.view.chain import compat_edges, resolve_chain


def write_manifest(path, entries):
    path.write_text(json.dumps({"patches": entries}), encoding="utf-8")


def part(before, after, seq):
    return f"pinball-{before}-{after}-{seq}-fixture.zip"


def entry(depends_on, version, parts, **extra):
    return {"depends_on": depends_on, "version": version, "enabled": True,
            "chain": list(parts), **extra}


def test_bundle_entry_spans_consecutive_sub_edges(tmp_path):
    manifest = tmp_path / "manifest.json"
    write_manifest(manifest, [entry("1.4.131", "1.4.133", [part("1.4.131", "1.4.132", 1),
                                                          part("1.4.132", "1.4.133", 1)])])
    edges = resolve_chain(manifest, [], "1.4.131", "1.4.133")
    assert [(edge["depends_on"], edge["version"]) for edge in edges] == [
        ("1.4.131", "1.4.132"), ("1.4.132", "1.4.133")]
    assert [edge["names"] for edge in edges] == [[part("1.4.131", "1.4.132", 1)],
                                                 [part("1.4.132", "1.4.133", 1)]]


def test_bundle_entry_must_chain_without_holes(tmp_path):
    manifest = tmp_path / "manifest.json"
    write_manifest(manifest, [entry("1.4.131", "1.4.133", [part("1.4.131", "1.4.132", 1),
                                                          part("1.4.133", "1.4.134", 1)])])
    with pytest.raises(ValueError, match="does not match manifest edge"):
        resolve_chain(manifest, [], "1.4.131", "1.4.133")


def test_second_ingress_into_a_reachable_version_is_compatibility(tmp_path):
    manifest = tmp_path / "manifest.json"
    write_manifest(manifest, [entry("1.4.100", "1.4.132", [part("1.4.100", "1.4.132", 1)]),
                              entry("1.4.132", "1.4.133", [part("1.4.132", "1.4.133", 1)]),
                              entry("1.4.131", "1.4.133", [part("1.4.131", "1.4.133", 1)])])
    edges = resolve_chain(manifest, [], "1.4.100", "1.4.133")
    assert [edge["version"] for edge in edges] == ["1.4.132", "1.4.133"]
    compatibility = compat_edges(manifest, [], "1.4.100", "1.4.133")
    assert [(edge["depends_on"], edge["version"], edge["names"]) for edge in compatibility] == [
        ("1.4.131", "1.4.133", [part("1.4.131", "1.4.133", 1)])]


def test_two_reachable_ingresses_into_one_version_stay_ambiguous(tmp_path):
    manifest = tmp_path / "manifest.json"
    write_manifest(manifest, [entry("1.4.131", "1.4.132", [part("1.4.131", "1.4.132", 1)]),
                              entry("1.4.131", "1.4.133", [part("1.4.131", "1.4.133", 1)]),
                              entry("1.4.132", "1.4.133", [part("1.4.132", "1.4.133", 1)])])
    with pytest.raises(ValueError, match="ambiguous manifest edge"):
        resolve_chain(manifest, [], "1.4.131", "1.4.133")


def test_same_edge_with_conflicting_names_stays_ambiguous(tmp_path):
    manifest = tmp_path / "manifest.json"
    write_manifest(manifest, [entry("1.4.131", "1.4.132", [part("1.4.131", "1.4.132", 1)]),
                              entry("1.4.131", "1.4.132", [part("1.4.131", "1.4.132", 1),
                                                          part("1.4.131", "1.4.132", 2)])])
    with pytest.raises(ValueError, match="ambiguous manifest edge"):
        resolve_chain(manifest, [], "1.4.131", "1.4.132")
