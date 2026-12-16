from pathlib import Path
import pytest
import yaml
from hypo_agent.console.inventory import load_inventory
from hypo_agent.schema import AgentError


@pytest.mark.parametrize(('change', 'field'), [
    (lambda data: data.update(模块=[]), '模块'),
    (lambda data: data['模块'][0].update(状态='不认识的状态'), '状态'),
    (lambda data: data['模块'][0].update(id='Z1'), '编号'),
    (lambda data: data['模块'][0].update(跨列=100), '跨列'),
    (lambda data: data['模块'][0].update(bugs=[dict(日期='昨天', 描述='缺陷')]), '日期'),
    (lambda data: data['模块'][0].update(bugs=[dict(日期='2026-11-18', 描述='缺陷', 已解决='false')]), '已解决'),
    (lambda data: data['连线'][0].update(起点='missing'), '起点'),
    (lambda data: data['分组'][0].update(列数=0), '列数'),
    (lambda data: data['模块'][1].update(id=data['模块'][0]['id']), '重复'),
    (lambda data: data['模块'][0].update(说明拼错='错误'), '未知字段'),
    (lambda data: data['模块'][0].update(bugs=[dict(日期='2026-11-18', 描述='缺陷', 已修复=True)]), '未知字段'),
])
def test_bad_inventory_reports_problem_without_mutating_app(ctx, tmp_path, change, field):
    data = yaml.safe_load(Path(ctx.config.current.runtime.modules_path).read_text())
    change(data)
    path = tmp_path / 'invalid.yaml'
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    ctx.config.current.runtime.modules_path = str(path)
    with pytest.raises(AgentError) as error:
        load_inventory(ctx)
    assert error.value.error.code == 'invalid_request'
    assert field in error.value.error.message
    assert ctx.owner().name


def test_duplicate_yaml_keys_are_rejected(ctx, tmp_path):
    path = tmp_path / 'duplicate.yaml'
    path.write_text('标题: 第一份\n标题: 第二份\n')
    ctx.config.current.runtime.modules_path = str(path)
    with pytest.raises(AgentError) as error:
        load_inventory(ctx)
    assert '第 2 行字段 标题 重复' in error.value.error.message
