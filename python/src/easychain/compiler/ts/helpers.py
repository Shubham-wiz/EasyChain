"""Helper functions the LangGraph.js export may include (the TypeScript side of helpers.py).

They are copied into the generated module only when a step needs them, so the exported
project stays self-contained: it needs LangChain.js and LangGraph.js, nothing from Easy
Chain. Each one does what its Python twin does, so a flow behaves the same in both.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TsHelper:
    name: str
    code: str
    # module -> names it imports (values) and types.
    imports: tuple[tuple[str, tuple[str, ...]], ...] = ()
    type_imports: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Other helpers this one calls.
    requires: tuple[str, ...] = ()
    # npm packages the export needs for it (besides LangChain.js and LangGraph.js).
    packages: tuple[str, ...] = ()
    # Reducers appear in Flow Data and must be defined before it.
    reducer: bool = False


TRUTHY = TsHelper(
    "truthy",
    r"""
/** Whether a value counts as "yes" the way Easy Chain's rules see it: empty text, lists and
 * objects, zero and nothing are no. */
export function truthy(value: unknown): boolean {
  if (Array.isArray(value)) return value.length > 0;
  if (value !== null && typeof value === "object") return Object.keys(value).length > 0;
  return Boolean(value);
}
""",
)

TEXT = TsHelper(
    "text",
    r"""
/** A value as text for a rule to look at: nothing for an empty value, JSON for lists and
 * objects. */
export function text(value: unknown): string {
  if (!truthy(value)) return "";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}
""",
    requires=("truthy",),
)

SIZE = TsHelper(
    "size",
    r"""
/** How long a text (in characters) or a list is, or how many keys an object has. */
export function size(value: unknown): number {
  if (value === null || value === undefined) return 0;
  if (typeof value === "string") return [...value].length;
  if (Array.isArray(value)) return value.length;
  if (typeof value === "object") return Object.keys(value).length;
  return String(value).length;
}
""",
)

SAME = TsHelper(
    "same",
    r"""
/** Whether two values are equal, comparing lists and objects by what they hold. */
export function same(a: unknown, b: unknown): boolean {
  if (a === b || (a == null && b == null)) return true;
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null) return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  return keysA.every((key) => same((a as Record<string, unknown>)[key], (b as Record<string, unknown>)[key]));
}
""",
)

HAS = TsHelper(
    "has",
    r"""
/** Whether a text contains some text, a list contains an item, or an object has a key. */
export function has(container: unknown, item: unknown): boolean {
  if (typeof container === "string") return container.includes(String(item));
  if (Array.isArray(container)) return container.some((entry) => same(entry, item));
  if (container !== null && typeof container === "object") return String(item) in container;
  return false;
}
""",
    requires=("same",),
)

MULTIPLY = TsHelper(
    "multiply",
    r"""
/** `left * right` in a Decision or Jump expression. Like Python, a text or a list times a
 * whole number repeats it, refusing to make one so long it would use up the memory. */
export function multiply(left: unknown, right: unknown): unknown {
  for (const [repeated, count] of [[left, right], [right, left]]) {
    if ((typeof repeated === "string" || Array.isArray(repeated)) && Number.isInteger(count)) {
      if (repeated.length * (count as number) > 1_000_000) {
        throw new Error(
          "An expression tried to make a text or list longer than a million characters or " +
            "items. Check the numbers it multiplies.",
        );
      }
      if (typeof repeated === "string") return repeated.repeat(Math.max(0, count as number));
      return Array.from({ length: Math.max(0, count as number) }, () => repeated).flat();
    }
  }
  return (left as number) * (right as number);
}
""",
)

FILL = TsHelper(
    "fill",
    r"""
/** Put Flow Data values into {field} and environment variables into {secret:NAME}. */
export function fill(template: string, data: Record<string, any>): string {
  return template.replace(/\{((?:secret:)?[A-Za-z_][A-Za-z0-9_]*)\}/g, (_match, name: string) => {
    if (name.startsWith("secret:")) return process.env[name.slice("secret:".length)] ?? "";
    const found = data[name];
    if (found === null || found === undefined) return "";
    return typeof found === "object" ? JSON.stringify(found) : String(found);
  });
}
""",
)

FILL_URL = TsHelper(
    "fillUrl",
    r"""
/** Like fill(), but URL-encodes every value, "/" included, so no value can change which
 * address is called. A placeholder that starts the URL (a base address such as {base_url})
 * is used as it is. A value that would make a part of the path empty, "." or ".." is refused.
 */
export function fillUrl(template: string, data: Record<string, any>): string {
  const placeholder = /\{(?:secret:)?[A-Za-z_][A-Za-z0-9_]*\}/g;
  const quote = (value: string) =>
    encodeURIComponent(value).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
  const encoded = (part: string) => part.replace(placeholder, (found) => quote(fill(found, data)));
  let start = "";
  const first = template.match(/^\{(?:secret:)?[A-Za-z_][A-Za-z0-9_]*\}/);
  if (first) {
    start = fill(first[0], data);
    template = template.slice(first[0].length);
  }
  const mark = template.indexOf("?");
  const path = mark < 0 ? template : template.slice(0, mark);
  const parts = path.split("/").map((part) => {
    const filled = encoded(part);
    if (filled !== part && ["", ".", ".."].includes(filled)) {
      const shown = filled ? `“${filled}”` : "empty";
      throw new Error(`${part} in the URL is ${shown}, which would call a different address. Give it a real value.`);
    }
    return filled;
  });
  return start + parts.join("/") + (mark < 0 ? "" : "?" + encoded(template.slice(mark + 1)));
}
""",
    requires=("fill",),
)

FILL_JSON = TsHelper(
    "fillJson",
    r"""
/** Like fill(), but writes values as JSON so quotes and newlines can't break the body.
 *
 * "{field}" becomes a JSON string, a bare {field} becomes its JSON value, and a placeholder
 * inside a longer string is escaped.
 */
