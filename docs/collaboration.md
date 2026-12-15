# Editing a flow together

Several people can have one flow open and edit it at the same time. Each person sees:

- who else is in the flow;
- which step each of them has selected;
- where their pointer is.

Changes show up for everyone as they are made. Edits made at the same moment merge: two people
can change different steps, or type in the same box, and both changes are kept. Each person's
**Undo** undoes only their own changes. People can leave comments on steps, reply, and mark a
discussion resolved.

There's nothing to turn on. Open a flow that someone else has open, and you're editing it
together.

## What you see

| Where | What it shows |
|---|---|
| Top bar, next to **Problems** | The initials of everyone else in the flow, each in their own colour. Hover to see their names. Someone with two tabs open shows once. |
| A step on the canvas | A coloured outline and a name tag when someone else has that step selected. |
| The canvas | Other people's pointers, with their names, moving as they move. |
| A step's corner | A badge with the number of open comment threads. Click it to read them. |
| The **Comments** tab (right panel) | The comments on the selected step: add one, reply, resolve, reopen. Tick **Show resolved** to see resolved ones too. |
| The save state (top bar) | **Saving…** while changes are on their way, **Saved** once the flow file has them. **Offline: changes kept here** while the connection is down. |

None of this is stored: who is in a flow, what they have selected and where their pointer is
come and go with the connection. Comments are stored.

## How saving works

The flow file (YAML) is still the source of truth.

1. While people have a flow open, the server keeps it as a shared document in a **room**. Each
   change goes to the room as soon as it is made, and the room passes it on to everyone else.
2. Shortly after changes stop (about half a second), the server writes the flow to its file.
   While people keep typing, it writes at least every four seconds.
3. Each write is an ordinary save:
   - the flow is checked;
   - a new version goes into the flow's history (**Versions**);
   - the audit log gets one `flow.save` entry naming everyone whose changes it contains.
     Entries are at most one every five minutes per person and flow, as before.

**A change that would make the flow file invalid isn't written**, for example a step that
can't be read. Everyone sees what is wrong under the top bar. Their changes stay in the room,
and the file is written again once someone fixes the problem.

**Every change is kept in the database**, in order, until the file has it, and for a while
after. So:

