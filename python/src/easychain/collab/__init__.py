"""Real-time collaboration (Phase 6.4): several people edit one flow at once (docs/collaboration.md).

``model`` is how a flow lives in a Yjs document; ``server/rooms.py`` keeps each open flow's
document on the server, shares it between processes and writes it back to the flow file.
"""
