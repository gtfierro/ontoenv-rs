from __future__ import annotations

import pickle
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from rdflib import Dataset, Graph, Literal, URIRef
from rdflib.namespace import OWL, RDF

from ontoenv import (
    OntoEnv,
    OntoEnvStore,
)
from ontoenv.rdflib_store import dataset_from_env, refresh_dataset_from_env


FIXTURES = Path(__file__).parent / "fixtures" / "rdflib_store"
DEMO_TTL = FIXTURES / "demo.ttl"
FIRST_TTL = FIXTURES / "first.ttl"
SECOND_TTL = FIXTURES / "second.ttl"


class DictGraphStore:
    def __init__(self) -> None:
        self.graphs: dict[str, Graph] = {}

    def add_graph(self, iri: str, graph: Graph, overwrite: bool = False) -> None:
        if not overwrite and iri in self.graphs:
            return
        self.graphs[iri] = graph

    def get_graph(self, iri: str) -> Graph:
        return self.graphs[iri]

    def graph_ids(self) -> list[str]:
        return list(self.graphs.keys())


@pytest.fixture
def persistent_env(tmp_path: Path):
    env = OntoEnv(path=tmp_path, recreate=True, offline=True)
    try:
        yield env
    finally:
        env.close()


@pytest.fixture
def temporary_env():
    env = OntoEnv(temporary=True, offline=True)
    try:
        yield env
    finally:
        env.close()


def _new_env(tmp_path: Path, temporary: bool) -> OntoEnv:
    if temporary:
        return OntoEnv(temporary=True, offline=True)
    return OntoEnv(path=tmp_path / "env", recreate=True, offline=True)


def test_standalone_store_is_empty_read_only() -> None:
    store = OntoEnvStore()
    graph = Graph(store=store, identifier=URIRef("urn:g"))
    s = URIRef("urn:s")
    p = URIRef("urn:p")
    o = Literal("value")
    with pytest.raises(ValueError, match="read-only snapshot"):
        graph.add((s, p, o))
    assert len(list(graph.query("SELECT ?o WHERE { <urn:s> <urn:p> ?o }"))) == 0
    assert len(list(store.contexts())) == 0


def test_dataset_from_env_auto_uses_rdf5d_for_persistent_env(persistent_env: OntoEnv) -> None:
    persistent_env.add(str(DEMO_TTL))
    persistent_env.flush()

    dataset = persistent_env.get_dataset()
    assert dataset.store._backend.backend_kind() == "rdf5d"

    rows = list(
        dataset.query(
            "SELECT ?label WHERE { GRAPH <urn:example:demo> { <urn:example:ahu1> <urn:example:hasLabel> ?label } }"
        )
    )
    assert [row.label for row in rows] == [Literal("AHU-1")]
    assert len(dataset.graph(URIRef("urn:example:demo"))) == 2

    with pytest.raises(ValueError, match="read-only snapshot"):
        dataset.graph(URIRef("urn:example:demo")).add(
            (URIRef("urn:example:ahu2"), URIRef("urn:example:hasLabel"), Literal("AHU-2"))
        )


def test_rdf5d_store_streams_grouped_contexts(persistent_env: OntoEnv, tmp_path: Path) -> None:
    triple = (URIRef("urn:shared:s"), URIRef("urn:shared:p"), Literal("shared"))
    for name in ("one", "two"):
        path = tmp_path / f"{name}.ttl"
        path.write_text(
            f'<urn:graph:{name}> a <http://www.w3.org/2002/07/owl#Ontology> .\n'
            '<urn:shared:s> <urn:shared:p> "shared" .\n'
        )
        persistent_env.add(str(path))
    persistent_env.flush()

    backend = persistent_env.get_dataset().store._backend
    rows = list(backend.triples(*triple, None))
    assert len(rows) == 1
    assert rows[0][0] == triple
    assert {str(context) for context in rows[0][1]} == {"urn:graph:one", "urn:graph:two"}

    one = list(backend.triples(*triple, URIRef("urn:graph:one")))
    assert len(one) == 1
    assert {str(context) for context in one[0][1]} == {"urn:graph:one"}

    # Every supported bound shape must preserve the same grouped row and
    # complete context set, including after a new snapshot is bound.
    dataset = persistent_env.get_dataset()
    backend = dataset.store._backend
    shapes = [
        (None, None, None),
        (triple[0], None, None),
        (None, triple[1], None),
        (None, None, triple[2]),
        (None, triple[1], triple[2]),
        (triple[0], triple[1], None),
        (triple[0], None, triple[2]),
        triple,
    ]
    for shape in shapes:
        matches = [row for row in backend.triples(*shape, None) if row[0] == triple]
        assert len(matches) == 1
        assert {str(context) for context in matches[0][1]} == {
            "urn:graph:one", "urn:graph:two"
        }
    assert list(backend.triples(URIRef("urn:absent"), None, None, None)) == []
    assert list(backend.triples(*triple, URIRef("urn:graph:absent"))) == []

    third = tmp_path / "third.ttl"
    third.write_text(
        '<urn:graph:third> a <http://www.w3.org/2002/07/owl#Ontology> .\n'
        '<urn:shared:s> <urn:shared:p> "shared" .\n'
    )
    persistent_env.add(str(third))
    persistent_env.flush()
    refresh_dataset_from_env(dataset, persistent_env)
    refreshed = list(dataset.store._backend.triples(*triple, None))
    assert len(refreshed) == 1
    assert {str(context) for context in refreshed[0][1]} == {
        "urn:graph:one", "urn:graph:two", "urn:graph:third"
    }


