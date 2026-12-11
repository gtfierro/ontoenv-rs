"""rdflib ``Store`` implementation backed by an OntoEnv snapshot.

This module exposes :class:`OntoEnvStore` — a read-only rdflib ``Store`` that
serves SPARQL queries through the Rust backend — and the high-level helpers
:func:`dataset_from_env` and :func:`refresh_dataset_from_env`. End users
typically don't import from here directly; they call ``env.get_dataset()``
on an :class:`ontoenv.OntoEnv`, which delegates to :func:`dataset_from_env`.

Two backend strategies are available:

- ``rdf5d`` — zero-copy view backed by the selected immutable RDF5D
  artifact of a managed persistent env. Fastest open and lowest memory; not
  available for temporary envs or envs using a custom ``graph_store=``.
- ``copy`` — materialize the env's quads into an in-memory ``OxDataset`` once.
  Works for every env kind. Snapshot is independent of the env after the copy.

The ``auto`` mode picks ``rdf5d`` for managed persistent envs and falls back
to ``copy`` otherwise.
"""

from __future__ import annotations

from collections.abc import Generator, Iterable, Iterator, Mapping
from itertools import chain
from typing import Any, Literal, SupportsIndex

from rdflib import BNode, Dataset, Graph, URIRef, plugin
from rdflib.graph import DATASET_DEFAULT_GRAPH_ID
from rdflib.paths import Path as RdflibPath
from rdflib.query import Result
from rdflib.store import VALID_STORE, Store
from rdflib.term import Identifier, Node

from ontoenv._native import _RdfLibStoreBackend

Mode = Literal["auto", "rdf5d", "copy"]


def _context_identifier(context: Any) -> Any:
    if context is None:
        return None
    return getattr(context, "identifier", context)


def _inject_prefixes(query: str, init_ns: Mapping[str, Any] | None) -> str:
    if not init_ns:
        return query
    prefix_lines = [f"PREFIX {prefix}: <{namespace}>" for prefix, namespace in init_ns.items()]
    return "\n".join(prefix_lines + [query])


def _query_text(
    query: Any, init_ns: Mapping[str, Any] | None, base: str | None
) -> tuple[str, str | None]:
    """Recover the source and resolution context captured by RDFLib's prepareQuery."""
    if not isinstance(query, str):
        original = getattr(query, "_original_args", None)
        if original is None:
            raise NotImplementedError("this query object has no SPARQL source")
        source, _, base = original
        # RDFLib resolves prepared names at preparation time. Later bindings
        # on the calling graph must not change the meaning of the query.
        query = _inject_prefixes(source, dict(query.prologue.namespace_manager.namespaces()))
        return query, base
    return _inject_prefixes(query, init_ns), base


def _normalize_mode(mode: str) -> Mode:
    if mode not in {"auto", "rdf5d", "copy"}:
        raise ValueError(
            f"Unsupported snapshot backend: {mode!r} (expected 'auto', 'rdf5d', or 'copy')"
        )
    return mode  # type: ignore[return-value]


def _bind_dataset_namespaces(dataset: Dataset, env: Any) -> None:
    user_bindings = env.get_bound_namespaces()
    for prefix, namespace in env.get_namespaces().items():
        # Saved user choices take precedence over destination bindings;
        # ontology declarations preserve the destination's preferred prefixes.
        user_defined = prefix in user_bindings
        dataset.bind(prefix, URIRef(namespace), override=user_defined, replace=user_defined)


def add_triples_to_graph(graph: Graph, triples: Iterable[tuple[Any, Any, Any]]) -> None:
    """Add a batch of triples to ``graph``.

    Rust callers use this to avoid one Python function call per triple while
    materializing large closure copies.
    """
    add = graph.add
    for triple in triples:
        add(triple)


def _copy_env_into_store(env: Any, store: "OntoEnvStore") -> None:
    store._backend.bind_env_snapshot(env)


