import re
import pytest
from hypo_agent.console.architecture import architecture
from hypo_agent.console.health import overview

EXPECTED_NONE = {
    'D2': '现在不能派临时执行者去干活，登记的任务只记在台账上',
    'D3': '助手不会在群里以秘书口吻主动接话，对外的话由各部门直接说',
    'F7': '不会定期整理档案并把新的理解推给你',
    'X2': '不能把活派到别的机器上',
    'A2': '没有配置转写插件，语音消息不会被转成文字',
}


def test_unavailable_module_descriptions_state_user_visible_limitations(ctx):
    modules = {item.id: item for item in architecture(ctx).modules}
    for id, expected in EXPECTED_NONE.items():
        assert modules[id].impl == 'none'
        assert modules[id].impl_detail == expected
    assert modules['B2'].impl_detail == '按关键词判断，没有调用真实判断模型'
    assert modules['D5'].impl_detail == '会话按预设脚本回复，没有调用真实会话模型'


@pytest.mark.asyncio
@pytest.mark.parametrize('config', ['defaults', 'disabled_channels', 'no_capabilities',
    'pi_backend', 'mixed_channels', 'mixed_capabilities', 'judge_outage'])
async def test_all_implementation_and_health_explanations_avoid_development_scheduling(ctx, config):
    current = ctx.config.current
    if config == 'disabled_channels':
        for channel in current.channels.channels:
            channel.enabled = False
    elif config == 'no_capabilities':
        current.capabilities.capabilities = []
    elif config == 'pi_backend':
        current.runtime.backend = 'pi'
    elif config == 'mixed_channels':
        current.channels.channels[0].kind = 'real'
    elif config == 'mixed_capabilities':
        current.capabilities.capabilities[0].transport.type = 'http'
    elif config == 'judge_outage':
        ctx.judge.set_available(False)
    diagram, health = architecture(ctx), await overview(ctx)
    descriptions = [item.impl_detail for item in diagram.modules]
    descriptions += [item.health.detail for item in diagram.modules]
    descriptions += [item.detail for item in health.modules + health.adapters]
    descriptions += [health.runtime.detail, health.judge.detail]
    for description in descriptions:
        assert '第一批' not in description and '工作包' not in description
        assert not re.search(r'排期|桩|W\s*[0-9零一二三四五六七八九]', description)
    missing = [item.impl_detail for item in diagram.modules if item.impl == 'none']
    assert all(missing)
    assert all(not text.startswith(('还没有实现', '还没有接入', '未接入', '未实现')) for text in missing)
    assert all(not item.impl_detail for item in diagram.modules if item.impl == 'real')
    if config == 'disabled_channels':
        names = {item.id: item.impl_detail for item in diagram.modules}
        assert '不能接收外部消息' in names['A1'] and '不能向外部发送消息' in names['A4']
    elif config == 'no_capabilities':
        assert '不能查询或操作业务系统' in next(item for item in diagram.modules if item.id == 'X1').impl_detail
    elif config == 'pi_backend':
        assert next(item for item in diagram.modules if item.id == 'D5').impl == 'real'