def test_local_closure_bound_shapes_and_patch(persistent_env: OntoEnv, tmp_path: Path) -> None:
    root = URIRef("urn:closure:root")
    leaf = URIRef("urn:closure:leaf")
    shared = (URIRef("urn:closure:s"), URIRef("urn:closure:p"), Literal("shared"))
    for name, import_name in (("root", leaf), ("leaf", None), ("other", None)):
        path = tmp_path / f"{name}.ttl"
        lines = [f"<urn:closure:{name}> a <{OWL.Ontology}> ."]
        if import_name is not None:
            lines.append(f"<urn:closure:{name}> <{OWL.imports}> <{import_name}> .")
        lines.append('<urn:closure:s> <urn:closure:p> "shared" .')
        lines.append(f"<urn:closure:{name}:only> <urn:closure:p> <urn:closure:o> .")
        path.write_text("\n".join(lines) + "\n")
        persistent_env.add(str(path), fetch_imports=False)
    persistent_env.flush()

    view, names = persistent_env.get_closure(str(root))
    assert set(names) == {str(root), str(leaf)}
    shapes = [
        (None, None, None),
        (shared[0], None, None),
        (None, shared[1], None),
        (None, None, shared[2]),
        (None, shared[1], shared[2]),
        (shared[0], shared[1], None),
        (shared[0], None, shared[2]),
        shared,
    ]
    for shape in shapes:
        assert list(view.triples(shape)).count(shared) == 1
    assert list(view.triples((URIRef("urn:absent"), None, None))) == []
    assert (URIRef("urn:closure:other:only"), shared[1], URIRef("urn:closure:o")) not in view
    assert list(view.triples((root, OWL.imports, leaf))) == []


def test_dataset_from_env_auto_falls_back_to_copy_for_temporary_env(temporary_env: OntoEnv) -> None:
    temporary_env.add(str(DEMO_TTL))

    dataset = temporary_env.get_dataset()
    assert dataset.store._backend.backend_kind() == "copy"
    rows = list(
        dataset.query(
            "SELECT ?label WHERE { GRAPH <urn:example:demo> { <urn:example:ahu1> <urn:example:hasLabel> ?label } }"
        )
    )
    assert [row.label for row in rows] == [Literal("AHU-1")]


def test_backend_rdf5d_rejects_temporary_and_graph_store_envs(temporary_env: OntoEnv) -> None:
    temporary_env.add(str(DEMO_TTL))
    with pytest.raises(ValueError, match="backend='rdf5d'"):
        dataset_from_env(temporary_env, mode="rdf5d")

    store = DictGraphStore()
    external_env = OntoEnv(graph_store=store, temporary=True)
    try:
        with pytest.raises(ValueError, match="backend='rdf5d'"):
            dataset_from_env(external_env, mode="rdf5d")
    finally:
        external_env.close()


def test_refresh_dataset_is_explicit(persistent_env: OntoEnv) -> None:
    persistent_env.add(str(FIRST_TTL))
    persistent_env.flush()

    dataset = persistent_env.get_dataset()
    assert dataset.store._backend.backend_kind() == "rdf5d"
    assert list(
        dataset.query(
            "SELECT ?label WHERE { GRAPH <urn:example:second> { <urn:example:second> <urn:example:hasLabel> ?label } }"
        )
    ) == []

    persistent_env.add(str(SECOND_TTL))
    persistent_env.flush()

    assert list(
        dataset.query(
            "SELECT ?label WHERE { GRAPH <urn:example:second> { <urn:example:second> <urn:example:hasLabel> ?label } }"
        )
    ) == []

    refresh_dataset_from_env(dataset, persistent_env)
    rows = list(
        dataset.query(
            "SELECT ?label WHERE { GRAPH <urn:example:second> { <urn:example:second> <urn:example:hasLabel> ?label } }"
        )
    )
    assert [row.label for row in rows] == [Literal("Second")]