- a server restart loses nothing;
- several API servers share one room (see [Running it](#running-it));
- someone who was offline can still merge what they did.

### A flow file changed outside Easy Chain

This covers a `git pull`, a script, `easychain import`, or someone editing the YAML by hand
while people have the flow open.

- **The room notices.** It looks at the file every two seconds while people are in the flow,
  and again before every write.
- **The file's changes are merged in** as a change from what Easy Chain last wrote. So:
  - changes in the file and changes typed in the editor meanwhile are both kept;
  - the file is never overwritten without being read first;
  - everyone in the flow sees the new content, with a notice that the file changed.
- **A file that can't be read isn't overwritten.** This covers invalid YAML or a flow with
  problems. Saving waits until the file is fixed, and everyone is told why. Nothing typed in
  the editor is lost meanwhile.
- **Importing or re-creating a flow with the same id** starts the room afresh from the new
  file.

When nobody has the flow open, nothing watches the file. The next person to open the flow
starts from the file as it is.

## Undo

**Undo** (Ctrl/⌘+Z, or the button in the top bar) and **Redo** (Ctrl/⌘+Shift+Z, Ctrl+Y)
undo and redo **your own** changes only. If you rename a step while someone else edits another
step's instructions, your Undo puts your step's name back and leaves their edit alone. Typing
in one box for a moment is one undo step, as before.

A suggestion you applied with **Apply suggestion N** in the Optimise panel
([optimise.md](optimise.md)) counts as yours. The server makes the change, but it is your Undo
that takes it back.

## Comments

Comments belong to a step. To add one:

1. Select the step.
2. Open the **Comments** tab.
3. Write the comment and press **Comment** (or Ctrl/⌘+Enter).

Everyone in the flow sees new comments, replies and resolved threads at once.

- **Reply** adds to a thread. **Resolve** closes it, and **Reopen** opens it again.
- A step with open threads shows a badge on the canvas.
- With no step selected, the tab lists every open comment in the flow. Comments on a step
  that has since been deleted show there, marked "removed".
- Comments are kept with the flow on the server, not in its file. The flow's YAML stays as it
  was. Comments are deleted with the flow.
- A comment is at most 4,000 characters. A flow can have up to 2,000 comments.

**Who may comment.** Runners and above can comment, reply, resolve and reopen. Viewers can read
comments but not write them, and the panel says so.

Why Runners: Runners run flows and answer the Inbox, so they are the people who find that a
step's question is unclear or its answer is wrong. A comment lets them say so without the right
to change the flow. Viewers can only look, everywhere in the app.

Adding a comment and resolving or reopening one are recorded in the audit log ([audit.md](audit.md)).
The text of a comment is not recorded there.

## Roles

| Role | In a flow others are editing |
|---|---|
| Viewer | Sees everyone and their changes live, and is seen by them. Reads comments. Can't change anything. |
| Runner | As a Viewer, and can comment. Runs the saved flow. |
| Editor, Owner | Edits. Their changes reach everyone at once. |

The server checks every change. A change sent by a read-only role is refused, and that
person's editor goes back to the room's copy.

The room belongs to the flow's workspace. Someone who isn't in the workspace can't open it, and
a flow in another workspace with the same id is a different flow.

## When the connection drops

- **Your changes stay in your browser.** The save state says **Offline: changes kept here**.
  When the connection comes back, your changes are sent and merged with what others did
  meanwhile. If several people edited offline, everyone's changes are kept. Two people setting
  the same thing to different values (a step's name, say) end with one value, the same for
  everyone.
- **If live editing can't start at all**, the editor saves the old way, with a notice. This can
  happen when a proxy in front of Easy Chain blocks WebSockets (see below). The editor waits
  five seconds for the connection before it does this.
  - Each save sends the flow and the version it started from.
  - The server saves only what changed, merged with others' changes.
  - You don't see others' changes until you reload.
- **If you close the tab before your changes are sent**, they are sent as the page closes. With
  no connection at that moment they are lost, as they were before live editing.

## Running it

Live editing uses one WebSocket per open flow: `/api/flows/{flow_id}/live`.

- **On your own computer** (`easychain dev`, `pnpm dev`) it just works. The Vite dev server
  passes WebSockets through to the API.
- **Docker Compose** (`docker compose up`) works as it is. If you put a reverse proxy in front,
  it must pass WebSocket upgrades. For nginx:

  ```nginx
  location /api/ {
      proxy_pass http://127.0.0.1:8000;
      proxy_http_version 1.1;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection "upgrade";
      proxy_set_header Host $host;
      proxy_read_timeout 3600s;
      proxy_send_timeout 3600s;
  }
  ```

  Caddy's `reverse_proxy` passes WebSockets with no extra settings.
- **Kubernetes** (the Helm chart): ingress-nginx passes WebSockets. Raise its timeouts so open
  flows aren't cut off every minute. See [kubernetes.md](kubernetes.md#editing-together).
- **Several API servers** share rooms through the database. Nobody needs to be sent to the same
  server ("sticky sessions" aren't needed).
  - On **Postgres**, a change made on one server reaches people connected to another at once
    (`LISTEN`/`NOTIFY` on the `easychain_collab` channel).
  - On **SQLite** (one machine), servers look for changes every second.
- The server checks the page's origin. A web page on another site can't open the WebSocket with
  someone's sign-in cookie, as for every request that changes something ([people.md](people.md)).
- Scripts can connect with a key: `Authorization: Bearer eck_…`, and `?workspace=` for a
  workspace other than the default.

## The API

| Method and path | Role | What it does |
|---|---|---|
| `WS /api/flows/{flow_id}/live?session=…` | Viewer | Joins the flow's room (the protocol is below) |
| `GET /api/flows/{flow_id}/comments` | Viewer | The flow's comment threads, oldest first, with their replies |
| `POST /api/flows/{flow_id}/comments` | Runner | `{"step": "write_prompt", "body": "…"}` starts a thread; add `"thread": "<id>"` to reply |
| `POST /api/flows/{flow_id}/comments/{id}/resolve` | Runner | `{"resolved": true}` resolves a thread; `false` reopens it |
| `PUT /api/flows/{flow_id}` | Editor | Saves the flow, as before. `{"spec": …, "base": …}` saves only what changed from `base`, merged with others' edits |

### The WebSocket protocol

Messages are JSON objects, each with a type `t`. Changes are
[Yjs](https://docs.yjs.dev/) updates, base64-encoded.

The document's layout is version 1 (`layout` in `welcome`). It holds only maps and text, so a
change to one step, one setting or one Connection never conflicts with another. The layout is
described at the top of `python/src/easychain/collab/model.py`. The editor has a copy of the
same model, `apps/web/src/lib/collab/model.ts`. Long text settings are shared text, so typing
in the same box merges by character:

- the Instructions' **Role and rules** and **Message**;
- Code;
- a Web request's address and body;
- Ask a Human's question;
- a query;
- a step's description.

| From the browser | Answer | Meaning |
|---|---|---|
| `{"t": "sync", "sv": state vector}` | `{"t": "sync", "u": update, "sv": room's state vector, "id": n}` | What the room has that this tab lacks, and what the room has |
| `{"t": "update", "u": update, "n": number}` | `{"t": "ack", "n", "id"}`, or `{"t": "refused", "n", "message"}` for a read-only role | A change |
| `{"t": "presence", "selected": [step ids], "pointer": {"x", "y"} or null}` | (passed on to the others) | Where this person is |
| `{"t": "save", "n": number}` | `{"t": "flushed", "n", "upto"}` | Write the file now (before running the flow, say) |
| `{"t": "ping"}` | `{"t": "pong"}` | |

| From the server | Meaning |
|---|---|
| `welcome` | `session`, `layout`, `me` (`name`, `initials`, `colour`, `role`, `can_edit`, `can_comment`), `people` (everyone else's presence), `saved` |
| `update` | Someone else's change (`u`), or a server change made for this tab (`for` is its session) |
| `presence`, `leave` | Someone moved, or left |
| `saved` | The file has every change up to `upto` (`version_id`, `by`) |
| `problem` | The flow can't be written as it is (`message`, `problems`) |
| `notice` | Something to tell people (the file changed on disk) |
| `comments` | Comments changed; fetch them again |
| `deleted` | The flow was deleted |
| `error` | A message that couldn't be read, or a change that couldn't be kept (`n`: send it again after reconnecting) |

A socket closed with code 4404 means there is no such flow. Code 4422 means its file can't be
read, so there is nothing to join. Code 1008 means sign-in or the role isn't enough, or the page
is on another site.

## What it doesn't do (yet)

- **Undo history after the connection is first made.** What you did in the first moment after
  opening the flow, before the room answered, is kept, but it can't be undone.
- **Two people setting the same small value at once.** Long text merges by character, and
  boxes show others' changes as you type, keeping your cursor where it was. Some boxes save when
  you leave them (field names, list rows, sticky notes). They also keep what you typed and merge
  it with a change someone made meanwhile. But two people changing the same single value (a
  model, a number, a switch) end with the last one's.
- **A switch back to live editing** while the editor is saving the old way. Reload once the
  connection is possible again.
- **Comments on Connections or notes.** Comments are on steps only.