def dataset_from_snapshot(snapshot: Any, graph_names: list[str] | None = None) -> Dataset:
    """Build a fixed read-only Dataset over a committed catalog selection."""
    store = OntoEnvStore()
    store._bind_published(snapshot, graph_names=graph_names)
    return Dataset(store=store)


def _copy_graph_view(view: Any) -> Any:
    result = Graph()
    for triple in view:
        result.add(triple)
    for prefix, namespace in view.namespaces():
        result.bind(prefix, namespace, replace=True)
    return result


def _copy_dataset_view(view: Dataset) -> Dataset:
    result = Dataset()
    for context in view.graphs():
        if context.identifier == DATASET_DEFAULT_GRAPH_ID:
            continue
        target = result.graph(context.identifier)
        for triple in context:
            target.add(triple)
    for prefix, namespace in view.namespaces():
        result.bind(prefix, namespace, replace=True)
    return result


def dataset_from_env(
    env: Any,
    store: Store | None = None,
    mode: Mode = "auto",
) -> Dataset:
    """Return an ``rdflib.Dataset`` backed by an OntoEnv snapshot.

    Prefer ``env.get_dataset()`` or ``env.copy_dataset()`` in user code;
    this function is the underlying implementation.

    Args:
        env: An :class:`ontoenv.OntoEnv` instance.
        store: Optional existing rdflib ``Store`` to bind the Dataset to. If
            ``None``, a fresh :class:`OntoEnvStore` is created. If an
            :class:`OntoEnvStore` is passed, it is refreshed against ``env``
            using ``mode``. If any other ``Store`` is passed, ``mode='rdf5d'``
            is rejected and the env is copied into the store via rdflib.
        mode: ``"auto"``, ``"rdf5d"``, or ``"copy"``. See the module docstring.

    Returns:
        A read-only :class:`rdflib.Dataset` whose named graphs are keyed by
        ontology IRI, with namespaces bound from the env.
    """
    normalized_mode = _normalize_mode(mode)
    if store is None:
        store = OntoEnvStore.from_env(env, mode=normalized_mode)
        return Dataset(store=store)

    if isinstance(store, OntoEnvStore):
        store.refresh_from_env(env, mode=normalized_mode)
        return Dataset(store=store)

    if normalized_mode == "rdf5d":
        raise ValueError("backend='rdf5d' requires an OntoEnvStore instance")

    snapshot = env._published_snapshot()
    selected = snapshot if snapshot is not None else env
    dataset = Dataset(store=store)
    _bind_dataset_namespaces(dataset, selected)
    for ontology_name in selected.get_ontology_names():
        target_graph = dataset.graph(URIRef(ontology_name))
        source_graph = (
            snapshot.view_graph(ontology_name)
            if snapshot is not None else env.copy_graph(ontology_name)
        )
        target_graph += source_graph
    return dataset


def refresh_dataset_from_env(dataset: Dataset, env: Any) -> None:
    """Re-snapshot ``env`` into an existing OntoEnvStore-backed ``dataset``.

    Snapshots are point-in-time; subsequent ``env.add()`` / ``env.flush()``
    calls aren't reflected in the Dataset until you call this. The originally
    chosen backend (``rdf5d`` vs ``copy``) is preserved.

    Raises:
        TypeError: if ``dataset.store`` is not an :class:`OntoEnvStore`.
    """
    if not isinstance(dataset.store, OntoEnvStore):
        raise TypeError("refresh_dataset_from_env() requires a dataset backed by OntoEnvStore")
    dataset.store.refresh_from_env(env)
    _bind_dataset_namespaces(dataset, dataset.store._snapshot_owner or env)