export function fillJson(template: string, data: Record<string, any>): string {
  const out: string[] = [];
  let inString = false;
  let pos = 0;
  for (const match of template.matchAll(/\{(?:secret:)?[A-Za-z_][A-Za-z0-9_]*\}/g)) {
    const start = match.index ?? 0;
    const literal = template.slice(pos, start);
    for (let i = 0; i < literal.length; i++) {
      if (literal[i] === '"' && (i === 0 || literal[i - 1] !== "\\")) inString = !inString;
    }
    const value = fill(match[0], data);
    const name = match[0].slice(1, -1);
    const found = name.startsWith("secret:") ? value : data[name];
    const end = start + match[0].length;
    if (inString && literal.endsWith('"') && template[end] === '"') {
      out.push(literal.slice(0, -1) + JSON.stringify(value));
      pos = end + 1;
      inString = false;
      continue;
    }
    out.push(literal);
    out.push(inString ? JSON.stringify(value).slice(1, -1) : JSON.stringify(found ?? null));
    pos = end;
  }
  out.push(template.slice(pos));
  return out.join("");
}
""",
    requires=("fill",),
)

READABLE_TEXT = TsHelper(
    "readableText",
    r"""
const SKIPPED_TAGS = new Set(["script", "style", "noscript", "head", "svg", "template"]);
const BLOCK_TAGS = new Set([
  "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
  "section", "article", "header", "footer", "pre", "blockquote",
]);
const ENTITIES: Record<string, string> = {
  amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ", copy: "©", reg: "®",
  hellip: "…", mdash: "—", ndash: "–", lsquo: "‘", rsquo: "’", ldquo: "“", rdquo: "”",
};

/** Turn `&amp;`, `&#39;` and friends into the characters they stand for. */
function decodeEntities(value: string): string {
  return value.replace(/&(#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z]+);/g, (found, name: string) => {
    if (name[0] === "#") {
      const code = name[1] === "x" || name[1] === "X" ? parseInt(name.slice(2), 16) : parseInt(name.slice(1), 10);
      return Number.isFinite(code) ? String.fromCodePoint(code) : found;
    }
    return ENTITIES[name.toLowerCase()] ?? found;
  });
}

/** Turn an HTML page into the plain text a person would read. */
export function readableText(page: string): string {
  if (!page.includes("<")) return page.trim();
  const parts: string[] = [];
  let skipping = 0;
  const tags = /<!--[\s\S]*?-->|<![^>]*>|<\/?([A-Za-z][A-Za-z0-9-]*)\b[^>]*>/g;
  let pos = 0;
  for (const match of page.matchAll(tags)) {
    const start = match.index ?? 0;
    if (!skipping && start > pos) parts.push(decodeEntities(page.slice(pos, start)));
    pos = start + match[0].length;
    const tag = match[1]?.toLowerCase();
    if (!tag) continue;
    const closing = match[0][1] === "/";
    if (SKIPPED_TAGS.has(tag)) {
      if (!closing) skipping += 1;
      else if (skipping) skipping -= 1;
    } else if (BLOCK_TAGS.has(tag)) {
      parts.push("\n");
    }
  }
  if (!skipping && pos < page.length) parts.push(decodeEntities(page.slice(pos)));
  const lines = parts.join("").split(/\r\n|\r|\n/).map((line) => line.replace(/\s+/g, " ").trim());
  return lines.join("\n").replace(/\n{3,}/g, "\n\n").trim();
}
""",
)

PICK_EXIT = TsHelper(
    "pickExit",
    r"""
/** Match an AI reply to one of a Decision's exit names.
 *
 * The reply must be an exit name, or start with one ("Refund, because ..."), ignoring case,
 * spaces and punctuation. Longer names are tried first, so "No refund" isn't taken for "No".
 * Anything else ("None of the above", "Not a complaint") takes the otherwise exit.
 */
export function pickExit(reply: string, exits: string[], otherwise: string): string {
  const wordsOf = (value: string) => value.toLowerCase().match(/[\p{L}\p{N}_]+/gu) ?? [];
  const said = wordsOf(reply);
  const longestFirst = [...exits].sort((a, b) => wordsOf(b).length - wordsOf(a).length);
  for (const name of longestFirst) {
    const words = wordsOf(name);
    const starts = words.length > 0 && words.every((word, i) => said[i] === word);
    if (reply.trim().toLowerCase() === name.trim().toLowerCase() || starts) return name;
  }
  return otherwise;
}
""",
)

PICK_OPTION = TsHelper(
    "pickOption",
    r"""
/** The option a person picked: the one their answer names exactly (ignoring case and
 * spaces), or undefined. */
export function pickOption(answer: string, options: string[]): string | undefined {
  const tidy = (value: string) => value.split(/\s+/).filter(Boolean).join(" ").toLowerCase();
  return options.find((option) => tidy(option) === tidy(answer));
}
""",
)

MERGE_OBJECTS = TsHelper(
    "mergeObjects",
    r"""
/** Update rule "merge": add the new keys to the existing object. */
export function mergeObjects(
  old: Record<string, any> | null | undefined,
  update: Record<string, any> | null | undefined,
): Record<string, any> {
  return { ...(old ?? {}), ...(update ?? {}) };
}
""",
    reducer=True,
)

COLLECT_ITEMS = TsHelper(
    "collectItems",
    r"""
/** Update rule for For Each results: null starts a new list, anything else is added. */
export function collectItems(old: any[] | null | undefined, update: any[] | null | undefined): any[] {
  if (update === null || update === undefined) return [];
  return [...(old ?? []), ...update];
}
""",
    reducer=True,
)

AS_TEXT = TsHelper(
    "asText",
    r"""
/** Put a list or object into a prompt as readable text (one list item per paragraph). */
export function asText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (Array.isArray(value)) return value.map(asText).join("\n\n");
  if (typeof value === "object") return JSON.stringify(value, null, 2);
  return String(value);
}
""",
)

IDEMPOTENCY_KEY = TsHelper(
    "idempotencyKey",
    r"""
