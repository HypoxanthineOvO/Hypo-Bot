"""仅给控制台响应补文件名，保留持久化发送内容。"""


def with_file_names(ctx, value):
    if isinstance(value, list):
        return [with_file_names(ctx, item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: item if key == 'detail' else with_file_names(ctx, item) for key, item in value.items()}
    if value.get('type') == 'file' and value.get('file_id'):
        file = ctx.store.files.get(value['file_id'])
        result['text'] = file.name if file else None
    return result


def digest_file_text(ctx, item, request):
    text = item.text
    for content in request.content if request else []:
        if content.type != 'file' or not content.file_id:
            continue
        file = ctx.store.files.get(content.file_id)
        if file and file.name not in text:
            text = (text + '\n附件：' + file.name).strip()
    return text