class _PrefixTable:
    """Prefix <-> namespace bookkeeping shared by the read-only stores."""

    def _init_prefixes(self) -> None:
        self._prefix_to_namespace: dict[str, URIRef] = {}
        self._namespace_to_prefix: dict[URIRef, str] = {}

    def bind(self, prefix: str, namespace: URIRef, override: bool = True) -> None:
        namespace = URIRef(namespace)
        bound_namespace = self._prefix_to_namespace.get(prefix)
        bound_prefix = self._namespace_to_prefix.get(namespace)
        if override:
            if bound_prefix is not None:
                self._prefix_to_namespace.pop(bound_prefix, None)
            if bound_namespace is not None:
                self._namespace_to_prefix.pop(bound_namespace, None)
            self._prefix_to_namespace[prefix] = namespace
            self._namespace_to_prefix[namespace] = prefix
        else:
            self._prefix_to_namespace.setdefault(prefix, namespace)
            self._namespace_to_prefix.setdefault(namespace, prefix)

    def namespace(self, prefix: str) -> URIRef | None:
        return self._prefix_to_namespace.get(prefix)

    def prefix(self, namespace: URIRef) -> str | None:
        return self._namespace_to_prefix.get(URIRef(namespace))

    def namespaces(self) -> Iterator[tuple[str, URIRef]]:
        return iter(list(self._prefix_to_namespace.items()))