def test_get_graph_view_survives_unrelated_snapshot_rewrite(persistent_env: OntoEnv) -> None:
    persistent_env.add(str(FIRST_TTL))
    persistent_env.flush()

    graph = persistent_env.get_graph("urn:example:first")
    before = set(graph.triples((None, None, None)))

    persistent_env.add(str(SECOND_TTL))
    persistent_env.flush()

    assert set(graph.triples((None, None, None))) == before


def test_get_graph_view_keeps_its_version_after_flush(
    persistent_env: OntoEnv, tmp_path: Path
) -> None:
    persistent_env.add(str(FIRST_TTL))
    persistent_env.flush()

    graph = persistent_env.get_graph("urn:example:first")
    sentinel = (
        URIRef("urn:example:first"),
        URIRef("urn:example:hasLabel"),
        Literal("First-Updated"),
    )
    assert sentinel not in set(graph.triples((None, None, None)))

    replacement = tmp_path / "first-updated.ttl"
    replacement.write_text(
        "\n".join(
            [
                "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
                "@prefix ex: <urn:example:> .",
                "",
                "<urn:example:first> a owl:Ontology .",
                'ex:first ex:hasLabel "First-Updated" .',
                "",
            ]
        )
    )
    persistent_env.add(str(replacement), overwrite=True)
    persistent_env.flush()

    assert sentinel not in set(graph.triples((None, None, None)))
    current = persistent_env.get_graph("urn:example:first")
    assert sentinel in current
    assert current.store is not graph.store


def test_dataset_from_env_with_other_store_forces_copy(persistent_env: OntoEnv) -> None:
    persistent_env.add(str(DEMO_TTL))
    persistent_env.flush()

    with pytest.raises(ValueError, match="requires an OntoEnvStore"):
        dataset_from_env(persistent_env, mode="rdf5d", store=Graph().store)

    dataset = dataset_from_env(persistent_env, store=Graph().store)
    rows = list(
        dataset.query(
            "SELECT ?label WHERE { GRAPH <urn:example:demo> { <urn:example:ahu1> <urn:example:hasLabel> ?label } }"
        )
    )
    assert [row.label for row in rows] == [Literal("AHU-1")]


def test_bound_namespaces_persist_across_reopen(tmp_path: Path) -> None:
    env = OntoEnv(path=tmp_path, recreate=True, offline=True)
    try:
        env.add(str(DEMO_TTL))
        env.bind_namespace("demo", "urn:example:")
        env.bind_namespace("custom", "urn:custom#")
        assert env.get_bound_namespaces() == {"demo": "urn:example:", "custom": "urn:custom#"}
        # The user prefix replaces the ontology's `ex:` for the same namespace.
        namespaces = env.get_namespaces()
        assert namespaces["demo"] == "urn:example:"
        assert "ex" not in namespaces
    finally:
        env.close()

    env = OntoEnv(path=tmp_path, offline=True)
    try:
        assert env.get_bound_namespaces() == {"demo": "urn:example:", "custom": "urn:custom#"}
        dataset = env.get_dataset()
        bound = {prefix: str(ns) for prefix, ns in dataset.namespaces()}
        assert bound["demo"] == "urn:example:"
        assert bound["custom"] == "urn:custom#"
        assert "@prefix demo: <urn:example:>" in dataset.serialize(format="trig")

        assert env.unbind_namespace("custom") is True
        assert env.unbind_namespace("custom") is False
    finally:
        env.close()

    env = OntoEnv(path=tmp_path, offline=True)
    try:
        assert env.get_bound_namespaces() == {"demo": "urn:example:"}
    finally:
        env.close()


@pytest.mark.parametrize(
    ("prefix", "existing_namespace"),
    [("schema", None), ("chosen", "urn:old#")],
)
def test_copy_dataset_saved_prefix_replaces_collision(
    persistent_env: OntoEnv, prefix: str, existing_namespace: str | None
) -> None:
    persistent_env.add(str(DEMO_TTL))
    persistent_env.bind_namespace(prefix, "urn:example:")

    destination = None
    if existing_namespace is not None:
        destination = Dataset()
        destination.bind(prefix, URIRef(existing_namespace))
        destination.bind("preferred", URIRef("urn:example:"))

    dataset = persistent_env.copy_dataset(destination)
    if destination is not None:
        assert dataset is destination
    bound = dict(dataset.namespaces())
    assert bound[prefix] == URIRef("urn:example:")
    assert dataset.store.prefix(URIRef("urn:example:")) == prefix
    assert bound.get(f"{prefix}1") != URIRef("urn:example:")
    serialized = dataset.serialize(format="trig")
    assert f"@prefix {prefix}: <urn:example:>" in serialized
    assert f"{prefix}:ahu1" in serialized


