"""描述当前配置选择的实现，不把清单完成状态当成真实接入。"""


def implementation(ctx, module):
    config, id = ctx.config.current, module.id
    if id in {'A1', 'A4', 'H3'}:
        channels = [channel for channel in config.channels.channels if channel.enabled]
        if not channels:
            unavailable = {'A1': '没有启用的渠道，不能接收外部消息',
                           'A4': '没有启用的渠道，不能向外部发送消息',
                           'H3': '没有启用的渠道，不能模拟渠道收发消息'}
            return 'none', unavailable[id]
        kinds = [channel.kind for channel in channels]
        simulated = kinds.count('simulated')
        if simulated == len(channels):
            return 'fake', '启用的渠道全部是模拟渠道'
        if simulated:
            return 'fake', f'启用了 {len(channels) - simulated} 个真实渠道和 {simulated} 个模拟渠道'
        return 'real', ''
    if id == 'A2':
        return ('real', '') if config.transcribe.endpoint else ('none', '没有配置转写插件，语音消息不会被转成文字')
    if id in {'B2', 'B3'}:
        return (('fake', '按关键词判断，没有调用真实判断模型') if config.judges.implementation == 'fake'
                else ('real', ''))
    if id == 'D2' and (config.runtime.backend == 'pi' or config.runtime.pi_socket
                       or config.runtime.pi_endpoint or config.executors.machines):
        return 'real', ''
    pending = {'D2': '现在不能派临时执行者去干活，登记的任务只记在台账上',
               'D3': '助手不会在群里以秘书口吻主动接话，对外的话由各部门直接说',
               'F7': '不会定期整理档案并把新的理解推给你',
               'X2': '不能把活派到别的机器上'}
    if id in pending:
        return 'none', pending[id]
    if module.type == 'sess' or id == 'D5':
        if config.runtime.backend == 'fake':
            return 'fake', '会话按预设脚本回复，没有调用真实会话模型'
        if config.runtime.backend == "pi":
            return 'real', ''
        return 'none', '当前配置的会话底座不能启动会话来处理消息'
    if id == 'X1':
        capabilities = config.capabilities.capabilities
        if not capabilities:
            return 'none', '没有配置业务能力，不能查询或操作业务系统'
        fixtures = sum(capability.transport.type == 'fixture' for capability in capabilities)
        if fixtures == len(capabilities):
            return 'fake', '业务能力全部使用样例数据'
        if fixtures:
            return 'fake', f'{fixtures} 项能力使用样例数据，其余使用 HTTP 或 MCP 接入'
        return 'real', ''
    return 'real', ''
