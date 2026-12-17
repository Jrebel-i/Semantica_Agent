"""Approved two-dataset native fixture for S08 projections and role selection."""

from native_adp_helpers import MAPPING, MODEL, ONTOLOGY, commit_adp
from test_native_scoped_metrics import extension, files, prepare_tables, scoped, vendor

SALES = "hive.air_dw.eligible_orders"
OTHER_TABLE = "hive.air_dw.other_orders"
ANDROID = "binding:air__sales_android"


def prepare_search(warehouse):
    prepare_tables(warehouse)
    docs = scoped()
    model = docs[MODEL]
    model.pop("metrics")
    first, second = model["datasets"]
    for dataset in model["datasets"]:
        dataset["nonportable_extensions"] = vendor(grain=["order_code"])
    primary, other = first["metrics"][0], second["metrics"][0]
    extension(primary).update(required_filters=["pay_amount > 0"])
    other.update(display_name="其他销售额", ai_context={"synonyms": ["其他金额"]})
    mapping = docs[MAPPING]
    for name, label, ref in [
        ("Android", "安卓端", "concept:air__android"),
        ("Carrier", "承运人", "concept:air__carrier"),
    ]:
        docs[ONTOLOGY]["ontology"].append(
            dict(
                concept=name,
                description=label,
                type="ValueType",
                extends=["String"],
                annotations={"semantica": dict(schema_version=1, ref=ref, display_name=label)},
            )
        )
    for key, concept, field, extra in [
        (ANDROID, "Android", "orders.os_type", dict(filter_predicate="os_type = 'android'")),
        (
            "binding:air__other_android",
            "Android",
            "other_orders.os_type",
            dict(filter_predicate="os_type = 'android'"),
        ),
        ("binding:air__departure", "Carrier", "orders.order_code", dict(role_alias="departure")),
        ("binding:air__arrival", "Carrier", "orders.os_type", dict(role_alias="arrival")),
    ]:
        mapping["concept_mappings"].append(
            dict(concept=concept, object_mappings=[dict(expression=field)])
        )
        extension(mapping)["bindings"].append(
            dict(ref=key, concept_ref="concept:air__" + concept.lower(), fields=[field], **extra)
        )
    commit_adp(warehouse[0], files(docs))
