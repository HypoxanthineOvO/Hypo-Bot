from hypo_agent.schema import ModuleHealth


def test_module_health_detail_is_optional_and_serialized():
    base = dict(id="B2", name="辨事", processed=3, failures=0, ok=False)
    assert ModuleHealth(**base).detail == ""
    model = ModuleHealth(**base, detail="判断器不可用，3 批在等补判")
    assert model.model_dump()["detail"] == "判断器不可用，3 批在等补判"