/** A key that stays the same when this step is retried or resumed after a crash. */
export function idempotencyKey(): string {
  const configurable = getConfig().configurable ?? {};
  const task = `${configurable.thread_id ?? ""}|${configurable.checkpoint_ns ?? ""}`;
  return createHash("sha256").update(task).digest("hex").slice(0, 32);
}
""",
    imports=(("node:crypto", ("createHash",)), ("@langchain/langgraph", ("getConfig",))),
)

RUN_ONCE = TsHelper(
    "runOnce",
    r"""
/** Do a side effect at most once per key, remembering its result in the LangGraph store. */
export async function runOnce<T>(key: string, action: () => T | Promise<T>): Promise<T> {
  const store = getStore();
  if (!store) return await action();
  const saved = await store.get(["side_effects"], key);
  if (saved) return saved.value.result as T;
  const result = await action();
  try {
    await store.put(["side_effects"], key, { result: JSON.parse(JSON.stringify(result ?? null)) });
  } catch {
    // results that can't be stored as JSON aren't remembered
  }
  return result;
}
""",
    imports=(("@langchain/langgraph", ("getStore",)),),
)

TELL_AGENT = TsHelper(
    "tellAgent",
    r"""
/** When a tool fails, tell the agent (so it can try another way) instead of stopping. */
export function tellAgent(error: unknown): string {
  const name = error instanceof Error ? error.name : "Error";
  const message = error instanceof Error ? error.message : String(error);
  return `The tool failed (${name}): ${message}`;
}
""",
)

MODEL_CALL_LIMIT = TsHelper(
    "modelCallLimit",
    r"""
/** Agent add-on "Most model calls": no more than `runLimit` model calls for one request; then
 * the agent stops with what it has. (LangChain.js's modelCallLimitMiddleware checks before
 * the model step, which a turn whose tool calls were all refused, by a tool-call limit or a
 * person, goes straight past; this checks every call.) */
export function modelCallLimit(runLimit: number) {
  return createMiddleware({
    name: "ModelCallLimitMiddleware",
    wrapModelCall: async (request, handler) => {
      const messages = request.state.messages;
      const start = messages.findLastIndex((message) => HumanMessage.isInstance(message)) + 1;
      const made = messages.slice(start).filter((message) => AIMessage.isInstance(message)).length;
      if (made >= runLimit) {
        return new AIMessage(`Model call limits exceeded: run level call limit reached with ${made} model calls`);
      }
      return handler(request);
    },
  });
}
""",
    imports=(("langchain", ("AIMessage", "createMiddleware", "HumanMessage")),),
)

WITH_RUN_POLICY = TsHelper(
    "withRunPolicy",
    r"""
/** Run a step that an agent uses as a tool with the step's own time limit and retries, the
 * way LangGraph runs a step in the flow. */
export async function withRunPolicy<T>(
  step: () => Promise<T>,
  { timeout, maxAttempts = 1, initialInterval = 1 }: { timeout?: number; maxAttempts?: number; initialInterval?: number },
): Promise<T> {
  for (let attempt = 1; ; attempt++) {
    try {
      if (!timeout) return await step();
      let timer: NodeJS.Timeout | undefined;
      const limit = new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => reject(new Error(`It took longer than its time limit (${timeout} s).`)), timeout * 1000);
      });
      try {
        return await Promise.race([step(), limit]);
      } finally {
        clearTimeout(timer);
      }
    } catch (error) {
      if (isGraphBubbleUp(error) || attempt >= maxAttempts) throw error; // a pause isn't a failure
      await new Promise((resolve) => setTimeout(resolve, initialInterval * 2 ** (attempt - 1) * 1000));
    }
  }
}
""",
    imports=(("@langchain/langgraph", ("isGraphBubbleUp",)),),
)

KEYWORD_EMBEDDINGS = TsHelper(
    "KeywordEmbeddings",
    r"""
const COMMON_WORDS = new Set(
  (
    "the and for are but not you all any can had her was one our out has his how its may " +
    "new now old see two way who did get got let put say she too use this that with from " +
    "have what when where which will your about would there their them they been into " +
    "than then these those some such only also just does"
  ).split(" "),
);

/** Embeddings without a model: each word is hashed into one of `dims` slots. */
export class KeywordEmbeddings extends Embeddings {
  constructor(private readonly dims: number = 256) {
    super({});
  }

  private embed(text: string): number[] {
    const vector = new Array<number>(this.dims).fill(0);
    for (const word of text.toLowerCase().match(/[a-z0-9]{3,}/g) ?? []) {
      if (COMMON_WORDS.has(word)) continue;
      const digest = createHash("md5").update(word.slice(0, 6)).digest();
      const slot = digest.readUInt32LE(0) % this.dims;
      vector[slot] += digest[4] & 1 ? 1 : -1;
    }
    const norm = Math.sqrt(vector.reduce((sum, v) => sum + v * v, 0)) || 1;
    return vector.map((v) => v / norm);
  }

  async embedDocuments(texts: string[]): Promise<number[][]> {
    return texts.map((text) => this.embed(text));
  }

  async embedQuery(text: string): Promise<number[]> {
    return this.embed(text);
  }
}
""",
    imports=(("node:crypto", ("createHash",)), ("@langchain/core/embeddings", ("Embeddings",))),
)

SEARCH_KNOWLEDGE = TsHelper(
    "searchKnowledge",
    r"""
/** A passage of a Knowledge Base, numbered for citing. */
export type Passage = {
  n: number;
  id: string;
  doc_id: string;
  text: string;
  title: string | null;
  source: string | null;
  page: number | null;
  heading: string | null;
  score: number;
  similarity?: number;
  matched: "both" | "words" | "meaning";
};

/** Runs SQL on the database that holds the Knowledge Bases: rows for a query and its values. */
type KnowledgeQuery = (sql: string, values: unknown[]) => Promise<Record<string, any>[]>;

