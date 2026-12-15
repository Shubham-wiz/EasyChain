# Custom step

**A step of your own, from a package**: its form, its Python code (and JavaScript), and its
tests, made in **Custom steps** or with `easychain steps`, then installed in the workspace. An
Action. LangGraph: the package's function becomes part of the module, and the step is a node
that calls it with its settings, like a [Code step](code.md).

Installed custom steps are in the Step library with the built-in ones, with their own icon and
form. How to make, test, publish, share and install them is in
[docs/custom-steps.md](../custom-steps.md).

## Settings

| Setting | What it is |
|---|---|
| `package` | The package's id, such as `word-count` |
| `version` | The exact version the step uses, such as `0.1.0`. It stays until you update the step. |
| `values` | The form's values. Missing ones use the package's defaults. |

## Example

```yaml
- id: count_words
  type: custom
  name: Count words
  settings:
    package: word-count
    version: 0.1.0
    values:
      source: answer
      save_as: word_count
```

## The generated code

```python
# Custom step package word-count 0.1.0: Count words
def run_word_count(data, settings):
    """Count the words in a field."""
    text = str(data.get(settings["source"]) or "")
    return {settings["save_as"]: len(text.split())}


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

The package's function is written once, however many steps use it. It runs in the
[sandbox](../sandbox.md) like a Code step, and a package marked `side_effect: true` runs at most
once per run.

## Errors you might see

- **The custom step “word-count” isn't installed in this workspace.** Install it in Custom
  steps (the fix opens the page), or import its `.easystep` file.
- **Version 0.1.0 of “word-count” isn't installed here.** Install it, or use the fix to switch
  to the version that is.
- **Fill in “Text to count”**, **“Mode” should be one of …**, **should be a number**: the
  form's values, as for any step.

The full list is in [docs/custom-steps.md](../custom-steps.md#errors-you-might-see).
