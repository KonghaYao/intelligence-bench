import unicodedata

def normalize_text(text):
    if text is None:
        text = ''
    if not isinstance(text, str):
        text = str(text)
    return unicodedata.normalize('NFKC', text).casefold()

def tokenize(text):
    norm = normalize_text(text)
    tokens = []
    buf = []
    for ch in norm:
        if ch.isalnum():
            buf.append(ch)
        else:
            if buf:
                tokens.append(''.join(buf))
                buf = []
    if buf:
        tokens.append(''.join(buf))
    return tokens
