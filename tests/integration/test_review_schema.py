from researchflow.models import Base


def test_review_item_active_uniqueness_is_partial():
    table = Base.metadata.tables["review_items"]
    index = next(i for i in table.indexes if i.name == "uq_review_items_active")
    assert index.unique is True
    where = str(index.dialect_options["postgresql"]["where"])
    assert "OPEN" in where
    assert "DEFERRED" in where