class OntoEnvStore(_PrefixTable, Store):
    """A read-only rdflib ``Store`` backed by an OntoEnv snapshot.

    SPARQL queries are executed by the Rust backend rather than rdflib's
    Python query engine. Writes (``add``, ``addN``, ``remove``) raise
    ``ValueError`` — snapshots are immutable; mutate the underlying
    :class:`ontoenv.OntoEnv` and call :func:`refresh_dataset_from_env` instead.

    Construct via :meth:`from_env` or, more commonly, via
    ``env.get_dataset()``. Creating an ``OntoEnvStore()`` directly
    yields an empty store, which is mostly useful as the rdflib plugin
    ``Graph(store='ontoenv')``.
    """

    context_aware = True
    graph_aware = True
    formula_aware = False
    transaction_aware = False

    def __init__(self, configuration: str | None = None, identifier: Identifier | None = None):
        super().__init__(configuration)
        self.identifier = identifier
        self.context_aware = True
        self.graph_aware = True
        self.formula_aware = False
        self.transaction_aware = False
        self._backend = _RdfLibStoreBackend()
        self._init_prefixes()
        self._env_mode: Mode | None = None
        self._snapshot_owner = None
        self._snapshot_graph_names = None

    @classmethod
    def from_env(cls, env: Any, mode: Mode = "auto") -> "OntoEnvStore":
        """Build a new ``OntoEnvStore`` and bind it to a snapshot of ``env``."""
        store = cls()
        store.refresh_from_env(env, mode=mode)
        return store

    def open(self, configuration: str | tuple[str, str] | None, create: bool = False) -> int:
        return VALID_STORE

    def close(self, commit_pending_transaction: bool = False) -> None:
        return None

    def destroy(self, configuration: str) -> None:
        self._backend = _RdfLibStoreBackend()
        self._prefix_to_namespace.clear()
        self._namespace_to_prefix.clear()
        self._env_mode = None
        self._snapshot_owner = None
        self._snapshot_graph_names = None

    def _bind_published(
        self, snapshot: Any, mode: Mode = "rdf5d", graph_names: list[str] | None = None
    ) -> None:
        # Prepare a new backend/cache before replacing references. In-flight
        # iterators keep their old native backend and term cache, avoiding term-ID
        # collisions across versions. The owner pins catalog/config as well.
        backend = snapshot._backend(graph_names)
        if mode == "copy":
            copied = _RdfLibStoreBackend()
            copied.bind_materialized_snapshot(
                (*triple, context)
                for triple, contexts in backend.triples(None, None, None, None)
                for context in contexts
            )
            backend = copied
        namespaces = (
            snapshot.get_namespaces() if graph_names is None
            else snapshot.get_namespaces_for_graphs(graph_names)
        )
        prefixes = {
            prefix: URIRef(namespace)
            for prefix, namespace in namespaces.items()
        }
        self.__dict__.update(
            _backend=backend,
            _env_mode=mode,
            _snapshot_owner=snapshot,
            _snapshot_graph_names=None if graph_names is None else tuple(graph_names),
            _prefix_to_namespace=prefixes,
            _namespace_to_prefix={namespace: prefix for prefix, namespace in prefixes.items()},
        )

    def refresh_from_env(self, env: Any, mode: Mode | None = None) -> None:
        """Rebind this store to a fresh snapshot of ``env``.

        If ``mode`` is omitted, the previously chosen backend is reused (or
        ``"auto"`` on first call). Namespace bindings are cleared and
        re-populated from ``env.get_namespaces()``, which includes bindings
        saved with ``env.bind_namespace()``; unsaved ``dataset.bind()`` calls
        are discarded.
        """
        normalized_mode = _normalize_mode(mode or self._env_mode or "auto")
        snapshot = env._published_snapshot()
        if snapshot is not None:
            self._bind_published(snapshot, "copy" if normalized_mode == "copy" else "rdf5d")
            return
        if normalized_mode == "rdf5d":
            raise ValueError(
                "backend='rdf5d' requires a managed persistent OntoEnv; temporary "
                "environments and graph_store-backed environments must use backend='copy'"
            )
        _copy_env_into_store(env, self)
        self._env_mode = "copy"

        self._prefix_to_namespace.clear()
        self._namespace_to_prefix.clear()
        for prefix, namespace in env.get_namespaces().items():
            self.bind(prefix, URIRef(namespace), override=True)

    def add(
        self,
        triple: tuple[Node, Node, Node],
        context: Any,
        quoted: bool = False,
    ) -> None:
        subject, predicate, obj = triple
        self._backend.add(subject, predicate, obj, _context_identifier(context))

    def addN(
        self,
        quads: Iterable[tuple[Node, Node, Node, Any]],
    ) -> None:
        for subject, predicate, obj, context in quads:
            self.add((subject, predicate, obj), context)

    def remove(
        self,
        triple_pattern: tuple[Node | None, Node | None, Node | None],
        context: Any | None = None,
    ) -> None:
        subject, predicate, obj = triple_pattern
        self._backend.remove(subject, predicate, obj, _context_identifier(context))

    def triples(
        self,
        triple_pattern: tuple[Node | None, Node | None, Node | None],
        context: Any | None = None,
    ) -> Generator[
        tuple[
            tuple[Identifier, Identifier, Identifier],
            Generator[Any | None, None, None],
        ],
        None,
        None,
    ]:
        subject, predicate, obj = triple_pattern
        rows = self._backend.triples(subject, predicate, obj, _context_identifier(context))
        for triple, contexts in rows:
            # rdflib's Store contract uses Graph objects here (contexts()
            # itself accepts identifiers). Dataset.quads dereferences identifier.
            yield triple, (Graph(store=self, identifier=ctx) for ctx in contexts)

    def add_graph(self, graph: Any) -> None:
        return None

    def remove_graph(self, graph: Any) -> None:
        self.remove((None, None, None), graph)

    def __len__(self, context: Any | None = None) -> int:
        return self._backend.len(_context_identifier(context))

    def contexts(
        self,
        triple: tuple[Node, Node, Node] | None = None,
    ) -> Generator[Any, None, None]:
        if triple is None:
            values = self._backend.contexts(None, None, None)
            if self._snapshot_owner is not None:
                values = set(values) | {
                    URIRef(name) for name in (
                        self._snapshot_owner.get_ontology_names()
                        if self._snapshot_graph_names is None else self._snapshot_graph_names
                    )
                }
        else:
            values = self._backend.contexts(*triple)
        yield from values

    def query(
        self,
        query: Any,
        initNs: Mapping[str, Any],
        initBindings: Mapping[str, Identifier],
        queryGraph: str,
        **kwargs: Any,
    ) -> Result:
        query_text, base = _query_text(query, initNs, kwargs.get("base"))
        return self._backend.query(
            query_text,
            dict(initBindings) if initBindings else None,
            queryGraph,
            base,
        )

    def update(
        self,
        update: Any,
        initNs: Mapping[str, Any],
        initBindings: Mapping[str, Identifier],
        queryGraph: str,
        **kwargs: Any,
    ) -> None:
        raise NotImplementedError("SPARQL Update is not supported for OntoEnvStore snapshots")

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None