def test_copy_dataset_ontology_prefix_preserves_destination_bindings(
    persistent_env: OntoEnv,
) -> None:
    persistent_env.add(str(DEMO_TTL))
    destination = Dataset()
    destination.bind("ex", URIRef("urn:destination#"))
    destination.bind("preferred", URIRef("urn:example:"))

    persistent_env.copy_dataset(destination)

    assert dict(destination.namespaces())["ex"] == URIRef("urn:destination#")
    assert destination.store.prefix(URIRef("urn:example:")) == "preferred"
    assert "preferred:ahu1" in destination.serialize(format="trig")


def test_refresh_resets_to_env_bindings(persistent_env: OntoEnv) -> None:
    persistent_env.add(str(DEMO_TTL))
    persistent_env.flush()
    dataset = persistent_env.get_dataset()
    dataset.bind("session", URIRef("urn:session#"))

    persistent_env.bind_namespace("persisted", "urn:persisted#")
    refresh_dataset_from_env(dataset, persistent_env)

    bound = {prefix: str(ns) for prefix, ns in dataset.namespaces()}
    assert "session" not in bound
    assert bound["persisted"] == "urn:persisted#"
    assert bound["ex"] == "urn:example:"


def _write_import_pair(directory: Path) -> tuple[Path, Path]:
    root = directory / "root.ttl"
    root.write_text(
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
        "@prefix rt: <urn:root#> .\n"
        "<urn:root> a owl:Ontology ; owl:imports <urn:dep> .\n"
        "rt:a rt:p rt:b .\n"
    )
    dep = directory / "dep.ttl"
    dep.write_text(
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
        "@prefix dep: <urn:dep#> .\n"
        "<urn:dep> a owl:Ontology .\n"
        "dep:x dep:p dep:y .\n"
    )
    return root, dep


@pytest.mark.parametrize("temporary", [False, True])
def test_views_carry_env_namespaces(tmp_path: Path, temporary: bool) -> None:
    src = tmp_path / "src"
    src.mkdir()
    root, dep = _write_import_pair(src)
    env = _new_env(tmp_path, temporary)
    try:
        env.add(str(dep))
        env.add(str(root))
        env.flush()
        if not temporary:
            env.bind_namespace("mine", "urn:mine#")

        closure, _ = env.get_closure("urn:root")
        assert closure.namespace("rt") == "urn:root#"
        assert closure.namespace("dep") == "urn:dep#"
        if not temporary:
            assert closure.namespace("mine") == "urn:mine#"
        turtle = closure.serialize(format="turtle")
        assert "@prefix dep: <urn:dep#>" in turtle
        assert "@prefix rt: <urn:root#>" in turtle

        pairs = dict(closure.namespaces())
        assert pairs["dep"] == URIRef("urn:dep#")
        with pytest.raises(TypeError):
            _ = closure.namespaces["dep"]

        union, _ = env.get_union(["urn:dep"])
        assert union.namespace("dep") == "urn:dep#"
        assert union.namespace("rt") is None
    finally:
        env.close()


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("kind", ["closure", "union"])
def test_view_pickle_round_trip(tmp_path: Path, temporary: bool, kind: str) -> None:
    src = tmp_path / "src"
    src.mkdir()
    root, dep = _write_import_pair(src)
    for path in (root, dep):
        with path.open("a") as ttl:
            ttl.write('<urn:shared> <urn:label> "shared"@en .\n')
    with dep.open("a") as ttl:
        ttl.write('[] <urn:count> 42 .\n')
    env = _new_env(tmp_path, temporary)
    named_triples = "SELECT ?g ?s ?p ?o WHERE { GRAPH ?g { ?s ?p ?o } }"
    try:
        for path in (root, dep, DEMO_TTL):
            env.add(str(path))
        env.flush()
        if kind == "closure":
            view, _ = env.get_closure("urn:root")
        else:
            view, _ = env.get_union(["urn:root", "urn:dep"])
        view.bind("local", "urn:local:")
        view.base = "urn:base:"
        triples = set(view)
        named = set(view.query(named_triples))
        namespaces = dict(view.namespaces())
        identifier = view.identifier
        payload = pickle.dumps(view)
    finally:
        env.close()

    restored = pickle.loads(payload)
    assert type(restored) is type(view)
    assert restored.identifier == identifier
    assert restored.base == "urn:base:"
    assert set(restored) == triples
    assert len(restored) == len(triples)
    assert set(restored.query(named_triples)) == named
    assert restored.query('ASK { <urn:shared> <urn:label> "shared"@en }').askAnswer
    if kind == "closure":
        for clause, expected in [
            ("FROM <urn:root>", True),
            ("FROM <urn:missing>", False),
            ("FROM NAMED <urn:root>", False),
        ]:
            query = f"ASK {clause} {{ ?s <urn:label> ?o }}"
            assert view.query(query).askAnswer is expected
            assert restored.query(query).askAnswer is expected
        query = "ASK FROM <urn:root> { GRAPH <urn:root> { ?s ?p ?o } }"
        assert not view.query(query).askAnswer
        assert not restored.query(query).askAnswer
    assert dict(restored.namespaces()) == namespaces
    with pytest.raises(ValueError, match="read-only"):
        restored.remove((None, None, None))


