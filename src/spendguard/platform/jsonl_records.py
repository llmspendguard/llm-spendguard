"""Split JSON Lines on the format's newline delimiter, including streamed bytes."""

import codecs


def iter_jsonl_records(content, *, keepends=False):
    """Yield complete records from text or UTF-8 byte chunks without splitting Unicode separators."""
    chunks = (content,) if isinstance(content, (str, bytes)) else content
    decoder = codecs.getincrementaldecoder("utf-8")()
    pending = ""
    for chunk in chunks:
        pending += decoder.decode(chunk) if isinstance(chunk, bytes) else chunk
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            yield line + "\n" if keepends else line.removesuffix("\r")
    pending += decoder.decode(b"", final=True)
    if pending:
        yield pending