try:
    plugin.register("ontoenv", Store, "ontoenv.rdflib_store", "OntoEnvStore")
except Exception:
    pass


class _ViewStore(_PrefixTable, Store):
    """Read-only rdflib ``Store`` over a scope of named graphs in a backend.

    Backs :class:`ViewGraph`. Triple lookups, ``len`` and SPARQL are delegated
    to the Rust backend, scoped to ``scope`` (or every graph if ``None``). If
    the backend carries a closure patch the scope presents as one flattened,
    de-duplicated graph.
    """

    # Context-aware so that consumers that wrap a graph's store in a Dataset
    # (e.g. pySHACL) accept it; every context is ignored and reads always see
    # the whole scope.
    context_aware = True
    graph_aware = True
    formula_aware = False
    transaction_aware = False

    def __init__(self, backend: Any, scope: tuple[str, ...] | None = None):
        super().__init__()
        self._backend = backend
        self._scope = scope
        self._len: tuple[int, int] | None = None  # (backend generation, length)
        self._init_prefixes()

    def open(self, configuration: str | tuple[str, str] | None, create: bool = False) -> int:
        return VALID_STORE

    def close(self, commit_pending_transaction: bool = False) -> None:
        return None

    # -- read-only contract --

    def add(self, triple: Any, context: Any, quoted: bool = False) -> None:
        raise ValueError(
            "ViewGraph is a read-only view; use copy_closure/copy_union for a mutable graph"
        )

    def addN(self, quads: Iterable[Any]) -> None:  # noqa: N802
        raise ValueError("ViewGraph is a read-only view")

    def remove(self, triple: Any, context: Any = None) -> None:
        raise ValueError(
            "ViewGraph is a read-only view; use copy_closure/copy_union for a mutable graph"
        )

    def add_graph(self, graph: Any) -> None:
        return None

    def remove_graph(self, graph: Any) -> None:
        raise ValueError("ViewGraph is a read-only view")

    def contexts(self, triple: Any = None) -> Generator[Any, None, None]:
        for name in self._scope or ():
            yield Graph(store=self, identifier=URIRef(name))

    def update(self, *args: Any, **kwargs: Any) -> None:
        raise ValueError("ViewGraph is a read-only view; SPARQL Update is not supported")

    # -- reads --

    def triples(
        self,
        triple_pattern: tuple[Any, Any, Any],
        context: Any = None,
    ) -> Generator[tuple[tuple[Any, Any, Any], Iterator[Any]], None, None]:
        subject, predicate, obj = triple_pattern
        unbound = subject is None and predicate is None and obj is None
        if self._scope is not None:
            scope = list(self._scope)
            if unbound:
                for triple in self._backend.iter_triples_scoped(scope):
                    yield triple, iter(())
            else:
                for triple, _contexts in self._backend.triples_scoped(
                    scope, subject, predicate, obj
                ):
                    yield triple, iter(())
        else:
            for triple, _contexts in self._backend.triples(subject, predicate, obj, None):
                yield triple, iter(())

    def __len__(self, context: Any = None) -> int:
        # Counting de-duplicates the whole scope, so cache it. The data only
        # changes when the shared backend is rebound (temporary envs).
        generation = self._backend.generation()
        if self._len is None or self._len[0] != generation:
            if self._scope is not None:
                length = self._backend.len_in_graphs(list(self._scope))
            else:
                length = self._backend.len(None)
            self._len = (generation, length)
        return self._len[1]

    def contains(self, triple: tuple[Any, Any, Any]) -> bool:
        s, p, o = triple
        if self._scope is not None and s is not None and p is not None and o is not None:
            return self._backend.contains_in_graphs(s, p, o, list(self._scope))
        return any(True for _ in self.triples((s, p, o)))

    def query(
        self,
        query: Any,
        initNs: Mapping[str, Any] | None,
        initBindings: Mapping[str, Identifier] | None,
        queryGraph: Any = None,
        **kwargs: Any,
    ) -> Result:
        query_text, base = _query_text(query, initNs, kwargs.get("base"))
        bindings = dict(initBindings) if initBindings else None
        if self._scope is not None:
            return self._backend.query_scoped(query_text, list(self._scope), bindings, base)
        return self._backend.query(query_text, bindings, None, base)


