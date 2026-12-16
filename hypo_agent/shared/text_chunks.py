"""Split plain text without dropping text or exceeding a channel's limit."""


def text_chunks(text, limit):
    start = 0
    while len(text) - start > limit:
        end = start + limit
        midpoint = start + limit // 2
        for separators in (("\n\n",), ("\n",), ("。", "！", "？", ". ", "! ", "? "), (" ",)):
            boundary = max((index + len(sep) for sep in separators
                            if (index := text.rfind(sep, midpoint, end)) >= midpoint), default=0)
            if boundary:
                end = boundary
                break
        yield text[start:end]
        start = end
    if start < len(text):
        yield text[start:]
