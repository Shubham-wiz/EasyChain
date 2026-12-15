import { Check, MessageSquare, RotateCcw } from "lucide-react";
import { useId, useState } from "react";
import type { CommentReply, CommentThread } from "../../lib/types";
import { cn, timeAgo } from "../../lib/utils";
import { useCan, useRoleNote } from "../../state/auth";
import { useComments } from "../../state/comments";
import { useFlow } from "../../state/flow";
import { useUi } from "../../state/ui";
import { Button, Textarea } from "../ui";

const message = (err: unknown) => (err instanceof Error ? err.message : String(err));

/** A box to write a comment or a reply in. */
function Composer({ label, placeholder, onSend, testId }: { label: string; placeholder: string; onSend: (body: string) => Promise<void>; testId: string }) {
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const id = useId();
  const send = async () => {
    if (!body.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      await onSend(body.trim());
      setBody("");
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-1.5">
      <label htmlFor={id} className="sr-only">
        {label}
      </label>
      <Textarea
        id={id}
        value={body}
        placeholder={placeholder}
        className="min-h-14 text-xs"
        maxLength={4000}
        onChange={(e) => setBody(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
            e.preventDefault();
            void send();
          }
        }}
        data-testid={testId}
      />
      {error && (
        <p className="text-xs text-danger" role="alert">
          {error}
        </p>
      )}
      <div className="flex justify-end">
        <Button size="sm" disabled={!body.trim() || busy} onClick={() => void send()}>
          {label}
        </Button>
      </div>
    </div>
  );
}

function Comment({ comment }: { comment: CommentReply }) {
  return (
    <div className="space-y-0.5">
      <p className="text-[11px] text-faint">
        <span className="font-semibold text-text">{comment.author}</span> · <time dateTime={new Date(comment.at * 1000).toISOString()}>{timeAgo(comment.at)}</time>
      </p>
      <p className="text-xs whitespace-pre-wrap text-text">{comment.body}</p>
    </div>
  );
}

function Thread({ thread, canComment, stepName }: { thread: CommentThread; canComment: boolean; stepName?: string }) {
  const { add, resolve } = useComments();
  const [replying, setReplying] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const resolved = !!thread.resolved_at;
  return (
    <li className={cn("space-y-2 rounded-lg border border-border p-2.5", resolved && "opacity-70")} data-testid={`comment-thread-${thread.id}`} data-resolved={resolved}>
      {stepName && <p className="text-[11px] font-medium text-muted">On “{stepName}”</p>}
      <Comment comment={thread} />
      {thread.replies.length > 0 && (
        <ul className="space-y-2 border-l-2 border-border pl-2.5" aria-label="Replies">
          {thread.replies.map((r) => (
            <li key={r.id}>
              <Comment comment={r} />
            </li>
          ))}
        </ul>
      )}
      {resolved && (
        <p className="text-[11px] text-faint">
          Resolved by {thread.resolved_by} · {timeAgo(thread.resolved_at!)}
        </p>
      )}
      {error && (
        <p className="text-xs text-danger" role="alert">
          {error}
        </p>
      )}
      {canComment && (
        <div className="flex flex-wrap items-center gap-1.5">
          {!resolved && !replying && (
            <Button size="sm" variant="ghost" onClick={() => setReplying(true)}>
              Reply
            </Button>
          )}
          <Button
            size="sm"
            variant="ghost"
            onClick={async () => {
              setError(null);
              try {
                await resolve(thread.id, !resolved);
              } catch (err) {
                setError(message(err));
              }
            }}
          >
            {resolved ? <RotateCcw size={12} /> : <Check size={12} />} {resolved ? "Reopen" : "Resolve"}
          </Button>
        </div>
      )}
      {canComment && replying && !resolved && (
        <Composer
          label="Reply"
          placeholder="Write a reply"
          testId={`reply-${thread.id}`}
          onSend={async (body) => {
            await add(thread.step, body, thread.id);
            setReplying(false);
          }}
        />
      )}
    </li>
  );
}

/** Comments on steps, in the right-hand panel (docs/collaboration.md). */
export function CommentsPanel() {
  const threads = useComments((s) => s.threads);
  const error = useComments((s) => s.error);
  const add = useComments((s) => s.add);
  const selected = useUi((s) => s.selected);
  const steps = useFlow((s) => s.spec?.steps ?? []);
  const canComment = useCan("runner");
  const roleNote = useRoleNote("runner", "comment");
  const [showResolved, setShowResolved] = useState(false);
  const step = selected.length === 1 ? steps.find((s) => s.id === selected[0]) : undefined;
  const nameOf = (id: string) => {
    const found = steps.find((s) => s.id === id);
    return found ? found.name || found.id : `${id} (removed)`;
  };
  const shown = threads.filter((t) => (step ? t.step === step.id : true) && (showResolved || !t.resolved_at));
  const resolvedCount = threads.filter((t) => (step ? t.step === step.id : true) && t.resolved_at).length;
  return (
    <div className="space-y-3 p-3" data-testid="comments-panel">
      <div className="flex items-center justify-between gap-2">
        <h2 className="flex items-center gap-1.5 text-sm font-semibold">
          <MessageSquare size={14} aria-hidden="true" />
          {step ? `Comments on “${step.name || step.id}”` : "Comments on this flow"}
        </h2>
        {resolvedCount > 0 && (
          <label className="flex items-center gap-1 text-xs text-muted">
            <input type="checkbox" checked={showResolved} onChange={(e) => setShowResolved(e.target.checked)} />
            Show resolved ({resolvedCount})
          </label>
        )}
      </div>
      {error && (
        <p className="text-xs text-danger" role="alert">
          {error}
        </p>
      )}
      {!canComment && (
        <p className="text-xs text-muted" role="note" data-testid="comments-read-only">
          {roleNote}
        </p>
      )}
      {step && canComment && (
        <Composer label="Comment" placeholder={`Comment on “${step.name || step.id}”`} testId="new-comment" onSend={(body) => add(step.id, body)} />
      )}
      {!step && <p className="text-xs text-muted">Select a step to comment on it. Comments are kept with the flow, not in its file.</p>}
      {shown.length ? (
        <ul className="space-y-2" aria-label="Comment threads">
          {shown.map((t) => (
            <Thread key={t.id} thread={t} canComment={canComment} stepName={step ? undefined : nameOf(t.step)} />
          ))}
        </ul>
      ) : (
        <p className="text-xs text-faint">{step ? "No comments on this step yet." : "No open comments."}</p>
      )}
    </div>
  );
}
