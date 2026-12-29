"""Native sales and issue datasets shared by governance channel tests."""

from native_adp_helpers import MODEL, ONTOLOGY, commit_adp
from test_native_scoped_metrics import documents, files, vendor
from warehouse_build_helpers import ISSUES, SALES, _next


def prepare_warehouse(warehouse):
    client, gateway, _, _ = warehouse
    docs = documents()
    docs[ONTOLOGY]["ontology"].append(
        dict(
            concept="CarrierCode",
            type="ValueType",
            extends=["String"],
            description="航司代码",
            annotations=dict(
                semantica=dict(
                    schema_version=1, ref="concept:air__carrier_code", display_name="航司二字码"
                )
            ),
        )
    )
    datasets = docs[MODEL]["datasets"]
    sales = datasets[0]
    sales["source"] = SALES
    sales["fields"][0]["expression"]["sql"] = "order_id"
    sales["fields"][1]["expression"]["sql"] = "net_sales_amt"
    sales["fields"][2]["expression"]["sql"] = "os_type"
    sales["metrics"].append(
        dict(
            name="refund_ticket_cnt",
            display_name="退款票数",
            description="汇总退款票数",
            expression=dict(sql="SUM(refunded)"),
            nonportable_extensions=vendor(ref="metric:air__refund_ticket_cnt"),
        )
    )
    for key, column in [
        ("refunded", "refund_ticket_cnt"),
        ("issued", "issue_ticket_cnt"),
        ("day_num", "day_num"),
    ]:
        sales["fields"].append(dict(name=key, expression=dict(sql=column)))
    datasets.append(
        dict(
            name="issues",
            nonportable_extensions=vendor(grain=["ticket_no"]),
            source=ISSUES,
            fields=[
                dict(name=k, expression=dict(sql=k)) for k in ("ticket_no", "order_id", "day_num")
            ],
        )
    )
    gateway.tables_rows = [
        {
            **gateway.tables_rows[0],
            "table_id": 101 + i,
            "table_name": ds["source"].split(".")[-1],
            "grain": ["order_id" if i == 0 else "ticket_no"],
            "column_name": column,
            "seq_no": 10001 if column == "day_num" else n,
            "data_type": "BIGINT" if column.endswith(("_cnt", "_amt")) else "STRING",
        }
        for i, ds in enumerate(datasets)
        for n, field in enumerate(ds["fields"], 1)
        for column in [field["expression"]["sql"]]
    ]
    _next(warehouse)
    commit_adp(client, files(docs))
    return docs
