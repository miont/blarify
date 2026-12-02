from contextlib import closing

import pytest

from blarify.repositories.graph_db_manager import create_db_manager

ladybug = pytest.importorskip("ladybug")


def node(node_id, kind):
    return {"type": kind, "extra_labels": [], "attributes": {
        "hashed_id": node_id, "node_id": node_id, "label": kind, "path": node_id, "diff_identifier": "repo"
    }}


def counts(manager):
    return [manager.query(q)[0]["n"] for q in (
        "MATCH (n:CodeNode) RETURN count(n) AS n",
        "MATCH ()-[r:CodeEdge]->() RETURN count(r) AS n",
    )]


def test_atomic_retry_and_scoped_increment(tmp_path):
    with ladybug.Database(tmp_path / "test.lbdb", buffer_pool_size=64 << 20) as db:
        with closing(create_db_manager("ladybug", database=db, repo_id="alpha", entity_id="main")) as main:
            main.prepare_schema()
            folder, file = node("root", "FOLDER"), node("file", "FILE")
            edge = dict(sourceId="root", targetId="file", type="CONTAINS")
            main.save_graph([folder], [])
            with pytest.raises(KeyError):
                main.save_graph([file], [{"type": "CONTAINS"}])
            assert counts(main) == [1, 0]
            for _ in range(2):
                main.save_graph([file], [edge])
            assert counts(main) == [2, 1]
            assert main.match_empty_folders() == []
            with closing(create_db_manager("ladybug", database=db, repo_id="alpha", entity_id="mr")) as mr:
                mr.save_graph([folder, file], [edge])
                mr.detach_delete_nodes_by_paths(["file"])
                assert mr.match_empty_folders() == [{"folder": {"node_id": "root"}}]
                mr.detach_delete_nodes_by_node_ids(["root"])
            assert counts(main) == [2, 1]
            assert main.match_empty_folders() == []
