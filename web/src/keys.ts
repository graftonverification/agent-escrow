// What a key press on the review page means.  It stands apart from the page so that it can be
// tested: a wrong answer here approves a call that nobody meant to approve.

export interface KeyPress {
  key: string
  ctrlKey: boolean
  metaKey: boolean
  altKey: boolean
  repeat: boolean
  target: unknown
}

// A call that waits for a decision.
export interface Waiting {
  id: string
  blocked?: boolean   // it can be rejected, not approved
}

// For the Approve button and the key alike.  Without `shown` the page does not know what would be
// sent (the proxy is older than the page); with a problem it cannot be relied on; and nobody
// approves a call that was sent under their own name.
export function canApprove(call: { problem?: string | null; own_call?: boolean; shown?: unknown }): boolean {
  return !call.problem && !call.own_call && Boolean(call.shown)
}

export type Command =
  | { kind: 'approve' | 'reject' | 'select'; id: string }
  | { kind: 'cancel' }

const TYPING = ['INPUT', 'TEXTAREA', 'SELECT']

function isTyping(target: unknown): boolean {
  const element = target as { tagName?: string; isContentEditable?: boolean } | null
  return TYPING.includes(element?.tagName ?? '') || element?.isContentEditable === true
}

// The selected call, or null once it is not waiting any more.  A selection is a call, never a
// place in the list: the next call would move into that place, and J would approve it.
export function stillSelected(selected: string | null, waiting: Waiting[]): string | null {
  return waiting.some(call => call.id === selected) ? selected : null
}

export function commandFor(press: KeyPress, waiting: Waiting[], selected: string | null): Command | null {
  // Ctrl+J, Cmd+K and the like belong to the browser.
  if (isTyping(press.target) || press.ctrlKey || press.metaKey || press.altKey) return null
  if (press.key === 'Escape') return { kind: 'cancel' }

  const id = stillSelected(selected, waiting)
  if (press.key === 'ArrowDown' || press.key === 'ArrowUp') {
    if (waiting.length === 0) return null
    const down = press.key === 'ArrowDown'
    if (id === null) return { kind: 'select', id: waiting[down ? 0 : waiting.length - 1].id }
    const next = waiting.findIndex(call => call.id === id) + (down ? 1 : -1)
    return { kind: 'select', id: waiting[Math.max(0, Math.min(next, waiting.length - 1))].id }
  }

  const letter = press.key.toLowerCase()
  if (letter !== 'j' && letter !== 'k') return null
  // A key that is held down repeats, and would decide one call after another.
  if (press.repeat || id === null) return null
  if (letter === 'k') return { kind: 'reject', id }
  return waiting.some(call => call.id === id && call.blocked) ? null : { kind: 'approve', id }
}