const KNOWLEDGE_DATABASES = new Map<string, { query: KnowledgeQuery; postgres: boolean }>();
const KNOWLEDGE_VECTORS = new Map<string, { stamp: unknown; ids: string[]; matrix: Float32Array[] }>();

/** The database that holds the Knowledge Bases: EASYCHAIN_KNOWLEDGE_URL, else
 * EASYCHAIN_DATABASE_URL, else Easy Chain's own SQLite file. */
async function knowledgeDatabase(): Promise<{ query: KnowledgeQuery; postgres: boolean; url: string }> {
  let url = process.env.EASYCHAIN_KNOWLEDGE_URL || process.env.EASYCHAIN_DATABASE_URL || "";
  if (!url) {
    const home = process.env.EASYCHAIN_HOME || join(homedir(), ".easychain");
    url = `sqlite:///${join(home, "easychain.db")}`;
  }
  let found = KNOWLEDGE_DATABASES.get(url);
  if (!found) {
    const [scheme, rest] = [url.split("://")[0].split("+")[0], url.split("://").slice(1).join("://")];
    if (scheme === "postgresql" || scheme === "postgres") {
      const { default: pg } = await import("pg");
      const pool = new pg.Pool({ connectionString: `postgresql://${rest}` });
      found = {
        postgres: true,
        query: async (sql, values) => {
          let n = 0;
          const numbered = sql.replace(/\?/g, () => `$${++n}`);
          return (await pool.query(numbered, values)).rows;
        },
      };
    } else {
      const { DatabaseSync } = await import("node:sqlite");
      const db = new DatabaseSync(rest.replace(/^\/(?=[A-Za-z]:)/, ""), { readOnly: true });
      found = {
        postgres: false,
        query: async (sql, values) => db.prepare(sql).all(...(values as any[])) as Record<string, any>[],
      };
    }
    KNOWLEDGE_DATABASES.set(url, found);
  }
  return { ...found, url };
}

/** The words of a question that say what it's about, for full-text search. */
function knowledgeWords(query: string): string[] {
  const common = new Set(
    (
      "a an and are as at be but by can could did do does for from get got had has have how " +
      "i if in into is it its me my no not of on or our so than that the their them then " +
      "there these they this to too us was we were what when where which who why will with " +
      "would you your about any some please tell know"
    ).split(" "),
  );
  const words = (query.toLowerCase().match(/[a-z0-9]+/g) ?? []).filter((w) => w.length > 1);
  return words.filter((w) => !common.has(w)).slice(0, 30);
}

/** (chunk id, cosine similarity) for the embeddings closest to the question's. */
async function knowledgeByMeaning(
  db: { query: KnowledgeQuery; postgres: boolean; url: string },
  base: string,
  vector: number[],
  limit: number,
): Promise<[string, number][]> {
  if (db.postgres) {
    const [found] = await db.query(
      "SELECT format_type(atttypid, atttypmod) AS kind FROM pg_attribute " +
        "WHERE attrelid = 'kb_chunks'::regclass AND attname = 'embedding'",
      [],
    );
    if (found?.kind?.startsWith("vector")) {
      const dims = vector.length;
      const distance = `(embedding::vector(${dims})) <=> CAST(? AS vector(${dims}))`;
      const q = "[" + vector.map((v) => v.toFixed(7)).join(",") + "]";
      const rows = await db.query(
        `SELECT id, 1 - (${distance}) AS similarity FROM kb_chunks WHERE kb_id = ? ` +
          `AND embedding IS NOT NULL ORDER BY ${distance} LIMIT ?`,
        [q, base, q, limit],
      );
      return rows.map((r) => [r.id, Number(r.similarity)]);
    }
  }
  // Without pgvector: compare against every chunk (fine for thousands of chunks).
  const [stamp] = await db.query("SELECT updated_at FROM kb_bases WHERE id = ?", [base]);
  const key = `${db.url}|${base}`;
  let cached = KNOWLEDGE_VECTORS.get(key);
  if (!cached || cached.stamp !== stamp?.updated_at) {
    const rows = await db.query("SELECT id, embedding FROM kb_chunks WHERE kb_id = ? AND embedding IS NOT NULL", [base]);
    const matrix = rows.map((r) => {
      const bytes = r.embedding as Uint8Array;
      const values = new Float32Array(bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength));
      const norm = Math.hypot(...values) || 1;
      return values.map((v) => v / norm);
    });
    cached = { stamp: stamp?.updated_at, ids: rows.map((r) => r.id), matrix };
    KNOWLEDGE_VECTORS.set(key, cached);
  }
  if (!cached.ids.length || cached.matrix[0].length !== vector.length) return [];
  const norm = Math.hypot(...vector) || 1;
  const q = Float32Array.from(vector, (v) => v / norm);
  const scores = cached.matrix.map((row) => row.reduce((sum, v, i) => sum + v * q[i], 0));
  return scores
    .map((score, i): [string, number] => [cached.ids[i], score])
    .sort((a, b) => b[1] - a[1])
    .slice(0, limit);
}

/** Chunk ids that share the most (and the rarest) words with the question. */
async function knowledgeByWords(
  db: { query: KnowledgeQuery; postgres: boolean },
  base: string,
  query: string,
  limit: number,
): Promise<string[]> {
  const words = knowledgeWords(query);
  if (!words.length) return [];
  if (db.postgres) {
    const q = words.join(" | ");
    const rows = await db.query(
      "SELECT id FROM kb_chunks WHERE kb_id = ? AND tsv @@ to_tsquery('english', ?) " +
        "ORDER BY ts_rank_cd(tsv, to_tsquery('english', ?)) DESC LIMIT ?",
      [base, q, q, limit],
    );
    return rows.map((r) => r.id);
  }
  const match = words.map((w) => `"${w}"`).join(" OR ");
  const rows = await db.query(
    "SELECT chunk_id FROM kb_chunks_fts WHERE kb_chunks_fts MATCH ? AND kb_id = ? " +
      "ORDER BY bm25(kb_chunks_fts) LIMIT ?",
    [match, base, limit],
  );
  return rows.map((r) => r.chunk_id);
}

