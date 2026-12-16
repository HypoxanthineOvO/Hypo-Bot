"""提取消息正文和成功的语音转写。"""


def text_of(events):
    parts = []
    for event in events:
        parts.extend(c.text for c in event.content if c.type == "text" and c.text)
        transcript = event.enrich.transcript
        if transcript and transcript.status == "ok" and transcript.text:
            parts.append(transcript.text)
    return "\n".join(parts)
