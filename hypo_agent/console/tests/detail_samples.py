from hypo_agent import schema as s


def samples(ctx):
    entity = {'id': ctx.nodes.director().id, 'name': '历史节点名'}
    return [
        s.JudgeDetail(question_id='matter', question='实际问题GPU第2步', inputs={'text': 'waiting_ask'},
            options=['question', 'chat'], scores=[{'option': 'question', 'p': .8}, {'option': 'chat', 'p': .2}],
            choice='question', confidence=.8, threshold=None, model='fixture-keywords', latency_ms=0, impl='fake'),
        s.RouteDetail(checks=[{'name': 'needs_action', 'value': .8, 'threshold': .7, 'met': True}],
            rule_number=3, rule_text='未经判断原文', action='direct', target=entity),
        s.LookupDetail(channel={'id': 'qq', 'name': '旧渠道名'}, account_display='已登记的人',
            person={'id': ctx.owner().id, 'name': '历史人物名'}, level=2, level_source='relation',
            relation_node=entity, is_owner=False, confirmed_by_owner=True),
        s.BatchDetail(event_count=2, close_reason='window', rhythm={'window_s': 1, 'max_size': 10,
            'max_wait_s': 3, 'cooldown_s': 2, 'cooldown_applied': False}),
        s.DeliverDetail(node=entity, dlv_id='dlv_actual', expect='note', status='queued', queued_ms=None),
        s.ToolCallDetail(tool_name='archive.read', arguments={'id': 'obj_real', 'name': '', 'status': 'open'},
            result={'id': 'ps_actual', 'name': '', 'p': .2}, latency_ms=3, duplicate=True),
        s.CapabilityDetail(capability={'id': 'booking.lessons.list', 'name': '旧能力名'},
            arguments={'status': 'running'}, result_summary={'ok': True}, labels=[], transport='fixture', status='ok'),
        s.GateDetail(labels=[], recipient={'kind': 'owner'}, checks=[], decision='allow', reason='reason_with_enum'),
        s.SendDetail(channel={'id': 'qq', 'name': '旧渠道名'}, place={'id': 'qq:owner', 'name': '旧场所名'},
            content=[{'type': 'file', 'file_id': 'fil_actual', 'path': 'demo/a.pdf', 'name': '附件.pdf'}],
            adapter_response={'channel_message_id': 'actual-result'}, attempt=2, round=1, status='sent'),
        s.AskDetail(ask_id='ask_actual', code=5, question='未经改写的问题GPU第2步',
            context={'who': 'director', 'where': 'console:owner', 'quote': '原话', 'guess': 'waiting_ask'},
            options=['同意', '拒绝'], urgency='nightly', expires_at=ctx.now(), status='open',
            change={'subject': '规则', 'before': '旧GPU规则', 'after': '新GPU规则'}),
    ]