/** The passages of a Knowledge Base that best match a question, best first.
 *
 * mode: "hybrid" (meaning and words, merged by reciprocal rank fusion), "meaning"
 * (embeddings only) or "words" (full-text search only). minSimilarity drops passages found
 * only by meaning that are less similar than this (0 to 1), so an unrelated question can
 * come back with nothing.
 */
export async function searchKnowledge(
  base: string,
  query: string,
  embeddings: EmbeddingsInterface,
  { topK = 4, mode = "hybrid", minSimilarity = 0 }: { topK?: number; mode?: "hybrid" | "meaning" | "words"; minSimilarity?: number } = {},
): Promise<Passage[]> {
  if (!query.trim()) return [];
  const db = await knowledgeDatabase();
  const pool = Math.max(topK * 4, 20);
  const byWords = mode !== "meaning" ? await knowledgeByWords(db, base, query, pool) : [];
  let byMeaning: [string, number][] = [];
  if (mode !== "words") {
    const near = await knowledgeByMeaning(db, base, await embeddings.embedQuery(query), pool);
    const worded = new Set(byWords);
    byMeaning = near.filter(([id, similarity]) => similarity >= minSimilarity || worded.has(id));
  }
  const similarity = new Map(byMeaning);
  const scores = new Map<string, number>();
  for (const ids of [byMeaning.map(([id]) => id), byWords]) {
    ids.forEach((id, i) => scores.set(id, (scores.get(id) ?? 0) + 1 / (60 + i + 1)));
  }
  const best = [...scores.keys()].sort((a, b) => scores.get(b)! - scores.get(a)!).slice(0, topK);
  if (!best.length) return [];
  const rows = await db.query(
    "SELECT id, doc_id, text, title, source, page, heading FROM kb_chunks " +
      `WHERE id IN (${best.map(() => "?").join(", ")})`,
    best,
  );
  const byId = new Map(rows.map((row) => [row.id as string, row]));
  const words = new Set(byWords);
  const hits: Passage[] = [];
  for (const id of best) {
    const row = byId.get(id);
    if (!row) continue;
    const hit: Passage = { ...(row as any), n: hits.length + 1, score: Math.round(scores.get(id)! * 1e5) / 1e5 } as Passage;
    if (similarity.has(id)) hit.similarity = Math.round(similarity.get(id)! * 1e3) / 1e3;
    hit.matched = similarity.has(id) && words.has(id) ? "both" : words.has(id) ? "words" : "meaning";
    hits.push(hit);
  }
  return hits.map(({ n, ...rest }) => ({ n, ...rest }) as Passage);
}
""",
    imports=(("node:os", ("homedir",)), ("node:path", ("join",))),
    type_imports=(("@langchain/core/embeddings", ("EmbeddingsInterface",)),),
    packages=("pg", "@types/pg"),
)

CITE_PASSAGES = TsHelper(
    "citePassages",
    r"""
/** Passages numbered for citing: "[1] Title (source, page 3)" then the text. */
export function citePassages(hits: Passage[]): string {
  return hits
    .map((hit) => {
      const where = [hit.source ?? "", hit.page ? `page ${hit.page}` : ""].filter(Boolean).join(", ");
      let title = hit.title || "Untitled";
      if (hit.heading && !title.toLowerCase().includes(hit.heading.toLowerCase())) title = `${title} › ${hit.heading}`;
      return `[${hit.n}] ${title}${where ? ` (${where})` : ""}\n${hit.text.trim()}`;
    })
    .join("\n\n");
}
""",
    requires=("searchKnowledge",),
)

RERANK_PASSAGES = TsHelper(
    "rerankPassages",
    r"""
/** Ask an AI model which passages answer the question best; keep those, best first. */
export async function rerankPassages(
  model: BaseChatModel,
  query: string,
  hits: Passage[],
  topK: number,
): Promise<Passage[]> {
  if (hits.length <= 1) return hits.slice(0, topK);
  const listing = hits.map((hit) => `[${hit.n}] ${hit.text.slice(0, 800)}`).join("\n\n");
  const reply = await model.invoke([
    [
      "system",
      "Rank the passages by how well they answer the question. Reply with the passage " +
        "numbers only, best first, separated by commas.",
    ],
    ["human", `Question: ${query}\n\nPassages:\n\n${listing}`],
  ]);
  const byN = new Map(hits.map((hit) => [hit.n, hit]));
  const order = [...new Set((reply.text.match(/\d+/g) ?? []).map(Number))];
  const picked = order.filter((n) => byN.has(n)).map((n) => byN.get(n)!);
  picked.push(...hits.filter((hit) => !picked.includes(hit)));
  return picked.slice(0, topK).map((hit, i) => ({ ...hit, n: i + 1 }));
}
""",
    type_imports=(("@langchain/core/language_models/chat_models", ("BaseChatModel",)),),
    requires=("searchKnowledge",),
)

MEMORY = TsHelper(
    "memory",
    r"""
/** Where a user's memories live: ["memories", user id], or the conversation without one. */
export function memoryNamespace(user?: unknown): string[] {
  const who = user ? String(user) : String(getConfig().configurable?.thread_id ?? "anyone");
  return ["memories", who];
}

function memoryStore() {
  const store = getStore();
  if (!store) {
    throw new Error(
      "Long-term memory needs a LangGraph store: buildGraph({ store: new InMemoryStore() }), " +
        "or a database store.",
    );
  }
  return store;
}

/** Save one fact. */
export async function rememberFact(namespace: string[], fact: string): Promise<void> {
  if (fact.trim()) await memoryStore().put(namespace, randomUUID().replace(/-/g, ""), { fact: fact.trim() });
}

