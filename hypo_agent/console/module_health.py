"""判断器的当前状态和等待队列优先于历史记账。"""


def judge_waiting(ctx):
    waiting = ctx.store.db.execute(
        "SELECT id, json_extract(data,'$.stage') FROM batches "
        "WHERE json_extract(data,'$.status')='waiting_judge'"
    ).fetchall()
    if not waiting:
        return 0, 0
    need_lookup = [bat_id for bat_id, stage in waiting if stage not in {'B1', 'B2', 'B3'}]
    last_failure = {}
    if need_lookup:
        placeholders = ','.join('?' for _ in need_lookup)
        for trace_id, module in ctx.store.db.execute(
            f"SELECT json_extract(data,'$.trace_id'), json_extract(data,'$.module') "
            f"FROM journal WHERE json_extract(data,'$.trace_id') IN ({placeholders}) "
            f"AND +json_extract(data,'$.module') IN ('B2','B3') "
            f"AND json_extract(data,'$.action')='judge' "
            f"AND json_extract(data,'$.outcome')='failed' "
            f"ORDER BY rowid",
            need_lookup,
        ):
            last_failure[trace_id] = module
    ownership = 0
    for bat_id, stage in waiting:
        module = ('B2' if stage == 'B1' else 'B3' if stage in {'B2', 'B3'}
                  else last_failure.get(bat_id, 'B2'))
        ownership += module == 'B3'
    return len(waiting), ownership


def was_judge_outage(entry):
    unavailable = {'unavailable', 'timeout', 'rate_limited', 'unauthorized', 'forbidden'}
    detail = getattr(entry, 'detail', None) or {}
    return entry.outcome == 'failed' and ('判断器不可用' in entry.summary or
        entry.action == 'judge' and detail.get('code') in unavailable)


def module_status(ctx, module, recent, waiting):
    ok = not recent or recent[-1].outcome != 'failed'
    if module not in {'B2', 'B3'}:
        return ok, ''
    total, ownership = waiting
    count = total if module == 'B2' else ownership
    available = getattr(ctx.judge, 'available', None)
    if module == 'B3' and available is False:
        return False, '判断器不可用：需要判断归属的消息会等补判，固定归某个部门的群不受影响'
    if count or module == 'B2' and available is not True:
        state = ('判断器不可用' if available is False else '判断器已恢复' if available is True
                 else '暂未取得判断器状态')
        return False, f'{state}，{count} 批在等补判'
    if available is True and recent and was_judge_outage(recent[-1]):
        return True, ''
    return ok, ''
