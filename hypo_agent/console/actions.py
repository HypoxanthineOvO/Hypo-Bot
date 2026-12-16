from collections import defaultdict
from hypo_agent.schema import *
from .presentation import Presentation, asks
from .files import digest_file_text
from .digest_preview import pending_items
from .readonly import read_console
from hypo_agent.gate import group_digest
from hypo_agent.archive import deadlines


async def say(ctx, text):
    text = text.strip()
    if not text:
        raise AgentError('invalid_request', '请输入要说的话')
    events = await ctx.inbox.accept('console', [RawEvent(dedup_key=f"console:{new_id('evt')}",
        occurred_at=ctx.now(), seen_from='assistant', from_self=False,
        place=Place(id='owner', kind='direct', title='控制台'),
        sender=Sender(account='console-owner', display_name=ctx.owner().name),
        content=[Content(type='text', text=text)])])
    if not events:
        raise AgentError('internal', '消息未能进入信箱')
    event = events[0]
    ctx.log(event.bat_id, 'H1', 'accept', '收到你从控制台发来的话', evt_id=event.id,
            refs={'person_id': ctx.owner().id})
    return SayResponse(evt_id=event.id, bat_id=event.bat_id)


async def answer(ctx, ask_id, choice, note):
    ask = await ctx.gate.answer(ask_id, choice, note, via='console')
    return AnswerResponse(ask=await read_console(ctx, lambda view: Presentation(view).model(ask)))


def digest(ctx):
    view = Presentation(ctx)
    items = [view.model(DigestPreviewItem(**{**item.model_dump(),
        'text': digest_file_text(ctx, item, request)}, trace_id=request.trace_id))
             for item, request in pending_items(ctx)]
    items.sort(key=lambda item: (item.topic, item.created_at, item.snd_id))
    nightly = [ask for ask in asks(ctx, 'open') if ask.urgency == 'nightly']
    groups = defaultdict(list)
    for item in items:
        groups[view.text(item.topic)].append(item.text)
    if nightly:
        groups['待答复的请示'].extend(f'#{ask.code} {ask.question}' for ask in nightly)
    text = '\n\n'.join(f'{topic}\n' + '\n'.join(f'• {line}' for line in lines)
                        for topic, lines in groups.items())
    sections = group_digest.groups(ctx, persons=view.people.values(), places=view.places.values())
    if sections:
        text = '\n\n'.join(part for part in (text, '分群小结\n' + group_digest.render(sections)) if part)
    questions = [view.model(item) for item in deadlines.pending(ctx)]
    return DigestResponse(items=items, text=text, asks=nightly, groups=sections,
                          deadline_questions=questions, deadline_question_prompt=view.text(deadlines.question(ctx)) if questions else "")