/** Remembered facts, the ones sharing most words with the query first (newest first otherwise). */
export async function recallFacts(namespace: string[], query = "", limit = 10): Promise<string[]> {
  const items = await memoryStore().search(namespace, { limit: 1000 });
  items.sort((a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime());
  const facts = items.map((item) => String(item.value.fact ?? ""));
  if (query) {
    const stems = (text: string) => new Set((text.toLowerCase().match(/[a-z0-9]{3,}/g) ?? []).map((w) => w.slice(0, 4)));
    const wanted = stems(query);
    const shared = (fact: string) => [...stems(fact)].filter((stem) => wanted.has(stem)).length;
    facts.sort((a, b) => shared(b) - shared(a));
  }
  return facts.slice(0, limit);
}
""",
    imports=(("node:crypto", ("randomUUID",)), ("@langchain/langgraph", ("getConfig", "getStore"))),
)

MEMORY_TOOLS = TsHelper(
    "memoryTools",
    r"""
/** Long-term memory for an agent: remember facts about the user and recall them later.
 *
 * Memories belong to the `user_id` field when the flow has one, otherwise to the conversation.
 */
export function memoryTools(data: Record<string, any>) {
  const namespace = memoryNamespace(data.user_id);
  const remember = tool(
    async ({ fact }) => {
      await rememberFact(namespace, fact);
      return "Remembered.";
    },
    {
      name: "remember",
      description: "Save a fact about the user, to use in later conversations.",
      schema: z.object({ fact: z.string() }),
    },
  );
  const recall = tool(
    async ({ query }) => {
      const facts = await recallFacts(namespace, query ?? "");
      return facts.map((fact) => `- ${fact}`).join("\n") || "Nothing remembered yet.";
    },
    {
      name: "recall",
      description: "Look up what was remembered about the user before.",
      schema: z.object({ query: z.string().optional() }),
    },
  );
  return [remember, recall];
}
""",
    imports=(("langchain", ("tool",)), ("zod", ("z",))),
    requires=("memory",),
)

SQL = TsHelper(
    "sql",
    r"""
type SqlDatabase = {
  dialect: "sqlite" | "postgresql";
  run: (sql: string, values: Record<string, unknown>, readOnly: boolean, maxRows: number) => Promise<Record<string, unknown>[]>;
  tables: () => Promise<string[]>;
  describe: (table: string) => Promise<string>;
};

const SQL_DATABASES = new Map<string, SqlDatabase>();

/** A database from its URL. {secret:NAME} comes from the environment and {home} is the Easy
 * Chain folder (~/.easychain, or EASYCHAIN_HOME). SQLite and Postgres are supported. */
async function sqlDatabase(connection: string): Promise<SqlDatabase> {
  const home = process.env.EASYCHAIN_HOME || join(homedir(), ".easychain");
  const url = connection
    .replace(/\{secret:([A-Za-z_][A-Za-z0-9_]*)\}/g, (_m, name: string) => process.env[name] ?? "")
    .replace("{home}", home);
  const known = SQL_DATABASES.get(url);
  if (known) return known;
  const scheme = url.split("://")[0].split("+")[0];
  const rest = url.split("://").slice(1).join("://");
  let database: SqlDatabase;
  if (scheme === "postgresql" || scheme === "postgres") {
    const { default: pg } = await import("pg");
    const pool = new pg.Pool({ connectionString: `postgresql://${rest}` });
    database = {
      dialect: "postgresql",
      run: async (sql, values, readOnly, maxRows) => {
        const names: unknown[] = [];
        const numbered = sql.replace(/:([a-z][a-z0-9_]*)/g, (_m, name: string) => {
          names.push(values[name]);
          return `$${names.length}`;
        });
        const client = await pool.connect();
        try {
          await client.query(readOnly ? "BEGIN READ ONLY" : "BEGIN");
          await client.query("SET LOCAL statement_timeout = 60000");
          const result = await client.query(numbered, names);
          await client.query(readOnly ? "ROLLBACK" : "COMMIT");
          if (!result.fields?.length) return [{ rows_changed: result.rowCount ?? 0 }];
          return result.rows.slice(0, maxRows).map(sqlRow);
        } catch (error) {
          await client.query("ROLLBACK").catch(() => undefined);
          throw error;
        } finally {
          client.release();
        }
      },
      tables: async () =>
        (await pool.query("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")).rows.map(
          (r) => r.tablename,
        ),
      describe: async (table) => {
        const columns = await pool.query(
          "SELECT column_name, upper(data_type) AS type FROM information_schema.columns " +
            "WHERE table_schema = 'public' AND table_name = $1 ORDER BY ordinal_position",
          [table],
        );
        const keys = await pool.query(
          "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid " +
            "AND a.attnum = ANY(i.indkey) WHERE i.indrelid = to_regclass($1) AND i.indisprimary",
          [table],
        );
        const primary = new Set(keys.rows.map((r) => r.attname));
        const parts = columns.rows.map((c) => `${c.column_name} ${c.type}${primary.has(c.column_name) ? " primary key" : ""}`);
        const count = await pool.query(`SELECT count(*) AS n FROM (SELECT 1 FROM "${table}" LIMIT 10001) AS t`);
        return describedTable(table, Number(count.rows[0].n), parts);
      },
    };
  } else {
    const { DatabaseSync } = await import("node:sqlite");
    const db = new DatabaseSync(scheme === "sqlite" ? rest.replace(/^\/(?=[A-Za-z]:)/, "") : url);
    database = {
      dialect: "sqlite",
      run: async (sql, values, readOnly, maxRows) => {
        if (readOnly) db.exec("PRAGMA query_only = ON");
        try {
          const statement = db.prepare(sql);
          const params = Object.fromEntries(Object.entries(values).map(([k, v]) => [k, sqlParam(v)]));
          if (!statement.columns().length) {
            const result = Object.keys(params).length ? statement.run(params) : statement.run();
            return [{ rows_changed: Number(result.changes) }];
          }
          const rows: Record<string, unknown>[] = [];
          for (const row of Object.keys(params).length ? statement.iterate(params) : statement.iterate()) {
            rows.push(sqlRow(row as Record<string, unknown>));
            if (rows.length >= maxRows) break;
          }
          return rows;
        } finally {
          if (readOnly) db.exec("PRAGMA query_only = OFF");
        }
      },
      tables: async () =>
        (
          db.prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name").all() as {
            name: string;
          }[]
        ).map((r) => r.name),
      describe: async (table) => {
        const quoted = `"${table.replace(/"/g, '""')}"`;
        const columns = db.prepare(`PRAGMA table_info(${quoted})`).all() as { name: string; type: string; pk: number }[];
        const parts = columns.map((c) => `${c.name} ${c.type.toUpperCase() || "NULL"}${c.pk ? " primary key" : ""}`);
        for (const fk of db.prepare(`PRAGMA foreign_key_list(${quoted})`).all() as { from: string; table: string; to: string }[]) {
          parts.push(`${fk.from} references ${fk.table}.${fk.to}`);
        }
        const count = db.prepare(`SELECT count(*) AS n FROM (SELECT 1 FROM ${quoted} LIMIT 10001)`).get() as { n: number };
        return describedTable(table, Number(count.n), parts);
      },
    };
  }
  SQL_DATABASES.set(url, database);
  return database;
}

