"""Schema catalog built from the immutable release manifest projection."""
from __future__ import annotations

from app.services.query_engine.catalog import SchemaCatalog


def _projection():
    return {
        "entities": [
            {
                "id": "e-orders",
                "name": "orders",
                "type": "table:orders",
                "description": "Rows from source table orders",
                "property_definitions": [
                    {
                        "id": "p-oid", "name": "order_id", "type": "integer",
                        "required": False, "default": None, "sensitivity": "internal",
                        "constraints": {
                            "source_table": "orders", "source_column": "order_id",
                            "primary_key": True, "description": "order identifier",
                        },
                    },
                    {
                        "id": "p-cid", "name": "customer_id", "type": "integer",
                        "required": False, "default": None, "sensitivity": "internal",
                        "constraints": {
                            "source_table": "orders", "source_column": "customer_id",
                            "references": [{
                                "table": "customers", "column": "id",
                                "cardinality": "many_to_one", "direction": "directed",
                            }],
                        },
                    },
                ],
            },
            {
                "id": "e-customers",
                "name": "customers",
                "type": "table:customers",
                "description": None,
                "property_definitions": [
                    {
                        "id": "p-cid2", "name": "id", "type": "integer",
                        "required": False, "default": None, "sensitivity": "internal",
                        "constraints": {
                            "source_table": "customers", "source_column": "id",
                            "primary_key": True,
                        },
                    },
                ],
            },
        ],
        "relations": [{
            "id": "r-1", "name": "REFERENCES:customer_id",
            "source_entity_id": "e-orders", "target_entity_id": "e-customers",
            "cardinality": "many_to_one", "direction": "directed",
        }],
    }


def test_catalog_extracts_tables_columns_and_join_edges():
    catalog = SchemaCatalog.from_manifest("release-1", _projection())
    assert set(catalog.tables) == {"orders", "customers"}
    orders = catalog.tables["orders"]
    assert orders.entity_id == "e-orders"
    assert orders.column_names == ("order_id", "customer_id")
    order_id = orders.column("ORDER_ID")
    assert order_id is not None and order_id.primary_key is True and order_id.description == "order identifier"
    assert catalog.joins == (
        catalog.joins[0],
    )
    edge = catalog.joins[0]
    assert (edge.source_table, edge.source_column, edge.target_table, edge.target_column) == (
        "orders", "customer_id", "customers", "id",
    )
    assert catalog.neighbors("orders") == [edge]
    assert catalog.relation_summaries[0]["name"] == "REFERENCES:customer_id"


def test_catalog_tolerates_manifest_without_source_constraints():
    projection = {
        "entities": [{
            "id": "e-1", "name": "供应商", "type": "object", "description": "supplier",
            "property_definitions": [{
                "id": "p-1", "name": "name", "type": "string", "required": False,
                "default": None, "sensitivity": "internal", "constraints": {},
            }],
        }],
        "relations": [],
    }
    catalog = SchemaCatalog.from_manifest("release-2", projection)
    table = catalog.tables["供应商"]
    assert table.column("name") is not None
    assert catalog.joins == ()