@pytest.mark.parametrize("through_snapshot", [False, True])
def test_aliased_closure_pickle_preserves_projected_graph(
    persistent_env: OntoEnv, tmp_path: Path, through_snapshot: bool
) -> None:
    source = tmp_path / "aliased.ttl"
    source.write_text(
        "<urn:root> a <http://www.w3.org/2002/07/owl#Ontology> .\n"
        "<urn:subject> <urn:predicate> <urn:alias> .\n"
    )
    persistent_env.add(str(source))
    persistent_env.add_alias("urn:alias", "urn:root")
    if through_snapshot:
        with persistent_env.snapshot() as snapshot:
            view, members = snapshot.view_closure("urn:alias")
    else:
        view, members = persistent_env.get_closure("urn:alias")

    restored = pickle.loads(pickle.dumps(view))
    assert members == ["urn:root"]
    assert len(view) == len(restored) == 2
    assert set(view) == set(restored)
    for graph in (view, restored):
        assert graph.query("ASK FROM <urn:alias> { ?s ?p ?o }").askAnswer
        assert graph.query("ASK { GRAPH <urn:alias> { ?s ?p ?o } }").askAnswer
        assert not graph.query("ASK FROM <urn:root> { ?s ?p ?o }").askAnswer


@pytest.mark.parametrize("temporary", [False, True])
def test_aliased_closure_exposes_one_graph_on_every_backend(
    tmp_path: Path, temporary: bool
) -> None:
    source = tmp_path / "aliased.ttl"
    source.write_text(
        "<urn:root> a <http://www.w3.org/2002/07/owl#Ontology> .\n"
        "<urn:subject> <urn:predicate> <urn:object> .\n"
    )
    env = _new_env(tmp_path, temporary)
    try:
        env.add(str(source))
        env.add_alias("urn:alias", "urn:root")
        view, members = env.get_closure("urn:alias")
        assert members == ["urn:root"]
        graphs = {
            row.g for row in view.query("SELECT DISTINCT ?g { GRAPH ?g { ?s ?p ?o } }")
        }
        assert graphs == {URIRef("urn:alias")}
        assert [str(g.identifier) for g in view.store.contexts()] == ["urn:alias"]
        assert view.query("ASK FROM <urn:alias> { <urn:subject> ?p ?o }").askAnswer
    finally:
        env.close()


def test_managed_closure_exposes_synthesized_terms(tmp_path: Path) -> None:
    source = tmp_path / "undeclared.ttl"
    source.write_text("<urn:subject> <urn:predicate> 1 .")
    with OntoEnv(
        path=tmp_path / "env", recreate=True, offline=True, require_ontology_names=False
    ) as env:
        root = URIRef(env.add(str(source)))
        view, _ = env.get_closure(str(root))
        declaration = (root, RDF.type, OWL.Ontology)
        assert declaration in view
        assert list(view.triples((root, None, None))) == [declaration]
        assert list(view.triples((None, RDF.type, OWL.Ontology))) == [declaration]
        assert declaration in set(view)
        serialized = Graph().parse(data=view.serialize(), format="turtle")
        assert set(serialized) == set(view)
        restored = pickle.loads(pickle.dumps(view))
        assert set(restored) == set(view)


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("kind", ["closure", "union"])
def test_views_are_real_rdflib_graphs(tmp_path: Path, temporary: bool, kind: str) -> None:
    from rdflib import Namespace
    from rdflib.paths import OneOrMore

    src = tmp_path / "src"
    src.mkdir()
    root, dep = _write_import_pair(src)
    with dep.open("a") as ttl:
        ttl.write("<urn:shared> <urn:other> 1, 2 . <urn:another> <urn:other> 1 .\n")
    env = _new_env(tmp_path, temporary)
    try:
        env.add(str(dep))
        env.add(str(root))
        env.flush()
        if kind == "closure":
            view, _ = env.get_closure("urn:root")
        else:
            view, _ = env.get_union(["urn:dep"])
        dep_ns = Namespace("urn:dep#")

        assert isinstance(view, Graph)
        assert dict(view.namespaces())["dep"] == URIRef("urn:dep#")
        assert view.value(dep_ns.x, dep_ns.p) == dep_ns.y
        assert list(view.subject_objects(dep_ns.p)) == [(dep_ns.x, dep_ns.y)]
        assert list(view.triples((dep_ns.x, dep_ns.p / dep_ns.q, None))) == []
        assert list(view.triples((dep_ns.x, dep_ns.p | dep_ns.q, None)))
        assert list(view.triples((dep_ns.x, dep_ns.p * OneOrMore, None)))
        assert view.qname(dep_ns.x) == "dep:x"

        reference = Graph()
        reference += view
        for accessor in ("subjects", "predicates", "objects"):
            for unique in (True, False):
                assert Counter(getattr(view, accessor)(unique=unique)) == Counter(
                    getattr(reference, accessor)(unique=unique)
                )

        # operators round-trip through rdflib
        assert len(Graph() + view) == len(view)
        assert len(view + Graph()) == len(view)

        # prefixes bound on the view apply to queries; initNs/initBindings work
        rows = list(view.query("SELECT ?o WHERE { dep:x dep:p ?o }"))
        assert rows == [(dep_ns.y,)]
        rows = list(
            view.query(
                "SELECT ?s ?o WHERE { ?s ex:p ?o }",
                initNs={"ex": "urn:dep#"},
                initBindings={"s": dep_ns.x},
            )
        )
        assert rows == [(dep_ns.x, dep_ns.y)]

        # serialize returns self when given a destination
        assert view.serialize(destination=str(tmp_path / "out.ttl")) is view

        # read-only
        with pytest.raises(ValueError):
            view.add((dep_ns.x, dep_ns.p, dep_ns.y))
        with pytest.raises(ValueError):
            view.remove((None, None, None))
    finally:
        env.close()