/** A value from a SQL query or for one, as plain JSON (dates become text). */
function sqlRow(row: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(row).map(([key, value]) => [
      key,
      value instanceof Date
        ? value.toISOString()
        : typeof value === "bigint"
          ? Number(value)
          : value instanceof Uint8Array
            ? `<${value.byteLength} bytes>`
            : value,
    ]),
  );
}

function sqlParam(value: unknown): any {
  if (value === undefined || value === null) return null;
  if (typeof value === "boolean") return value ? 1 : 0;
  if (typeof value === "object") return JSON.stringify(value);
  return value;
}

function describedTable(table: string, count: number, parts: string[]): string {
  const rows = count > 10000 ? "more than 10000 rows" : `${count} rows`;
  return `${table} (${rows}): ${parts.join(", ")}`;
}

/** The SQL with its quoted text and comments blanked out, so checks only see the SQL itself. */
function sqlWithoutStrings(statement: string): string {
  return statement.replace(/'(?:[^']|'')*'|"(?:[^"]|"")*"|--[^\n]*|\/\*[\s\S]*?\*\//g, " ");
}

/** Refuse SQL that could change data or settings in a read-only query. */
function checkReadOnlySql(statement: string): void {
  const code = sqlWithoutStrings(statement).trim().toLowerCase();
  if (!/^(select|with|explain|show|describe|pragma|values)\b/.test(code)) {
    throw new Error("This query is read-only, so it can only read data (SELECT). Turn off read-only to change data.");
  }
  const describing =
    /^pragma\s+(\w+\.)?(table_info|table_xinfo|table_list|index_list|index_info|index_xinfo|foreign_key_list|database_list|collation_list|function_list|pragma_list|module_list|compile_options|user_version|schema_version|encoding|page_count|page_size|freelist_count)\b/;
  if (code.startsWith("pragma") && (code.includes("=") || !describing.test(code))) {
    throw new Error(
      "A read-only query can only use PRAGMAs that describe the database (like table_info), not ones that change settings.",
    );
  }
}

/** Run one SQL statement; rows come back as a list of {column: value}. Read-only queries run
 * in a read-only transaction (SQLite's query_only, Postgres' READ ONLY), so they can't change
 * anything even if the SQL tries to. */
export async function runSql(
  connection: string,
  sql: string,
  values: Record<string, unknown> = {},
  { readOnly = true, maxRows = 100 }: { readOnly?: boolean; maxRows?: number } = {},
): Promise<Record<string, unknown>[]> {
  const statement = sql.trim().replace(/;+\s*$/, "").trim();
  if (!statement) throw new Error("There is no SQL to run.");
  if (sqlWithoutStrings(statement).includes(";")) throw new Error("Run one SQL statement at a time.");
  if (readOnly) checkReadOnlySql(statement);
  const database = await sqlDatabase(connection);
  return await database.run(statement, values, readOnly, maxRows);
}

/** The tables and their columns (with types, keys and row counts), for an AI to write SQL. */
export async function describeDatabase(connection: string): Promise<string> {
  const database = await sqlDatabase(connection);
  const lines = [];
  for (const table of await database.tables()) lines.push(await database.describe(table));
  return lines.join("\n") || "The database has no tables.";
}
""",
    imports=(("node:os", ("homedir",)), ("node:path", ("join",))),
    packages=("pg", "@types/pg"),
)

FILE_TOOLS = TsHelper(
    "FILE_TOOLS",
    r"""
/** A Deep Agent's file tools: every one except `execute`. The files live in the run's state
 * (saved with each Save Point), where there is no shell to run commands in. */
export const FILE_TOOLS = ["ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep"] as const;
""",
)

AGENT_FILES = TsHelper(
    "agentFiles",
    r"""
/** Flow Data files ({path: text}), and the skills' files, as a Deep Agent's file area. */
export function agentFiles(files: unknown, skills: Record<string, string> = {}) {
  const found: Record<string, unknown> = files && typeof files === "object" ? { ...files } : {};
  Object.assign(found, skills);
  const now = new Date().toISOString();
  return Object.fromEntries(
    Object.entries(found).map(([path, text]) => [
      path,
      { content: String(text), mimeType: "text/plain", created_at: now, modified_at: now },
    ]),
  );
}
""",
)

FLOW_FILES = TsHelper(
    "flowFiles",
    r"""
/** A Deep Agent's file area as Flow Data: {path: text}, by path. Skills come from the flow
 * each time, and large tool results are the agent's own scratch, so they stay out. */
