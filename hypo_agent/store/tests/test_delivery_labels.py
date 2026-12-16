import pytest
from hypo_agent.store import Store
from hypo_agent.schema import Label


def test_delivery_labels_union_persists_and_isolates_deliveries(tmp_path):
    store = Store(tmp_path)
    first = Label(info_class="project_progress", node_id="nd_project")
    second = Label(info_class="project_file", node_id="nd_project")
    other_node = Label(info_class="project_progress", node_id="nd_other")
    assert store.get_delivery_labels("dlv_one") == []
    assert store.append_delivery_labels("dlv_one", [first, first]) == [first]
    assert store.append_delivery_labels("dlv_one", [second, other_node, first]) == [first, second, other_node]
    assert store.get_delivery_labels("dlv_two") == []
    store.close()
    reopened = Store(tmp_path)
    assert reopened.get_delivery_labels("dlv_one") == [first, second, other_node]
    returned = reopened.get_delivery_labels("dlv_one")
    returned[0].info_class = "changed-in-memory"
    assert reopened.get_delivery_labels("dlv_one")[0] == first
    reopened.close()


def test_delivery_labels_join_outer_transaction(tmp_path):
    store = Store(tmp_path)
    base = Label(info_class="unclassified")
    extra = Label(info_class="money")
    store.append_delivery_labels("dlv_one", [base])
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.append_delivery_labels("dlv_one", [extra])
            store.db.execute("INSERT INTO meta VALUES('same-transaction','value')")
            raise RuntimeError("模拟回滚")
    assert store.get_delivery_labels("dlv_one") == [base]
    assert store.db.execute("SELECT value FROM meta WHERE key='same-transaction'").fetchone() is None
    store.close()
