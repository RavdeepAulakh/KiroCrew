/**
 * What this window read aloud lately, newest last: each sentence handed to
 * speech synthesis (`useVoicePlayback`). The desktop agent's hands-free session
 * reads it to tell the reply's own sound from the person's words, and to know
 * whether a reply that played to its end asked a question. Kept in memory only.
 *
 * Two records, kept apart. The last `KEEP` lines handed to synthesis
 * (`noteSpoken`, `spokenLately`) say what the agent said last, played or still
 * queued. What played (`noteAudible`, `playedSince`) is what the voice read
 * aloud, with when each stretch started and stopped: the echo comparison reads
 * that alone, since only a line that played can come back through the
 * microphone, and a long reply hands many lines to synthesis ahead of the one
 * that plays. Every playback path notes it: the PCM player's oldest chunk not
 * yet ended, the audio element's, and the webview's speech once it starts.
 * Whether a reply was HEARD to its end
 * is a separate record, per reply rather than per stretch of audio, because a
 * reply plays as several stretches with gaps between them:
 *
 * - `noteReplyStart` starts a new reply: a new turn, a replay, a message read
 *   aloud;
 * - `noteSpoken` adds a line to the current reply, or starts a new reply once
 *   the current one is complete;
 * - `noteReplyComplete` says every line of the current reply has been handed to
 *   synthesis (the turn's tail, or a whole message read aloud);
 * - `noteVoiceCut` says playback was stopped (Stop, barge-in, a new turn, a
 *   failed synthesis), so the current reply did not play to its end, however
 *   much of it plays after: the cut holds until the next reply starts;
 * - `noteVoiceIdle` says nothing is playing, queued or still being synthesized.
 *   A complete reply that was not cut has then played to its end, once, and
 *   the listeners of `onReplyPlayed` hear its last line and when it ended.
 */

/** How many lines are kept. */
const KEEP = 8

let lines: readonly string[] = []

/** What the voice read aloud, oldest first, with when it started and stopped
 *  (`until` null: it plays now). */
interface Audible {
  text: string
  from: number
  until: number | null
}

/** How many stretches of what played are kept. */
const KEEP_AUDIBLE = 8

let audible: readonly Audible[] = []

interface Reply {
  last: string
  complete: boolean
  cut: boolean
  played: boolean
}

let current: Reply | null = null

/** A reply that played to its end: its last line, and when it ended. */
export interface ReplyPlayed {
  last: string
  at: number
}

const listeners = new Set<(played: ReplyPlayed) => void>()

/** A new reply starts: the next line is its first. */
export function noteReplyStart(): void {
  current = null
}

/** Note *text* as handed to speech now. */
export function noteSpoken(text: string): void {
  const line = text.trim()
  if (!line) return
  lines = [...lines.slice(1 - KEEP), line]
  if (!current || current.complete) current = { last: line, complete: false, cut: false, played: false }
  else current.last = line
}

/** *text* is what the voice reads aloud from *at* on (one synthesis request: a
 *  sentence, or several sent together), or nothing reads aloud (null). */
export function noteAudible(text: string | null, at: number = Date.now()): void {
  const line = text?.trim() ?? ''
  const last = audible.at(-1)
  if (last && last.until === null) {
    if (last.text === line) return
    audible = [...audible.slice(0, -1), { ...last, until: at }]
  }
  if (line) audible = [...audible.slice(1 - KEEP_AUDIBLE), { text: line, from: at, until: null }]
}

/** Every line of the current reply has been handed to speech. */
export function noteReplyComplete(): void {
  if (current) current.complete = true
}

/** Playback stopped before the current reply played to its end. */
export function noteVoiceCut(): void {
  if (current) current.cut = true
}

/** Nothing plays, waits in a queue or is being synthesized, at *at*. */
export function noteVoiceIdle(at: number = Date.now()): void {
  const reply = current
  if (!reply || !reply.complete || reply.cut || reply.played) return
  reply.played = true
  const played = { last: reply.last, at }
  for (const listener of [...listeners]) listener(played)
}

/** Hear each reply that plays to its end; returns the unsubscribe. */
export function onReplyPlayed(listener: (played: ReplyPlayed) => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

/** The last `KEEP` lines handed to speech, played or still queued, newest last. */
export function spokenLately(): readonly string[] {
  return lines
}

/** What the voice read aloud at any moment from *since* on (by default, what
 *  plays now), oldest first. A line only queued is not in it. */
export function playedSince(since: number = Date.now()): readonly string[] {
  return audible.filter(a => a.until === null || a.until >= since).map(a => a.text)
}

/** Forget every line, reply and stretch that played: for tests. */
export function _resetSpoken(): void {
  lines = []
  audible = []
  current = null
}
