from types import SimpleNamespace
from hypo_agent.console.implementation import implementation


def impl(ctx, id, type='code'):
    return implementation(ctx, SimpleNamespace(id=id, type=type))


def test_impl_follows_current_judge_runtime_transcribe_and_capabilities(ctx):
    assert impl(ctx, 'B2') == ('fake', '按关键词判断，没有调用真实判断模型')
    ctx.config.current.judges.implementation = 'decisions'
    assert impl(ctx, 'B2')[0] == impl(ctx, 'B3')[0] == 'real'
    assert impl(ctx, 'C1', 'sess')[0] == impl(ctx, 'D5')[0] == 'fake'
    assert impl(ctx, 'D2', 'sess')[0] == 'none'
    ctx.config.current.runtime.backend = 'pi'
    assert impl(ctx, 'C1', 'sess') == ('real', '')
    assert impl(ctx, 'D1', 'sess')[0] == 'real'
    assert impl(ctx, 'A2')[0] == 'none'
    ctx.config.current.transcribe.endpoint = 'http://test/transcribe'
    assert impl(ctx, 'A2')[0] == 'real'
    assert impl(ctx, 'X1')[0] == 'fake'
    for capability in ctx.config.current.capabilities.capabilities:
        capability.transport.type = 'http'
    assert impl(ctx, 'X1')[0] == 'real'
    assert impl(ctx, 'F1', 'store')[0] == impl(ctx, 'F5', 'store')[0] == impl(ctx, 'B4')[0] == 'real'
    for id in ('B2', 'B3', 'C1', 'D1', 'D5', 'A2', 'X1', 'F1', 'F5', 'B4'):
        assert impl(ctx, id, 'sess' if id in {'C1', 'D1'} else 'code') == ('real', '')
    for id in ('C1', 'D1', 'D2', 'D5'):
        assert impl(ctx, id, 'sess') == ('real', '')


def test_channel_impl_never_infers_type_from_id_or_endpoint(ctx):
    channels = [SimpleNamespace(id='real-looking', endpoint='http://test/adapter', enabled=True, kind='simulated')]
    fake_ctx = SimpleNamespace(config=SimpleNamespace(current=SimpleNamespace(
        channels=SimpleNamespace(channels=channels))))
    assert impl(fake_ctx, 'A1')[0] == impl(fake_ctx, 'A4')[0] == 'fake'
    channels[0].id = 'sim_looks_fake'
    channels[0].kind = 'real'
    assert impl(fake_ctx, 'A1') == ('real', '')
    channels.append(SimpleNamespace(id='custom', enabled=True, kind='simulated'))
    assert impl(fake_ctx, 'A4')[0] == 'fake' and '1 个真实渠道和 1 个模拟渠道' in impl(fake_ctx, 'A4')[1]
    for channel in channels:
        channel.enabled = False
    assert impl(fake_ctx, 'H3')[0] == 'none'
