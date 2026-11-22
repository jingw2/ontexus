"""高级图分析服务 — 邻居探索、最短路径、度统计"""
from __future__ import annotations
import logging
from app.services.v2.graph.neo4j_service import Neo4jService

logger = logging.getLogger(__name__)


class GraphAnalyticsService:
    """基于 Neo4j 的图分析操作"""

    def __init__(self, neo4j: Neo4jService | None = None):
        self._neo4j = neo4j or Neo4jService()

    def get_neighbors(self, ontology_id: str, node_id: str, depth: int = 1) -> dict:
        """获取节点的 N 度邻居"""
        if not self._neo4j.available:
            return {"nodes": [], "edges": [], "neo4j_available": False}
        depth = max(1, min(depth, 5))
        query = f"""
        MATCH path = (n)-[r*1..{depth}]-(m)
        WHERE elementId(n) = $node_id AND n.ontology_id = $ontology_id
          AND all(node IN nodes(path) WHERE node.ontology_id = $ontology_id)
        RETURN n, relationships(path) AS rels, nodes(path) AS all_nodes
        LIMIT 100
        """
        try:
            results = self._neo4j.run_cypher(query, {"node_id": node_id, "ontology_id": ontology_id})
            # 展平节点和边
            nodes_map = {}
            edges = []
            for record in results:
                for node in record.get("all_nodes", []):
                    if hasattr(node, "element_id"):
                        nid = node.element_id
                        if nid not in nodes_map:
                            nodes_map[nid] = {"id": nid, "labels": list(node.labels), "properties": dict(node)}
                for rel in record.get("rels", []):
                    if hasattr(rel, "element_id"):
                        edges.append({
                            "id": rel.element_id,
                            "type": rel.type,
                            "source": rel.start_node.element_id,
                            "target": rel.end_node.element_id,
                        })
            return {"nodes": list(nodes_map.values()), "edges": edges, "neo4j_available": True}
        except Exception as e:
            logger.warning(f"get_neighbors 失败: {e}")
            return {"nodes": [], "edges": [], "neo4j_available": True, "error": str(e)}

    def shortest_path(self, ontology_id: str, src_id: str, tgt_id: str, known_ids=None) -> dict:
        """两节点间最短路径；known_ids 为 SQL 回读函数，路径上有一个节点不认识就不返回"""
        if not self._neo4j.available:
            return {"path": [], "length": -1, "neo4j_available": False}
        query = """
        MATCH (s), (t)
        WHERE elementId(s) = $src AND elementId(t) = $tgt
          AND s.ontology_id = $ontology_id AND t.ontology_id = $ontology_id
        MATCH p = shortestPath((s)-[*]-(t))
        WHERE all(node IN nodes(p) WHERE node.ontology_id = $ontology_id)
        RETURN [n IN nodes(p) | {id: elementId(n), labels: labels(n), name: n.name_cn, node_key: n.id}] AS path_nodes,
               length(p) AS path_length
        """
        try:
            results = self._neo4j.run_cypher(query, {"src": src_id, "tgt": tgt_id, "ontology_id": ontology_id})
            if results and _all_known(known_ids, [n.get("node_key") for n in results[0].get("path_nodes", [])]):
                r = results[0]
                return {
                    "path": r.get("path_nodes", []),
                    "length": r.get("path_length", -1),
                    "neo4j_available": True,
                }
            return {"path": [], "length": -1, "neo4j_available": True, "message": "两节点间无路径"}
        except Exception as e:
            logger.warning(f"shortest_path 失败: {e}")
            return {"path": [], "length": -1, "neo4j_available": True, "error": str(e)}

    def node_degree(self, ontology_id: str, node_id: str, known_ids=None) -> dict:
        """查询节点的入度和出度；只计入 SQL 回读认识的邻居"""
        if not self._neo4j.available:
            return {"in_degree": 0, "out_degree": 0, "neo4j_available": False}
        query = """
        MATCH (n)
        WHERE elementId(n) = $node_id AND n.ontology_id = $ontology_id
        OPTIONAL MATCH (n)-[out]->(out_neighbor)
        WHERE out_neighbor.ontology_id = $ontology_id
        OPTIONAL MATCH (in_neighbor)-[in]->(n)
        WHERE in_neighbor.ontology_id = $ontology_id
        RETURN n.id AS node_key,
               collect(DISTINCT {rel: elementId(out), key: out_neighbor.id}) AS outs,
               collect(DISTINCT {rel: elementId(in), key: in_neighbor.id}) AS ins
        """
        try:
            results = self._neo4j.run_cypher(query, {"node_id": node_id, "ontology_id": ontology_id})
            if results and _all_known(known_ids, [results[0].get("node_key")]):
                r = results[0]
                return {
                    "in_degree": _count_known(known_ids, r.get("ins", [])),
                    "out_degree": _count_known(known_ids, r.get("outs", [])),
                    "neo4j_available": True,
                }
        except Exception as e:
            logger.warning(f"node_degree 失败: {e}")
        return {"in_degree": 0, "out_degree": 0, "neo4j_available": True}

    def top_connected_nodes(self, ontology_id: str, limit: int = 10, known_ids=None) -> list[dict]:
        """返回连接数最多的 Top-N 节点（度中心性简化版）；节点和邻居都经 SQL 回读，度数在回读后计算"""
        if not self._neo4j.available:
            return []
        query = """
        MATCH (n)-[r]-(neighbor)
        WHERE n.ontology_id = $ontology_id AND neighbor.ontology_id = $ontology_id
        RETURN elementId(n) AS node_id,
               labels(n) AS labels,
               n.name_cn AS name,
               n.id AS node_key,
               collect({rel: elementId(r), key: neighbor.id}) AS neighbors
        LIMIT 5000
        """
        try:
            rows = self._neo4j.run_cypher(query, {"ontology_id": ontology_id})
            if known_ids is not None:
                # 一次回读全部节点和邻居，再在内存里判定，避免每行一次 SQL
                keys = {row.get("node_key") for row in rows}
                keys |= {link.get("key") for row in rows for link in row.get("neighbors", [])}
                known = known_ids({key for key in keys if key})
                known_ids = lambda candidates: known & set(candidates)  # noqa: E731
            ranked = [
                {"node_id": row["node_id"], "labels": row.get("labels"), "name": row.get("name"),
                 "degree": _count_known(known_ids, row.get("neighbors", []))}
                for row in rows if _all_known(known_ids, [row.get("node_key")])
            ]
            ranked = [row for row in ranked if row["degree"] > 0]
            return sorted(ranked, key=lambda row: row["degree"], reverse=True)[:limit]
        except Exception as e:
            logger.warning(f"top_connected_nodes 失败: {e}")
            return []


def _all_known(known_ids, keys) -> bool:
    if known_ids is None:
        return True
    return bool(keys) and all(keys) and known_ids(set(keys)) == set(keys)


def _count_known(known_ids, links) -> int:
    links = [link for link in links if link.get("rel") is not None]
    if known_ids is None:
        return len({link["rel"] for link in links})
    known = known_ids({link.get("key") for link in links})
    return len({link["rel"] for link in links if link.get("key") in known})
