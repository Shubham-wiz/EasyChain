import hashlib
import json


def run(data, settings):
    """Post the note (here: work out the id it would get)."""
    note = json.dumps({"board": settings["board"], "message": settings["message"]})
    return {settings["save_as"]: hashlib.sha256(note.encode()).hexdigest()[:12]}
