"""Split JSON Lines on the format's newline delimiter, including streamed bytes."""

import codecs


def iter_jsonl_records(content, *, keepends=False):
    """Yield complete records from text or UTF-8 byte chunks without splitting Unicode separators."""
    chunks = (content,) if isinstance(content, (str, bytes)) else content
    decoder = codecs.getincrementaldecoder("utf-8")()
    fragments = []
    for chunk in chunks:
        text = decoder.decode(chunk) if isinstance(chunk, bytes) else chunk
        start = 0
        while True:
            end = text.find("\n", start)
            if end < 0:
                if start < len(text):
                    fragments.append(text[start:])
                break
            fragments.append(text[start:end])
            line = "".join(fragments)
            fragments.clear()
            yield line + "\n" if keepends else line.removesuffix("\r")
            start = end + 1
    tail = decoder.decode(b"", final=True)
    if tail:
        fragments.append(tail)
    if fragments:
        yield "".join(fragments)