class ViewGraph(Graph):
    """Read-only :class:`rdflib.Graph` over a set of the snapshot's named graphs.

    A genuine ``rdflib.Graph`` (``isinstance(view, rdflib.Graph)`` is true)
    backed by a read-only store that delegates triple lookups, ``len`` and
    SPARQL to the Rust backend, reading straight from the rdf5d mmap snapshot
    without materializing a copy. Every rdflib convenience (``value``,
    ``subject_objects``, property paths, ``qname``, ``+``/``-`` operators,
    ``namespaces()``, ``serialize``, ``query(initNs=..., initBindings=...)``)
    is inherited, and the view can be passed wherever rdflib/pySHACL expect a
    graph. Mutation (``add``/``remove``/``+=``) raises ``ValueError``;
    ``bind`` only changes the view's own prefix table.

    Two flavours, distinguished by how the backend is configured:

    - :py:meth:`ontoenv.OntoEnv.get_closure` returns a view whose backend
      carries a *closure patch*. It presents a **single flattened,
      de-duplicated graph** with the same triple set as
      :py:meth:`ontoenv.OntoEnv.copy_closure` (resolved ``owl:imports``
      stripped, ontology declarations collapsed onto the root, SHACL
      ``sh:prefixes``/``sh:declare`` consolidated).
    - Graph unions (:py:meth:`ontoenv.OntoEnv.get_union`) project the
      selected named graphs into one triple set, deduplicating shared
      triples without applying closure transforms.

    Construct via ``env.get_closure(uri)`` or ``env.get_union(uris)`` rather
    than directly.

    Args:
        backend: A :class:`ontoenv._native._RdfLibStoreBackend` instance
            bound to an env snapshot.
        scope: Tuple of graph IRIs to scope against, or ``None`` for
            all graphs in the backend.
        namespaces: Optional dict of ``{prefix: namespace}`` bindings.
        identifier: RDFLib graph identifier. Defaults to a fresh blank node.
    """

    def __init__(
        self,
        backend: Any,
        scope: tuple[str, ...] | None = None,
        namespaces: Mapping[str, str] | None = None,
        *,
        identifier: URIRef | BNode | None = None,
    ):
        store = _ViewStore(backend, scope)
        super().__init__(store=store, identifier=identifier, bind_namespaces="none")
        self._view_store = store
        self._backend = backend
        self._scope = scope
        for prefix, namespace in (namespaces or {}).items():
            store.bind(prefix, URIRef(namespace), override=True)

    def __reduce_ex__(self, protocol: SupportsIndex) -> tuple[Any, ...]:
        # Grouped rows retain named-graph membership for SPARQL GRAPH queries
        # and include the closure transformations visible to the caller.
        if self._scope is None:
            rows = self._backend.triples(None, None, None, None)
        else:
            rows = self._backend.triples_scoped(list(self._scope), None, None, None)
        return _restore_view_graph, (
            self.identifier, self._scope, dict(self.namespaces()), list(rows), self.base,
        )

    # -- triple pattern access --

    def triples(  # type: ignore[override]
        self,
        triple: Any = None,
        predicate: Any = None,
        obj: Any = None,
    ) -> Generator[tuple[Any, Any, Any], None, None]:
        """Iterate ``(s, p, o)`` triples matching the pattern.

        Accepts rdflib's ``triples((s, p, o))`` (predicate may be a property
        path) and the legacy three-argument form ``triples(s, p, o)``.
        """
        if isinstance(triple, (tuple, list)) and len(triple) == 3 and predicate is None and obj is None:
            return super().triples(tuple(triple))
        return super().triples((triple, predicate, obj))

    def __contains__(self, triple: Any) -> bool:
        return self._view_store.contains(triple)

    # -- fast scoped accessors (fall back to rdflib for paths) --

    def subjects(self, predicate: Any = None, object: Any = None, unique: bool = False):  # type: ignore[override]
        if (
            unique and self._scope is not None
            and not isinstance(predicate, RdflibPath)
            and not isinstance(object, (list, tuple))
        ):
            return iter(self._backend.subjects_scoped(list(self._scope), predicate, object))
        return super().subjects(predicate, object, unique)

    def predicates(self, subject: Any = None, object: Any = None, unique: bool = False):  # type: ignore[override]
        if unique and self._scope is not None:
            return iter(self._backend.predicates_scoped(list(self._scope), subject, object))
        return super().predicates(subject, object, unique)

    def objects(self, subject: Any = None, predicate: Any = None, unique: bool = False):  # type: ignore[override]
        if (
            unique and self._scope is not None
            and not isinstance(predicate, RdflibPath)
            and not isinstance(subject, (list, tuple))
        ):
            return iter(self._backend.objects_scoped(list(self._scope), subject, predicate))
        return super().objects(subject, predicate, unique)

    # -- query --

    def query(  # type: ignore[override]
        self,
        query_object: Any,
        processor: str = "sparql",
        result: str = "sparql",
        initNs: Mapping[str, Any] | None = None,  # noqa: N803
        initBindings: Mapping[str, Identifier] | None = None,  # noqa: N803
        use_store_provided: bool = True,
        **kwargs: Any,
    ) -> Result:
        """Run a SPARQL query scoped to this view's graphs.

        Same signature as :meth:`rdflib.Graph.query`; the view's prefix
        bindings are applied unless overridden by ``initNs``. The legacy
        ``init_bindings=`` keyword is still accepted.
        """
        legacy = kwargs.pop("init_bindings", None)
        if legacy is not None:
            initBindings = legacy
        return super().query(
            query_object,
            processor=processor,
            result=result,
            initNs=initNs,
            initBindings=initBindings,
            use_store_provided=use_store_provided,
            **kwargs,
        )

    # -- namespaces --

    def namespace(self, prefix: str) -> str | None:
        """Resolve a prefix to a namespace IRI (as a plain ``str``)."""
        ns = self.store.namespace(prefix)
        return None if ns is None else str(ns)

    def prefix(self, namespace: str) -> str | None:
        """Resolve a namespace IRI to a prefix."""
        return self.store.prefix(URIRef(namespace))

    def __repr__(self) -> str:
        scope_info = f"{len(self._scope)} graphs" if self._scope is not None else "all graphs"
        try:
            n = len(self)
        except Exception:
            n = -1
        return f"<ViewGraph: {scope_info}, {n} triples>"

    __str__ = __repr__


def _restore_view_graph(
    identifier: URIRef | BNode,
    scope: tuple[str, ...] | None,
    namespaces: dict[str, URIRef],
    rows: list[tuple[tuple[Node, Node, Node], list[Node | None]]],
    base: str | None,
) -> ViewGraph:
    backend = _RdfLibStoreBackend()
    backend.bind_materialized_snapshot(
        (*triple, context) for triple, contexts in rows for context in contexts
    )
    if scope is not None:
        # A managed closure scans canonical members, but its flattened graph
        # can be named after the requested alias. Include that serialized context.
        named_contexts = dict.fromkeys(
            name for _, contexts in rows for name in contexts if name is not None
        )
        scope = tuple(dict.fromkeys(chain(scope, map(str, named_contexts))))
    view = ViewGraph(backend, scope, namespaces, identifier=identifier)
    view.base = base
    return view
