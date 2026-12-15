# Custom steps

A **custom step** is a step of your own. It has a form (the settings people fill in), its
Python code (and JavaScript too, if you like) and its tests, all packed together and versioned.
You make it once and it goes in the Step library next to the built-in steps, with its own icon
and form. You can share it with every workspace on the server, or pass it on as a
`.easystep` file.

A custom step runs **like a [Code step](steps/code.md)** whose code is the package's, with the
step's settings passed in. It runs in the same [sandbox](sandbox.md), follows the same
[network rules](network.md), and exports as the same plain LangGraph code.

- [What's in a package](#whats-in-a-package)
- [Making one](#making-one) (in the app, or with the command line)
- [Its tests](#its-tests)
- [Publishing and sharing](#publishing-and-sharing)
- [Installing](#installing)
- [Using it in a flow](#using-it-in-a-flow)
- [Versions: a flow keeps the one it was built with](#versions)
- [`.easystep` files](#easystep-files)
- [Who can do what](#who-can-do-what)
- [The code it makes](#the-code-it-makes)
- [The command line](#the-command-line)
- [The API](#the-api)
- [Errors you might see](#errors-you-might-see)

## What's in a package

A package is a folder with up to four files (a `.easystep` file is the same files, zipped):

```
word-count/
  step.yaml     what it is: id, name, version, icon, its form, what it reads and sets
  step.py       its code: def run(data, settings) -> the Flow Data fields to set
  step.js       optional: the same function in JavaScript, for the LangGraph.js export
  tests.yaml    its Test Set: a version is published only when every case passes
```

### `step.yaml`

```yaml
id: word-count                 # lowercase letters, digits and dashes; unique on the server
name: Count words              # its name in the Step library
version: 0.1.0                 # MAJOR.MINOR.PATCH; a published version never changes
description: Counts the words in a Flow Data field.
icon: puzzle                   # see "Icons" below
category: actions              # ai, knowledge, actions, logic or people (where it is listed)
author: Data team
form:
  - key: source
    label: Text to count
    kind: field                # pick a Flow Data field
    help: The Flow Data field with the text.
    default: answer
    required: true
  - key: save_as
    label: Save the count as
    kind: field_name           # name a new Flow Data field
    default: word_count
    required: true
reads: ["{source}"]            # the fields it reads: a name, or {key} for a form value
writes: ["{save_as}"]          # the fields it sets, the same way
requirements: []               # Python packages it needs, pinned: ["python-slugify==8.0.4"]
network: false                 # true if its code reaches the network
side_effect: false             # true if it changes something elsewhere: it then runs at most once
```

**Form fields** use the inspector's own controls:

| `kind` | The control | The value the code gets |
|---|---|---|
| `text`, `textarea` | A text box | The text |
| `template` | A text box with `{field}` and `{secret:NAME}` placeholders | The text, filled in from Flow Data when the step runs |
| `number` | A number (`min`, `max`, `step`) | A number |
| `select` | A choice (`options: [{value, label}]`) | The chosen `value` |
| `switch` | On or off | `true` or `false` |
| `field` | A Flow Data field to read | The field's name |
| `field_name` | A new Flow Data field to set | The field's name |
| `string_list` | A list of texts | A list |
| `key_value` | Names and values | An object |

Each field can also have `help`, `example`, `placeholder`, `default`, `required: true`,
`advanced: true` (under *More options*) and `show_if: {other_key: value}` (shown only when
another field has that value).

**Reads and writes** tell Easy Chain which Flow Data fields the step uses, so the canvas can
suggest fields, check that what it reads exists, and know what it sets. Use a name for a fixed
field (`reads: [page]`), or `{key}` for the field a form value names (`writes: ["{save_as}"]`).
A template field's `{placeholders}` count as reads too.

**Icons**: `puzzle` (the default), `wand`, `send`, `sigma`, `calculator`, `calendar`,
`file-text`, `filter`, `hash`, `image`, `languages`, `link`, `list`, `mail`, `megaphone`,
`message-square`, `search`, `shield`, `table`, `tag`, `type`, `zap`, or any built-in step's
icon (`globe`, `code`, `database`, `brain`, …).

### `step.py`

```python
import re


def run(data, settings):
    """Count the words in a field."""
    text = str(data.get(settings["source"]) or "")
    return {settings["save_as"]: len(re.findall(r"\w+", text))}
```

`data` is the Flow Data and `settings` holds the form's values (with the defaults filled in, and
templates already filled from Flow Data). Return the fields to set, as in a Code step. Imports
go at the top. Keep helper functions' names your own (`_count_words`, not `helper`): every
step's code ends up in one Python file.

### `step.js` (optional)

```js
function run(data, settings) {
  // Count the words in a field.
  const text = String(data[settings.source] ?? "");
  return { [settings.save_as]: (text.match(/\w+/g) ?? []).length };
}
```

Without it, a flow using the step still runs and exports as Python, but not as
[LangGraph.js](export-js.md).

## Making one

**In the app:** open **Custom steps** (the puzzle icon at the top) and choose **New custom
step**. Give it an id and a name. It starts as a working example, a word counter with two test
cases, so you change something that already works. The page has a tab for each file, and next
to them a preview of the form as people will see it. **Save** keeps a draft. A draft can have
problems; they're listed under the files.

**With the command line:**

```bash
easychain steps new word-count --name "Count words"   # a folder with the working example
easychain steps test word-count                       # run its Test Set
easychain steps test word-count --target js           # test step.js too, in Node.js
easychain steps pack word-count                       # word-count-0.1.0.easystep, tests first
```

## Its tests

`tests.yaml` is a [Test Set](testing.md) for the step alone. Each case runs a small flow:
Input (the case's `inputs`), your step (with the case's `settings`), and Output (every field
the step sets).

```yaml
cases:
  - name: Counts the words
    inputs: {answer: one two three}
    expect:
      output.word_count: 3
  - name: Reads another field
    settings: {source: page, save_as: words}   # form values; the rest use their defaults
    inputs: {page: a b}
    expect:
      output.words: 2
```

Checks are the Test Set's own (`output.<field>`, `status`, `contains`, `matches` and the
rest). **Run the tests** runs them in the sandbox, as a flow would. **Test the JavaScript**
runs `step.js` in Node.js.

## Publishing and sharing

**Publish** runs the tests again. When every case passes (there must be at least one), it
freezes that version, records the result, and installs it in your workspace. A published
version never changes: to change the step, raise the version in `step.yaml` and publish again.
If the version is taken, the message suggests the next one.

A published version is your workspace's. An **Owner** of the workspace can **Share it with
every workspace** on the server (and stop sharing it later; workspaces that installed it keep
their copy). Shared versions are listed under **Shared on this server** in every workspace.

A package id belongs to the workspace that used it first. Nobody else on the server can publish
or import versions of it.

## Installing

Under **Shared on this server**, choose a version to **review** it first. Before you install,
you see:

- its code (`step.py`, `step.js`), its form and its tests, file by file;
- the Flow Data fields it reads and sets;
- whether it uses the network, changes things elsewhere, and which packages it needs;
- which workspace published it, and its test result.

**Install** copies the package into the workspace's folder, at `steps/<id>/<version>/` next to
the flows. **Nothing in it runs when it is installed**: its code runs only when a flow that
uses it runs, in the sandbox.

Installed steps are in the Step library at once, with their icon and form. Only the newest
installed version of each is listed; older ones stay for the flows that use them. **Remove**
uninstalls a version, unless a flow still uses it (the page says which).

Because installs are files, they go into git with the flows, the command line compiles and
runs flows that use them with no server, and `easychain deploy` takes them along.

## Using it in a flow

Drag it from the Step library like any step and fill in its form. In the flow file it looks like
this:

```yaml
- id: count_words
  type: custom
  name: Count words
  settings:
    package: word-count     # the package's id
    version: 0.1.0          # the exact version: the flow keeps it until you change it
    values:                 # the form's values (missing ones use the package's defaults)
      source: answer
      save_as: word_count
```

The step's settings show the package and version, with a link to it in Custom steps.

## Versions

**A flow keeps the version it was built with.** Installing or publishing a newer version never
changes a flow. When a newer version is installed, the step's settings say so and offer
**Update to 0.2.0…**, which first shows what changes for the step:

- settings added (with the value they start with), removed (their values are dropped) and
  changed (label, kind, choices, default);
- what it reads and sets;
- whether it now uses the network, and whether its code changed.

**Update** then sets the new version, keeps the values of settings that are still there, and
uses the defaults for new ones. **Undo** puts it back.

The flow file is the source of truth: it says which package and version each step uses, and a
flow saved in git or exported records exactly what ran.

## `.easystep` files

Download any published or installed version (the download button next to it), or make one with
`easychain steps pack`. **Import a .easystep file** on the Custom steps page shows the same
review as installing from the server, and what importing would do:

| What the file is | What happens |
|---|---|
| A version already on this server, the same files (any workspace's) | Installed here; the registry doesn't change |
| A new package | Added to this workspace's packages, marked *Imported*, and installed |
| A new version of one of this workspace's packages | Added, marked *Imported*, and installed |
| A new version of a package that belongs to another workspace on this server | Refused: only that workspace publishes its versions |
| A version that is already on the server (or installed here) with different files | Refused: a version never changes |

Imported versions are marked *Imported*: their tests weren't run on this server. Run them from
the package's page, or with `easychain steps test`.

## Who can do what

| Who | Can |
|---|---|
| Viewer and Runner | See the workspace's custom steps, review shared ones, download them |
| Editor | Make, edit, test, publish and delete the workspace's custom steps; install, remove and import |
| Owner | Share a version with every workspace, stop sharing it; delete a package with shared versions |

Every change is in the [audit log](audit.md): made, saved, deleted, tested, published, shared,
no longer shared, installed, removed and imported (the package and version; never the code).

## The code it makes

The package's `run` is written once into the flow's module, renamed after the package, and each
step that uses it calls it with its own settings:

```python
# Custom step package word-count 0.1.0: Count words
def run_word_count(data, settings):
    """Count the words in a field."""
    text = str(data.get(settings["source"]) or "")
    return {settings["save_as"]: len(re.findall(r"\w+", text))}


def count_words(data: FlowData) -> dict[str, Any]:
    """Count words · Count words

    Runs the custom step Count words (word-count 0.1.0) with this step's settings; it sets
    word_count.
    """
    settings = {
        "source": "answer",
        "save_as": "word_count",
    }
    return run_word_count(data, settings)
```

Template settings become `fill("…", data)`, and a step with `side_effect: true` runs through
`run_once`, as a Code step's "Run it at most once" does. Packages it needs go into
`requirements.txt`. The exported code needs no Easy Chain and no package folder: the code is in
it.

In the [LangGraph.js export](export-js.md), `step.js` goes into its own file,
`src/code/custom-<id>-<version>.js`, and each step imports `run` from it.

## The command line

| Command | What it does |
|---|---|
| `easychain steps new ID [--name NAME] [--dir DIR]` | Make a package folder with the working example |
| `easychain steps test FOLDER [--case NAME] [--target js] [--sandbox auto\|docker\|off]` | Run its Test Set (a folder or a `.easystep` file) |
| `easychain steps pack FOLDER [-o FILE] [--skip-tests]` | Pack it as a `.easystep` file, once its tests pass |
| `easychain steps publish FOLDER [--share] --server URL [--key KEY] [--workspace ID]` | Publish it on a server (making the package there if it's new); `--share` shares it too (Owners) |
| `easychain steps install ID@VERSION --server URL` | Install a version from the server's registry |
| `easychain steps install FILE.easystep [--server URL \| --flows DIR]` | Import a file on a server, or install it next to local flows |
| `easychain steps list [--server URL \| --flows DIR]` | The installed steps (and, with a server, its registry) |

`--server` and `--key` can come from `EASYCHAIN_SERVER` and `EASYCHAIN_KEY`. Without a server,
`--flows` defaults to `EASYCHAIN_WORKSPACE` or `~/.easychain/flows`.

## The API

All under `/api/custom-steps`, in the request's [workspace](workspaces.md):

| Endpoint | What it does |
|---|---|
| `GET /api/custom-steps` | The workspace's packages and the installed steps (with the flows using each) |
| `GET /api/custom-steps/registry` | Every version shared on the server, by package, and whether each is installed here |
| `POST /api/custom-steps` | Make a package: `{id, name}` (the working example) or `{package}` |
| `GET`, `PUT`, `DELETE /api/custom-steps/{id}` | A package's draft, files, form and versions; save the draft (`{package}` or `{files}`); delete it (installed copies stay) |
| `POST /api/custom-steps/{id}/test` | Run its tests: `{files?, cases?, target: python\|js}` |
| `POST /api/custom-steps/{id}/publish` | Run the tests and publish the draft (`{files?}`): 422 with the results when a case fails, 409 when the version exists |
| `POST`, `DELETE /api/custom-steps/{id}/versions/{v}/share` | Share with every workspace, or stop (Owner) |
| `GET /api/custom-steps/{id}/versions/{v}` | Review a version: code, reads and sets, network, packages |
| `GET /api/custom-steps/{id}/versions/{v}/file` | Download it as a `.easystep` file |
| `POST`, `DELETE /api/custom-steps/{id}/versions/{v}/install` | Install, or remove (409 with the flows that use it) |
| `GET /api/custom-steps/{id}/diff?before=…&after=…` | What changes for a step between two versions |
| `POST /api/custom-steps/import/preview`, `POST /api/custom-steps/import` | Review or import a `.easystep` file (a `file` upload, or `{data}` in base64) |

## Errors you might see

| Message | What to do |
|---|---|
| The custom step “word-count” isn't installed in this workspace | Install it in Custom steps, or import its file. The fix opens the page. |
| Version 0.1.0 of “word-count” isn't installed here | Install that version, or use the fix to switch the step to the installed one. |
| “Text to count” should be a Flow Data field name / is not set by an earlier step | Pick a field the flow has, as for any step. |
| “mode” isn't a setting of Count words 0.2.0 | A value the version doesn't have (a warning): it is ignored. |
| Count words and “Other step” both define `helper` | Two packages (or a Code step) use the same top-level name. Rename the step, or ask the package's author to keep helpers inside `run()` or give them a name of their own. |
| The installed copy of word-count 0.1.0 can't be read | Its files were changed or removed by hand. Install it again. |
| N of M test case(s) failed, so this version wasn't published | The failing cases are listed. Fix the code or the case and publish again. |
| The custom step … has no JavaScript version, so it can't be in a LangGraph.js export | Add `step.js` and publish a new version, or export as Python. |
