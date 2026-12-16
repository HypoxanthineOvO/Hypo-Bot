import time


def get(self, path):
    response = self.client.get(self.core_url + path, headers={"Authorization": "Bearer demo-console"})
    response.raise_for_status()
    return response.json()


def post(self, path, body=None):
    response = self.client.post(self.core_url + path, json=body or {},
                                headers={"Authorization": "Bearer demo-console"})
    response.raise_for_status()
    return response.json()


def sim_get(self, channel, path):
    response = self.client.get(f"{self.sim_url}/{channel}{path}",
        headers={"Authorization": f"Bearer {self.channels[channel]['token']}"})
    response.raise_for_status()
    return response.json()


def message(self, channel="sim_qq", place="project-group", sender="junior-qq", text="GPU 模拟器咋样了", mentions=False):
    presets = self.sim_get(channel, "/v1/simulate/presets")
    place_card = next(p for p in presets["places"] if p["id"] == place)
    sender_card = next(s for s in presets["senders"] if s["account"] == sender)
    response = self.client.post(f"{self.sim_url}/{channel}/v1/simulate",
        headers={"Authorization": f"Bearer {self.channels[channel]['token']}"},
        json={"place": place_card, "sender": sender_card, "text": text, "mentions_assistant": mentions})
    response.raise_for_status()
    key = response.json()["accepted"][-1]
    def matching():
        for item in self.get("/v1/console/traces?limit=100")["items"]:
            detail = self.get("/v1/console/traces/" + item["batch"]["id"])
            if any(e["dedup_key"] == key for e in detail["events"]):
                return detail
    return self.wait(matching)


def trace(self, bat_id):
    return self.get("/v1/console/traces/" + bat_id)


def done(self, bat_id):
    return self.wait(lambda: (d if (d := self.trace(bat_id))["batch"]["status"] == "done" else None))


def assert_chain(journal, expected):
    """按子序列断言，允许每一步之间增加更细的流水账。"""
    index = 0
    for entry in journal:
        if index == len(expected):
            break
        module, action, outcome = expected[index]
        if (entry["module"], entry["action"], entry["outcome"]) == (module, action, outcome):
            index += 1
    assert index == len(expected), f"流水账缺少有序步骤：{expected[index:]}"
