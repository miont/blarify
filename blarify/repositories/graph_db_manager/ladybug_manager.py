"""Blarify's build and incremental-update operations on an embedded Ladybug database."""
from __future__ import annotations

from collections import defaultdict
import json
from contextlib import contextmanager

from blarify.repositories.graph_db_manager.db_manager import AbstractDbManager


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class LadybugDbManager(AbstractDbManager):
    """The caller owns Database. Each manager owns one scoped connection to it."""

    def __init__(self, database, repo_id: str, entity_id: str):
        from ladybug import Connection

        self.repo_id = repo_id
        self.entity_id = entity_id
        self.connection = Connection(database)

    def close(self):
        self.connection.close()

    def prepare_schema(self):
        self.query("""CREATE NODE TABLE IF NOT EXISTS CodeNode(
            pk STRING PRIMARY KEY, repoId STRING, entityId STRING, node_id STRING,
            kind STRING, labels STRING[], path STRING, node_path STRING, name STRING, text STRING,
            checksum STRING, diff_identifier STRING, attributes STRING)""")
        self.query("""CREATE REL TABLE IF NOT EXISTS CodeEdge(
            FROM CodeNode TO CodeNode, kind STRING, attributes STRING)""")

    def query(self, cypher_query, parameters=None, transaction=False):
        # This internal manager accepts trusted statements from the builder and storage adapter.
        with self.connection.execute(cypher_query, parameters or {}) as result:
            columns = result.get_column_names()
            return [dict(zip(columns, row, strict=True)) for row in result.get_all()]

    @contextmanager
    def transaction(self):
        self.query("BEGIN TRANSACTION")
        try:
            yield
        except BaseException as error:
            # Statement errors can abort the engine transaction before control returns to Python.
            try:
                self.query("ROLLBACK")
            except RuntimeError as rollback_error:
                if "No active transaction" not in str(rollback_error):
                    error.add_note(f"ROLLBACK failed: {rollback_error}")
            raise
        else:
            self.query("COMMIT")

    def save_graph(self, nodes, edges):
        with self.transaction():
            self.create_nodes(nodes)
            self.create_edges(edges)

    def create_nodes(self, nodeList):
        for offset in range(0, len(nodeList), 1000):
            rows = []
            for node in nodeList[offset:offset + 1000]:
                attrs = {k: v for k, v in node["attributes"].items() if v is not None}
                attrs.update(repoId=self.repo_id, entityId=self.entity_id, environment="main")
                labels = sorted({node["type"], "NODE", *node.get("extra_labels", [])})
                key = [self.repo_id, self.entity_id, attrs["hashed_id"], attrs["diff_identifier"], labels]
                rows.append(dict(pk=encode(key), node_id=attrs["node_id"], kind=node["type"],
                                 labels=labels, path=attrs.get("path"), diff=attrs["diff_identifier"],
                                 attributes=encode(attrs), name=attrs.get("name"), text=attrs.get("text"),
                                 node_path=attrs.get("node_path"), checksum=attrs.get("checksum")))
            self.query("""UNWIND $rows AS row MERGE (n:CodeNode {pk:row.pk})
                SET n.repoId=$project, n.entityId=$branch, n.node_id=row.node_id, n.kind=row.kind,
                    n.labels=row.labels, n.path=CAST(row.path AS STRING), n.diff_identifier=row.diff,
                    n.name=CAST(row.name AS STRING), n.text=CAST(row.text AS STRING),
                    n.node_path=CAST(row.node_path AS STRING), n.checksum=CAST(row.checksum AS STRING),
                    n.attributes=row.attributes""", dict(rows=rows, project=self.repo_id, branch=self.entity_id))

    def create_edges(self, edgesList):
        for offset in range(0, len(edgesList), 1000):
            batch = edgesList[offset:offset + 1000]
            ids = sorted({edge[field] for edge in batch for field in ("sourceId", "targetId")})
            endpoints = defaultdict(list)
            for record in self.query("""MATCH (n:CodeNode {repoId:$project, entityId:$branch})
                    WHERE n.node_id IN $ids RETURN n.node_id AS id, n.pk AS pk""",
                                     dict(project=self.repo_id, branch=self.entity_id, ids=ids)):
                endpoints[record["id"]].append(record["pk"])
            rows = []
            for edge in batch:
                attrs = {k: v for k, v in edge.items() if k not in ("type", "sourceId", "targetId") and v is not None}
                for src in endpoints[edge["sourceId"]]:
                    for dst in endpoints[edge["targetId"]]:
                        rows.append(dict(src=src, dst=dst, kind=edge["type"], attrs=encode(attrs)))
            if rows:
                self.query("""UNWIND $rows AS row
                    MATCH (s:CodeNode {pk:row.src}), (t:CodeNode {pk:row.dst})
                    MERGE (s)-[:CodeEdge {kind:row.kind, attributes:row.attrs}]->(t)""", dict(rows=rows))

    def detach_delete_nodes_with_path(self, path):
        self.detach_delete_nodes_by_paths([path])

    def detach_delete_nodes_by_paths(self, file_paths):
        if file_paths:
            self.query("""MATCH (n:CodeNode {repoId:$project, entityId:$branch})
                WHERE n.path IN $paths DETACH DELETE n""",
                       dict(project=self.repo_id, branch=self.entity_id, paths=file_paths))

    def detach_delete_nodes_by_node_ids(self, node_ids):
        if node_ids:
            self.query("""MATCH (n:CodeNode {repoId:$project, entityId:$branch})
                WHERE n.node_id IN $ids DETACH DELETE n""",
                       dict(project=self.repo_id, branch=self.entity_id, ids=node_ids))

    def detach_delete_nodes_by_diff_identifier(self, diff_identifier):
        self.query("""MATCH (n:CodeNode {repoId:$project, entityId:$branch, diff_identifier:$diff})
            DETACH DELETE n""", dict(project=self.repo_id, branch=self.entity_id, diff=diff_identifier))

    def match_empty_folders(self):
        rows = self.query("""MATCH (n:CodeNode {kind:'FOLDER', repoId:$project, entityId:$branch})
            WHERE NOT EXISTS { MATCH (n)-[:CodeEdge {kind:'CONTAINS'}]->(child:CodeNode)
                               WHERE child.kind IN ['FILE','FOLDER'] }
            RETURN n.node_id AS id""", dict(project=self.repo_id, branch=self.entity_id))
        return [{"folder": {"node_id": row["id"]}} for row in rows]