_SHAPES_TTL = """\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <urn:ex#> .
<urn:data> a owl:Ontology .
ex:ok a ex:Thing ; ex:size 3 .
ex:missing a ex:Thing .
ex:big a ex:Thing ; ex:size 9 .
ex:Core a sh:NodeShape ; sh:targetNode ex:ok ;
  sh:property [ sh:path ex:size ; sh:minCount 1 ] .
ex:Sparql a sh:NodeShape ; sh:targetClass ex:Thing ;
  sh:sparql [ sh:message "no size" ;
    sh:select "SELECT $this WHERE { FILTER NOT EXISTS { $this <urn:ex#size> ?v } }" ] ;
  sh:sparql [ sh:message "too big" ;
    sh:select "SELECT ?value WHERE { $this <urn:ex#size> ?value . FILTER(?value > 5) }" ] .
"""


@pytest.mark.parametrize("temporary", [False, True])
def test_view_works_as_pyshacl_data_graph(tmp_path: Path, temporary: bool) -> None:
    import pyshacl
    from rdflib.namespace import SH

    shapes = tmp_path / "shapes.ttl"
    shapes.write_text(_SHAPES_TTL)
    env = _new_env(tmp_path, temporary)
    try:
        env.add(str(shapes))
        env.flush()
        view, _ = env.get_closure("urn:data")
        # pySHACL writes system triples into its *shapes* graph, so shapes
        # must be a mutable copy; the read-only view works as the data graph.
        # sh:sparql binds $this through initBindings, projected or not.
        conforms, report, _ = pyshacl.validate(view, shacl_graph=env.copy_graph("urn:data"))
        copied, _ = env.copy_closure("urn:data")
        expected, expected_report, _ = pyshacl.validate(
            copied, shacl_graph=env.copy_graph("urn:data")
        )
        assert not conforms and not expected

        def violations(graph: Graph) -> set[tuple[object, object]]:
            return {
                (graph.value(result, SH.focusNode), graph.value(result, SH.resultMessage))
                for result in graph.subjects(SH.resultSeverity, SH.Violation)
            }

        ex = "urn:ex#"
        assert violations(report) == violations(expected_report) == {
            (URIRef(ex + "missing"), Literal("no size")),
            (URIRef(ex + "big"), Literal("too big")),
        }
    finally:
        env.close()


def _query_targets(env: OntoEnv) -> dict[str, object]:
    closure, _ = env.get_closure("urn:root")
    union, _ = env.get_union(["urn:root", "urn:dep"])
    return {"closure": closure, "union": union, "dataset": env.get_dataset()}


_BOUND_QUERY_DATA = """
<urn:onto> a <http://www.w3.org/2002/07/owl#Ontology> .
<urn:a> <urn:p> <urn:b1> , <urn:b2> ; <urn:n> 1.0 .
<urn:c> <urn:p> <urn:b3> ; <urn:n> 2 .
<urn:b1> <urn:q> <urn:a> .
_:k <urn:bn> "blank" .
"""

