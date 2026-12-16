from datetime import date
from pathlib import Path
import yaml
import pytest
from hypo_agent.console.architecture import architecture
from hypo_agent.console.health import overview
from hypo_agent.console.tests.test_http import client


@pytest.fixture
def inventory(ctx, tmp_path):
    data = yaml.safe_load(Path(ctx.config.current.runtime.modules_path).read_text())
    path = tmp_path / 'modules.yaml'
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    ctx.config.current.runtime.modules_path = str(path)
    return path, data


@pytest.mark.asyncio
async def test_architecture_preserves_inventory_and_shares_health(ctx, inventory):
    path, data = inventory
    data['模块'][0]['bugs'] = [dict(日期=date(2026, 11, 18), 描述='尚待处理'),
                              dict(日期='2026-11-17', 描述='已经修好', 已解决=True)]
    data['模块'][0]['备注'] = '保留  GPU  原始备注'
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    ctx.log('system', 'A1', 'error', '测试失败', outcome='failed')
    ctx.judge.set_available(False)
    result = architecture(ctx)
    overview_modules = {module.id: module for module in (await overview(ctx)).modules}
    assert result.title == data['标题']
    assert [group.id for group in result.groups] == [group['id'] for group in data['分组']]
    assert [module.id for module in result.modules] == [module['id'] for module in data['模块']]
    for module, raw in zip(result.modules, data['模块']):
        assert module.name == raw['名称'] and module.description == raw['说明']
        assert module.group_id == raw['id'][0] and module.status == raw['状态']
        assert module.type == raw['类型'] and module.nature == raw['性质']
        assert module.program == raw['所属程序'] and module.config_driven == raw['靠配置驱动']
        assert module.span == raw.get('跨列', 1) and module.note == raw['备注']
        assert module.health == overview_modules[module.id]
    assert result.modules[0].bug_count == 1
    assert result.modules[0].bugs[0].date == '2026-11-18'
    assert result.modules[0].bugs[0].description == '尚待处理'
    assert result.edges[0].source == data['连线'][0]['起点']
    assert result.edges[0].bidirectional == data['连线'][0]['双向']
    assert result.roles[0].description == data['角色'][0]['说明']
    assert result.groups[0].column == data['分组'][0]['栏']


@pytest.mark.asyncio
async def test_architecture_http_auth_reload_and_recovery(client, ctx, inventory):
    path, data = inventory
    url = '/v1/console/architecture'
    assert (await client.get(url, headers={'Authorization': ''})).status_code == 401
    assert (await client.get(url)).status_code == 200
    data['模块'][0]['名称'] = '热更新名称'
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    assert (await client.get(url)).json()['modules'][0]['name'] == '热更新名称'
    path.write_text('模块: [不完整')
    response = await client.get(url)
    assert response.status_code == 400 and response.json()['code'] == 'invalid_request'
    assert '第 1 行' in response.json()['message']
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    assert (await client.get(url)).status_code == 200
    ctx.config.current.runtime.modules_path = str(path.parent / 'missing.yaml')
    response = await client.get(url)
    assert response.status_code == 503 and response.json()['code'] == 'unavailable'
    assert 'missing.yaml' in response.json()['message']
