import re


def _words(text):
    return re.findall(r"\S+", text)


def run(data, settings):
    """Trim the text to the first words and change its case."""
    words = _words(str(data.get(settings["source"]) or ""))[: int(settings["max_words"])]
    text = " ".join(words)
    if settings["mode"] == "upper":
        text = text.upper()
    elif settings["mode"] == "title":
        text = text.title()
    else:
        text = text.lower()
    return {settings["save_as"]: settings["prefix"] + text}
