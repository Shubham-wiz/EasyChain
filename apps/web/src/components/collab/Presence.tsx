import { ViewportPortal } from "@xyflow/react";
import { Info, MessageSquare, WifiOff, X } from "lucide-react";
import { useMemo } from "react";
import { useShallow } from "zustand/react/shallow";
import { cn } from "../../lib/utils";
import { openThreadsByStep, useComments } from "../../state/comments";
import { useLive, type Presence } from "../../state/live";
import { useUi } from "../../state/ui";
import { Tooltip } from "../ui";

/** Everyone else in the flow, one per person (someone with two tabs open shows once). */
function usePeople(): Presence[] {
  const people = useLive((s) => s.people);
  return useMemo(() => {
    const seen = new Map<string, Presence>();
    for (const p of Object.values(people)) {
      const key = p.person.id ?? p.s;
      if (!seen.has(key)) seen.set(key, p);
    }
    return [...seen.values()].sort((a, b) => a.person.name.localeCompare(b.person.name));
  }, [people]);
}

function Avatar({ name, initials, colour, size = 24 }: { name: string; initials: string; colour: string; size?: number }) {
  return (
    <span
      className="flex shrink-0 items-center justify-center rounded-full text-[10px] font-semibold text-white ring-2 ring-surface"
      style={{ background: colour, width: size, height: size }}
      aria-hidden="true"
      title={name}
    >
      {initials}
    </span>
  );
}

/** Who else is in the flow, in the top bar. */
export function PeopleHere() {
  const people = usePeople();
  const status = useLive((s) => s.status);
  if (status === "offline") {
    return (
      <Tooltip content="The connection to the server dropped. Your changes are kept here and sent when it's back.">
        <span className="flex items-center gap-1 text-xs text-warn" role="status" data-testid="live-offline">
          <WifiOff size={13} /> Offline
        </span>
      </Tooltip>
    );
  }
  if (!people.length) return null;
  const shown = people.slice(0, 5);
  const names = people.map((p) => p.person.name);
  const label = `Also in this flow: ${names.join(", ")}`;
  return (
    <div className="flex items-center" role="group" aria-label="People in this flow" data-testid="people-here">
      <span className="sr-only">{label}</span>
      <Tooltip content={label}>
        <span className="flex -space-x-1.5">
          {shown.map((p) => (
            <span key={p.s} data-testid="person-here" data-name={p.person.name}>
              <Avatar name={p.person.name} initials={p.person.initials} colour={p.person.colour} />
            </span>
          ))}
          {people.length > shown.length && (
            <span className="flex h-6 w-6 items-center justify-center rounded-full bg-surface-2 text-[10px] font-semibold text-muted ring-2 ring-surface" aria-hidden="true">
              +{people.length - shown.length}
            </span>
          )}
        </span>
      </Tooltip>
    </div>
  );
}

/** Others' pointers on the canvas (inside React Flow, so they pan and zoom with it). */
export function RemotePointers() {
  const pointers = useLive(
    useShallow((s) =>
      Object.values(s.people)
        .filter((p) => p.pointer)
        .map((p) => `${p.s}|${p.pointer!.x}|${p.pointer!.y}`),
    ),
  );
  const people = useLive((s) => s.people);
  return (
    <ViewportPortal>
      {pointers.map((key) => {
        const p = people[key.split("|")[0]];
        if (!p?.pointer) return null;
        return (
          <div
            key={p.s}
            className="pointer-events-none absolute top-0 left-0 z-50 transition-transform duration-75 ease-linear"
            style={{ transform: `translate(${p.pointer.x}px, ${p.pointer.y}px)` }}
            aria-hidden="true"
            data-testid="remote-pointer"
            data-name={p.person.name}
          >
            <svg width="16" height="16" viewBox="0 0 16 16" className="drop-shadow">
              <path d="M1 1 L1 13 L4.5 9.5 L7 15 L9 14 L6.5 8.5 L11.5 8.5 Z" fill={p.person.colour} stroke="white" strokeWidth="1" />
            </svg>
            <span className="ml-3 rounded px-1 py-0.5 text-[10px] font-medium whitespace-nowrap text-white" style={{ background: p.person.colour }}>
              {p.person.name}
            </span>
          </div>
        );
      })}
    </ViewportPortal>
  );
}

/** Who else has this step selected: a coloured outline and their name. */
export function PeopleOnStep({ id }: { id: string }) {
  const here = useLive(
    useShallow((s) =>
      Object.values(s.people)
        .filter((p) => p.selected.includes(id))
        .map((p) => `${p.person.colour}|${p.person.name}`),
    ),
  );
  if (!here.length) return null;
  const [colour, name] = here[0].split("|");
  const names = here.map((h) => h.split("|")[1]);
  return (
    <>
      <span className="pointer-events-none absolute -inset-[5px] rounded-[15px] border-2" style={{ borderColor: colour }} aria-hidden="true" />
      <span
        className="pointer-events-none absolute -top-[18px] right-2 rounded px-1.5 text-[10px] leading-4 font-medium whitespace-nowrap text-white"
        style={{ background: colour }}
        data-testid={`presence-${id}`}
      >
        {names.length > 1 ? `${name} +${names.length - 1}` : name}
        <span className="sr-only"> {names.length > 1 ? "have" : "has"} this step selected</span>
      </span>
    </>
  );
}

/** Open comment threads on a step: a small badge that opens them. */
export function CommentBadge({ id }: { id: string }) {
  const count = useComments((s) => openThreadsByStep(s.threads)[id] ?? 0);
  if (!count) return null;
  return (
    <button
      type="button"
      className="nodrag absolute -right-2 -bottom-2 flex items-center gap-0.5 rounded-full border border-border bg-surface px-1.5 text-[10px] leading-4 font-semibold text-muted shadow-sm hover:text-text"
      onClick={(e) => {
        e.stopPropagation();
        useUi.getState().select([id]);
        useUi.getState().setRightTab("comments");
      }}
      aria-label={`${count} open comment${count === 1 ? "" : "s"} on this step`}
      data-testid={`comment-count-${id}`}
    >
      <MessageSquare size={10} aria-hidden="true" />
      {count}
    </button>
  );
}

/** What the person should know about editing together: the file changed on disk, live
 * editing isn't available, the flow can't be saved as it is. */
export function LiveNotice() {
  const notice = useLive((s) => s.notice);
  const problem = useLive((s) => s.problem);
  const dismiss = useLive((s) => s.dismissNotice);
  if (!notice && !problem) return null;
  return (
    <div className="border-b border-border bg-surface-2 px-4 py-1.5 text-xs" role="status" data-testid="live-notice">
      {problem && (
        <p className="text-danger" data-testid="live-problem">
          {problem.message}
        </p>
      )}
      {notice && (
        <p className={cn("flex items-start gap-2 text-muted", problem && "mt-1")}>
          <Info size={13} className="mt-0.5 shrink-0" aria-hidden="true" />
          <span className="flex-1">{notice}</span>
          <button type="button" className="shrink-0 rounded p-0.5 hover:bg-surface hover:text-text" onClick={dismiss} aria-label="Dismiss">
            <X size={12} />
          </button>
        </p>
      )}
    </div>
  );
}
