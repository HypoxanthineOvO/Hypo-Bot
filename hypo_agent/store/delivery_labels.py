"""派送读标签按 dlv_id 累计；复用 meta，不改变对象表结构。"""
import json
from collections.abc import Iterable
from hypo_agent.schema import Label


class DeliveryLabelsMixin:
    def get_delivery_labels(self, dlv_id: str) -> list[Label]:
        row = self.db.execute("SELECT value FROM meta WHERE key=?",
                              (f"delivery_labels:{dlv_id}",)).fetchone()
        return [Label.model_validate(item) for item in json.loads(row[0])] if row else []

    def append_delivery_labels(self, dlv_id: str, labels: Iterable[Label]) -> list[Label]:
        """并集去重并保留首次读取顺序，参与调用者已经打开的事务。"""
        incoming = [Label.model_validate(label) for label in labels]
        with self.transaction():
            previous = self.get_delivery_labels(dlv_id)
            merged = {(label.info_class, label.node_id): label for label in previous}
            for label in incoming:
                merged.setdefault((label.info_class, label.node_id), label)
            result = list(merged.values())
            if result == previous:
                return previous
            self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"delivery_labels:{dlv_id}", json.dumps(
                    [label.model_dump(mode="json") for label in result], ensure_ascii=False)))
        return result
