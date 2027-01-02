"""Session-local diagnostics: no application values, exceptions or source text."""

from __future__ import annotations

from dataclasses import dataclass, field
from sys import getsizeof
from typing import TYPE_CHECKING, Any

from .signal import Derived

if TYPE_CHECKING:
    from .scheduler import Runtime


@dataclass
class Tick:
    changed: set[int] = field(default_factory=set)
    invalidated: set[int] = field(default_factory=set)
    evaluated: set[int] = field(default_factory=set)
    skipped: set[int] = field(default_factory=set)
    published: set[int] = field(default_factory=set)

    def forget(self, node_id: int) -> None:
        # A session can mount and remove many scopes between two writes.
        for ids in vars(self).values():
            ids.discard(node_id)


@dataclass
class Work:
    """Cumulative counters. Adapters increment these at the actual I/O boundary."""

    plans: int = 0
    scans: int = 0
    parquet_hits: int = 0
    parquet_joins: int = 0
    aggregate_plans: int = 0
    aggregates: int = 0
    table_bytes: int = 0
    slice_bytes: int = 0
    table_slices: int = 0
    worker_bytes: int = 0
    browser_bytes: int = 0
    discarded_results: int = 0
    async_starts: int = 0
    query_hits: int = 0
    query_joins: int = 0
    query_cancels: int = 0
    sql_queries: int = 0
    bytes_processed: int = 0
    bytes_billed: int = 0


def snapshot(runtime: Runtime) -> dict[str, Any]:
    nodes = []
    subscriptions = edges = 0
    # Shallow graph storage only. Never invoke __sizeof__ on an application's
    # objects or count shared buffers as memory private to the session.
    size = getsizeof(runtime._nodes) + getsizeof(runtime._owners)
    owners = []
    for owner in runtime._owners.values():
        owners.append(
            {
                "id": owner.id,
                "parent": owner.parent.id if owner.parent else None,
                "guards": list(owner.guards),
                "suspended": owner.suspended,
            }
        )
        size += getsizeof(owner) + getsizeof(vars(owner)) + getsizeof(owner._children)
    for node in runtime._nodes.values():
        size += getsizeof(node) + getsizeof(vars(node)) + getsizeof(node._users) + getsizeof(node._sinks)
        subscriptions += len(node._sinks) + len(node._structures)
        size += getsizeof(node._structures)
        entry = {
            "id": node.id,
            "owner": node.owner.id,
            "kind": node.kind,
            "version": node.version,
            "status": node.status,
            "subscriptions": len(node._sinks) + len(node._structures),
            **node._diagnostics(),
        }
        if node._label:
            entry["name"] = node._label
        if node._location:
            entry["location"] = node._location
        if isinstance(node, Derived):
            size += getsizeof(node._inputs)
            edges += len(node._inputs)
            entry.update(
                inputs=[source.id for source in node._inputs],
                dirty=node._dirty,
                executions=node.executions,
                last_ns=node.last_ns,
            )
        nodes.append(entry)
    return {
        "schema": "palier-reactive/v1",
        "revision": runtime.revision,
        "owners": owners,
        "domains": [
            {"target": target.id, "source": domain.id} for _, target, domain, _ in runtime._domains.values()
        ],
        "nodes": nodes,
        "edges": edges,
        "subscriptions": subscriptions,
        "graph_shallow_bytes": size,
        "last": {name: sorted(ids) for name, ids in vars(runtime._tick).items()},
        "work": vars(runtime.work).copy(),
    }