export function flowFiles(files: unknown): Record<string, string> {
  if (!files || typeof files !== "object") return {};
  const kept = Object.entries(files as Record<string, any>)
    .filter(([path, data]) => data && !path.startsWith("/skills/") && !path.startsWith("/large_tool_results/"))
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return Object.fromEntries(
    kept.map(([path, data]) => [path, Array.isArray(data.content) ? data.content.join("\n") : String(data.content ?? "")]),
  );
}
""",
)

GENERAL_HELPER = TsHelper(
    "generalHelper",
    r"""
/** deepagents' general-purpose helper, with the Deep Agent's own tools, add-ons and skills,
 * so the approvals and limits that apply to the Deep Agent apply to it too. */
export function generalHelper(
  model: BaseChatModel,
  tools: StructuredTool[],
  middleware: AgentMiddleware[],
  skills?: string[],
): SubAgent {
  return {
    ...GENERAL_PURPOSE_SUBAGENT,
    model,
    tools,
    middleware,
    ...(skills ? { skills } : {}),
  };
}
""",
    imports=(("deepagents", ("GENERAL_PURPOSE_SUBAGENT",)),),
    type_imports=(
        ("deepagents", ("SubAgent",)),
        ("langchain", ("AgentMiddleware",)),
        ("@langchain/core/language_models/chat_models", ("BaseChatModel",)),
        ("@langchain/core/tools", ("StructuredTool",)),
    ),
)

ASK_IN_TERMINAL = TsHelper(
    "askInTerminal",
    r"""
/** Answer an Ask a Human step in the terminal (Easy Chain's Inbox does this in the app). */
async function askInTerminal(request: Record<string, any>, ask: (question: string) => Promise<string>) {
  const requests = request.actionRequests ?? request.action_requests;
  if (requests) {
    // An agent wants to use a tool that needs approval (humanInTheLoopMiddleware).
    const decisions = [];
    for (const action of requests) {
      console.log(`\nThe agent wants to use ${action.name} with ${JSON.stringify(action.args)}`);
      if ((await ask("approve? [y/n]> ")).trim().toLowerCase().startsWith("y")) decisions.push({ type: "approve" });
      else decisions.push({ type: "reject", message: await ask("why not?> ") });
    }
    return { decisions };
  }
  console.log(`\n${request.question}`);
  for (const [name, value] of Object.entries(request.show ?? {})) console.log(`  ${name}: ${JSON.stringify(value)}`);
  const kind = request.kind ?? "approve";
  if (kind === "answer") return { action: "approve", value: await ask("answer> ") };
  if (kind === "choose") {
    const options: string[] = request.options ?? [];
    options.forEach((option, i) => console.log(`  ${i + 1}. ${option}`));
    for (;;) {
      const picked = Number((await ask("choose a number> ")).trim());
      if (Number.isInteger(picked) && picked >= 1 && picked <= options.length) {
        return { action: "approve", value: options[picked - 1] };
      }
      console.log(`Type a number from 1 to ${options.length}.`);
    }
  }
  const approved = (await ask("approve? [y/n]> ")).trim().toLowerCase().startsWith("y");
  const answer: Record<string, unknown> = { action: approved ? "approve" : "reject", comment: await ask("comment> ") };
  if (kind === "edit" && approved) {
    const edited = await ask(`new ${request.field} (leave empty to keep it)> `);
    if (edited) answer.value = edited;
  }
  return answer;
}
""",
)


HELPERS: dict[str, TsHelper] = {
    h.name: h
    for h in (
        TRUTHY,
        TEXT,
        SIZE,
        SAME,
        HAS,
        MULTIPLY,
        FILL,
        FILL_URL,
        FILL_JSON,
        READABLE_TEXT,
        PICK_EXIT,
        PICK_OPTION,
        MERGE_OBJECTS,
        COLLECT_ITEMS,
        AS_TEXT,
        IDEMPOTENCY_KEY,
        RUN_ONCE,
        TELL_AGENT,
        WITH_RUN_POLICY,
        MODEL_CALL_LIMIT,
        KEYWORD_EMBEDDINGS,
        SEARCH_KNOWLEDGE,
        CITE_PASSAGES,
        RERANK_PASSAGES,
        MEMORY,
        MEMORY_TOOLS,
        SQL,
        FILE_TOOLS,
        AGENT_FILES,
        FLOW_FILES,
        GENERAL_HELPER,
        ASK_IN_TERMINAL,
    )
}

# Module-level names helper code defines, so steps can't take them.
HELPER_NAMES = frozenset(
    {
        "truthy",
        "text",
        "size",
        "same",
        "has",
        "multiply",
        "fill",
        "fillUrl",
        "fillJson",
        "readableText",
        "decodeEntities",
        "SKIPPED_TAGS",
        "BLOCK_TAGS",
        "ENTITIES",
        "pickExit",
        "pickOption",
        "mergeObjects",
        "collectItems",
        "asText",
        "idempotencyKey",
        "runOnce",
        "tellAgent",
        "withRunPolicy",
        "modelCallLimit",
        "KeywordEmbeddings",
        "COMMON_WORDS",
        "Passage",
        "KnowledgeQuery",
        "KNOWLEDGE_DATABASES",
        "KNOWLEDGE_VECTORS",
        "knowledgeDatabase",
        "knowledgeWords",
        "knowledgeByMeaning",
        "knowledgeByWords",
        "searchKnowledge",
        "citePassages",
        "rerankPassages",
        "memoryNamespace",
        "memoryStore",
        "rememberFact",
        "recallFacts",
        "memoryTools",
        "SqlDatabase",
        "SQL_DATABASES",
        "sqlDatabase",
        "sqlRow",
        "sqlParam",
        "describedTable",
        "sqlWithoutStrings",
        "checkReadOnlySql",
        "runSql",
        "describeDatabase",
        "FILE_TOOLS",
        "agentFiles",
        "flowFiles",
        "generalHelper",
        "askInTerminal",
    }
)