_BOUND_QUERIES = [
    "SELECT ?v WHERE { ?x <urn:p> ?v }",
    "SELECT ?v WHERE { ?v <urn:q> ?x . ?s <urn:p> ?v }",
    "SELECT ?s ?v WHERE { ?s <urn:p> ?v FILTER(?s = ?x) }",
    "SELECT ?s WHERE { ?s <urn:n> ?v FILTER(?v = ?x) }",
    "SELECT ?s WHERE { ?s <urn:n> ?v FILTER(sameTerm(?v, ?x)) }",
    "SELECT ?v ?b WHERE { ?s <urn:p> ?v BIND(BOUND(?x) AS ?b) }",
    "SELECT ?v WHERE { ?s <urn:p> ?v FILTER NOT EXISTS { ?v <urn:q> ?x } }",
    "SELECT ?s (COUNT(?v) AS ?c) WHERE { ?s <urn:p> ?v FILTER(?s != ?x) } GROUP BY ?s",
    "SELECT ?v WHERE { { SELECT ?v WHERE { ?x <urn:p> ?v } ORDER BY DESC(?v) LIMIT 1 } }",
    "ASK { ?x <urn:p> <urn:b2> }",
    "ASK { FILTER(BOUND(?x)) }",
]


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("target", ["closure", "union"])
@pytest.mark.parametrize(
    "binding", [URIRef("urn:a"), URIRef("urn:c"), Literal(1)], ids=["a", "c", "one"]
)
def test_optimized_init_bindings_match_rdflib(
    tmp_path: Path, temporary: bool, target: str, binding: Any
) -> None:
    source = tmp_path / "bound.ttl"
    source.write_text(_BOUND_QUERY_DATA)
    reference = Graph().parse(source)
    env = _new_env(tmp_path, temporary)
    try:
        env.add(str(source))
        if target == "closure":
            view, _ = env.get_closure("urn:onto")
        else:
            view, _ = env.get_union(["urn:onto"])

        def rows(graph: Graph, query: str) -> Any:
            result = graph.query(query, initBindings={"x": binding})
            if result.type == "ASK":
                return result.askAnswer
            return sorted(tuple(map(str, row)) for row in result)

        for query in _BOUND_QUERIES:
            assert rows(view, query) == rows(reference, query), query

        # A blank node cannot be seeded into VALUES; it still binds.
        blank = next(view.subjects(URIRef("urn:bn"), None))
        result = view.query("SELECT ?v WHERE { ?x <urn:bn> ?v }", initBindings={"x": blank})
        assert [str(row.v) for row in result] == ["blank"]
    finally:
        env.close()


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("target", ["closure", "union", "dataset"])
def test_query_init_bindings_follow_rdflib(tmp_path: Path, temporary: bool, target: str) -> None:
    src = tmp_path / "src"
    src.mkdir()
    root, dep = _write_import_pair(src)
    env = _new_env(tmp_path, temporary)
    try:
        env.add(str(dep))
        env.add(str(root))
        env.flush()
        graph = _query_targets(env)[target]
        default_union = "GRAPH ?g { ?s ?p ?o }" if target == "dataset" else "?s ?p ?o"
        dep_x = URIRef("urn:dep#x")

        # Bound but not projected: restricts the pattern, absent from results.
        result = graph.query(
            f"SELECT ?o WHERE {{ {default_union} }}", initBindings={"s": dep_x}
        )
        assert [str(v) for v in result.vars] == ["o"]
        assert [row.o for row in result] == [URIRef("urn:dep#y")]

        # Projected binding is still returned as a column.
        result = graph.query(
            f"SELECT ?s ?o WHERE {{ {default_union} }}", initBindings={"s": dep_x}
        )
        assert [(row.s, row.o) for row in result] == [(dep_x, URIRef("urn:dep#y"))]

        # Under solution modifiers, and visible inside FILTER NOT EXISTS.
        result = graph.query(
            f"SELECT DISTINCT ?o WHERE {{ {default_union} "
            "FILTER NOT EXISTS { ?s <urn:none> ?x } } ORDER BY ?o LIMIT 5",
            initBindings={"s": dep_x},
        )
        assert [row.o for row in result] == [URIRef("urn:dep#y")]

        assert graph.query("ASK { FILTER(BOUND(?x)) }", initBindings={"x": dep_x}).askAnswer
        exists = f"ASK {{ FILTER EXISTS {{ {{ SELECT ?o WHERE {{ {default_union} }} }} }} }}"
        assert graph.query(exists, initBindings={"s": dep_x}).askAnswer
        assert not graph.query(exists, initBindings={"s": URIRef("urn:none")}).askAnswer

        # Also inside a subquery that does not project it.
        result = graph.query(
            f"SELECT ?o WHERE {{ {{ SELECT ?o WHERE {{ {default_union} }} }} }}",
            initBindings={"s": dep_x},
        )
        assert [row.o for row in result] == [URIRef("urn:dep#y")]

        minus = """
            SELECT ?s WHERE {
              { SELECT ?s WHERE { VALUES ?s { <urn:left> } } }
              MINUS { { SELECT ?t WHERE { VALUES ?t { <urn:right> } } } }
              FILTER(STRLEN("?unused") > 0)
            }
        """
        expected = [(URIRef("urn:left"),)]
        assert list(Graph().query(minus, initBindings={"unused": dep_x})) == expected
        assert list(graph.query(minus, initBindings={"unused": dep_x})) == expected
        assert list(graph.query(minus, initBindings={"unused": URIRef("relative")})) == expected
        # A binding used within both subqueries is still local to them when
        # their projections omit it.
        left = "VALUES (?s ?seed) { (<urn:left> <urn:seed>) }"
        right = "VALUES (?t ?seed) { (<urn:right> <urn:seed>) }"
        bound_minus = minus.replace("VALUES ?s { <urn:left> }", left).replace(
            "VALUES ?t { <urn:right> }", right
        )
        seed = {"seed": URIRef("urn:seed")}
        assert list(Graph().query(bound_minus, initBindings=seed)) == expected
        assert list(graph.query(bound_minus, initBindings=seed)) == expected
        assert list(graph.query(bound_minus, initBindings={"seed": dep_x})) == []
        shared = bound_minus.replace("?t", "?s").replace("<urn:right>", "<urn:left>")
        assert list(graph.query(shared, initBindings=seed)) == []

        # Bindings for variables the query never mentions are ignored.
        result = graph.query(
            f"SELECT ?o WHERE {{ {default_union} }}",
            initBindings={"s": dep_x, "unused": dep_x},
        )
        assert [row.o for row in result] == [URIRef("urn:dep#y")]
        assert graph.query(f"ASK {{ {default_union} }}", initBindings={"s": dep_x}).askAnswer
        assert not graph.query(
            f"ASK {{ {default_union} }}", initBindings={"s": URIRef("urn:none")}
        ).askAnswer
    finally:
        env.close()


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("target", ["closure", "union", "dataset"])
def test_prepared_queries_respect_graph_scope(tmp_path: Path, temporary: bool, target: str) -> None:
    from rdflib.plugins.sparql import prepareQuery

    src = tmp_path / "src"
    src.mkdir()
    root, dep = _write_import_pair(src)
    env = _new_env(tmp_path, temporary)
    try:
        env.add(str(dep))
        env.add(str(root))
        env.flush()
        graph = _query_targets(env)[target]
        pattern = "GRAPH ?g { ?s dep:p ?o }" if target == "dataset" else "?s dep:p ?o"
        prepared = prepareQuery(
            f"SELECT ?o WHERE {{ {pattern} }}", initNs={"dep": "urn:dep#"}
        )
        expected = graph.query(f"PREFIX dep: <urn:dep#> SELECT ?o WHERE {{ {pattern} }}")
        result = graph.query(prepared, initBindings={"s": URIRef("urn:dep#x")})
        assert [row.o for row in result] == [URIRef("urn:dep#y")]
        assert {row.o for row in graph.query(prepared)} == {row.o for row in expected}

        named = "urn:dep" if target != "closure" else "urn:root"
        scoped_queries = [
            (f"ASK FROM <{named}> {{ ?s <urn:dep#p> ?o }}", True),
            ("ASK FROM <urn:missing> { ?s ?p ?o }", False),
            (f"ASK {{ GRAPH <{named}> {{ ?s <urn:dep#p> ?o }} }}", True),
            ("ASK { GRAPH <urn:missing> { ?s ?p ?o } }", False),
        ]
        for query, expected_answer in scoped_queries:
            assert graph.query(query).askAnswer is expected_answer
            assert graph.query(prepareQuery(query)).askAnswer is expected_answer
        relative = "SELECT (<dep> AS ?o) WHERE {}"
        base = "https://example.org/"
        assert list(graph.query(relative, base=base)) == [(URIRef(base + "dep"),)]
        assert list(graph.query(prepareQuery(relative, base=base))) == [(URIRef(base + "dep"),)]
        explicit = "BASE <https://explicit.example/> " + relative
        assert list(graph.query(explicit, base=base)) == [(URIRef("https://explicit.example/dep"),)]
        assert set(graph.query(prepared, initNs={"dep": "urn:other#"})) == set(expected)
    finally:
        env.close()


def test_view_len_is_cached_until_backend_rebind(tmp_path: Path) -> None:
    from ontoenv import ViewGraph

    src = tmp_path / "src"
    src.mkdir()
    _, dep = _write_import_pair(src)
    env = OntoEnv(temporary=True, offline=True)
    try:
        env.add(str(dep))
        dataset = env.get_dataset()
        # Temporary envs rebind a dataset's backend in place on refresh; a
        # view sharing that backend must not keep serving the old length.
        view = ViewGraph(dataset.store._backend, ("urn:dep",))
        assert len(view) == 2
        assert len(view) == 2  # served from the cache

        dep.write_text(dep.read_text() + "<urn:dep#x> <urn:dep#p> <urn:dep#z> .\n")
        env.add(str(dep), overwrite=True)
        refresh_dataset_from_env(dataset, env)
        assert len(view) == len(set(view)) == 3
        assert bool(view)
    finally:
        env.close()
