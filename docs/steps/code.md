# Code

**Runs a small Python function over Flow Data**, for anything the other steps can't do.
An Action. LangGraph: the function becomes a node.

## Writing code

```python
def run(data):
    """Count the words on the page."""
    words = data.get("page", "").split()
    return {"word_count": len(words)}
```

- Read fields with `data["name"]` or `data.get("name")`. Type `data` in the editor to get field
  suggestions.
- Return a dict of the fields to set. Easy Chain reads the returned keys to know which fields
  the step sets. If you build the dict in a variable, list the fields under **Sets these fields**
  (More options), otherwise they are dropped.
- Imports go at the top. In exported code they move into the module's import block.
- Add packages your code needs under **Packages** (Pro). They go into `requirements.txt`.

## Example

```yaml
- id: count_words
  type: code
  name: Count the words
  settings:
    code: |
      def run(data):
          """Count the words on the page."""
          words = data.get("page", "").split()
          return {"word_count": len(words)}
```

## JavaScript, for the LangGraph.js export

Easy Chain runs the Python. To [export the flow as LangGraph.js](../export-js.md), give the step
the same function in JavaScript under **JavaScript (for the LangGraph.js export)** (*More
options*; `code_js` in the flow file). It reads the same Flow Data and returns the same fields:

```yaml
    code_js: |
      function run(data) {
        // Count the words on the page.
        const words = (data.page ?? "").split(/\s+/).filter(Boolean);
        return { word_count: words.length };
      }
```

`run` may be `async`, and the code may import Node's own modules
(`import { crc32 } from "node:zlib";`). The export puts it in its own file,
`src/code/<step>.js`. Without it, a JavaScript export stops with a check that says so; the
Python export doesn't need it. "Run it at most once" applies to the JavaScript too.

## Side effects: run it at most once

Turn on **Run it at most once** (*More options*) when the code changes something elsewhere
(sends an email, writes a file, charges a card). If the step is retried, or the run resumes
after a crash or a restart, the first result is reused instead of running the code again. The
result is remembered in the LangGraph store under a key made from the run and the step's task
(`idempotency_key()`), and the key stays the same across retries and resumes.

If the code calls a service that accepts an idempotency key (Stripe, most payment and email
APIs), pass it `idempotency_key()` as well (it is available in Code steps with this switch on):
then even a crash in the instant after the request was sent can't make it happen twice.

```python
import httpx

def run(data):
    sent = httpx.post("https://api.example.com/send", json={"to": data["email"]},
                      headers={"Idempotency-Key": idempotency_key()})
    return {"receipt": sent.json()}
```

## Limits in this version

- `run` must be a normal function (not `async`) that takes one argument.
- Names that the generated file already uses (such as `graph` or `fill`) can't be redefined.
- **In Easy Chain, code runs in a [sandbox](../sandbox.md)** when Docker is available: a fresh
  container with no network, none of this computer's files or secrets, and limits on memory,
  time and processes. Flow Data comes in as plain values (chat messages as dicts that also allow
  `message.content`). Without Docker it runs in-process, and the check before a run says so.
- Only Python's standard library is in the sandbox: list other packages under **Packages**
  (Pro). Turn on **Let it use the internet** (Pro, *More options*) for code that calls a website
  itself. Exported code runs Code steps in its own process.
