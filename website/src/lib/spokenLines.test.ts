import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  _resetSpoken,
  noteAudible,
  noteReplyComplete,
  noteReplyStart,
  noteSpoken,
  noteVoiceCut,
  noteVoiceIdle,
  onReplyPlayed,
  playedSince,
  spokenLately,
  type ReplyPlayed,
} from './spokenLines'

describe('spokenLines', () => {
  afterEach(() => _resetSpoken())

  it('keeps the lines read aloud, newest last, trimmed', () => {
    noteSpoken('  First line. ')
    noteSpoken('Second line?')
    expect(spokenLately()).toEqual(['First line.', 'Second line?'])
  })

  it('ignores a blank line', () => {
    noteSpoken('Kept.')
    noteSpoken('   ')
    noteSpoken('')
    expect(spokenLately()).toEqual(['Kept.'])
  })

  it('keeps the last eight lines only', () => {
    for (let i = 1; i <= 10; i++) noteSpoken(`Line ${i}.`)
    expect(spokenLately()).toEqual(['Line 3.', 'Line 4.', 'Line 5.', 'Line 6.', 'Line 7.', 'Line 8.', 'Line 9.', 'Line 10.'])
  })
})

describe('spokenLines: what plays', () => {
  afterEach(() => _resetSpoken())

  it('keeps the line that plays however many lines are queued after it', () => {
    noteSpoken('Line 1.')
    noteAudible('Line 1.', 1_000)
    for (let i = 2; i <= 12; i++) noteSpoken(`Line ${i}.`)
    expect(playedSince(1_500)).toEqual(['Line 1.'])
    expect(spokenLately()).toEqual(['Line 5.', 'Line 6.', 'Line 7.', 'Line 8.', 'Line 9.', 'Line 10.', 'Line 11.', 'Line 12.'])
  })

  it('a line only queued has not played', () => {
    noteSpoken('I found two windows.')
    noteSpoken('Next, open Safari.')
    noteAudible('I found two windows.', 1_000)
    expect(playedSince(1_000)).toEqual(['I found two windows.'])
    expect(playedSince(1_000)).not.toContain('Next, open Safari.')
  })

  it('keeps a line that stopped from the time asked about on, and forgets it before', () => {
    for (let i = 1; i <= 9; i++) noteSpoken(`Line ${i}.`)
    noteAudible('Line 1.', 1_000)
    noteAudible(null, 2_000)
    expect(playedSince(2_000)).toEqual(['Line 1.'])
    expect(playedSince(2_001)).toEqual([])
  })

  it('the next line playing ends the one before it', () => {
    for (let i = 1; i <= 9; i++) noteSpoken(`Line ${i}.`)
    noteAudible('Line 1.', 1_000)
    noteAudible('Line 2.', 3_000)
    expect(playedSince(3_000)).toEqual(['Line 1.', 'Line 2.'])
    expect(playedSince(3_001)).toEqual(['Line 2.'])
  })

  it('the same line noted again while it plays is one stretch', () => {
    noteAudible('Only line.', 1_000)
    noteAudible('Only line.', 1_200)
    expect(playedSince(1_000)).toEqual(['Only line.'])
  })
})

describe('spokenLines: a reply that played to its end', () => {
  let heard: ReplyPlayed[]
  let off: () => void
  const listen = () => {
    heard = []
    off = onReplyPlayed(played => heard.push(played))
  }
  afterEach(() => {
    off()
    _resetSpoken()
  })

  it('is told once, with its last line and when it ended', () => {
    listen()
    noteSpoken('I found two files.')
    noteSpoken('Which one should I open?')
    noteReplyComplete()
    noteVoiceIdle(5_000)
    noteVoiceIdle(6_000)
    expect(heard).toEqual([{ last: 'Which one should I open?', at: 5_000 }])
  })

  it('a gap between its sentences is not its end', () => {
    listen()
    noteSpoken('Which one should I open?')
    noteVoiceIdle(1_000)
    expect(heard).toEqual([])
    noteSpoken('The first is older.')
    noteReplyComplete()
    noteVoiceIdle(2_000)
    expect(heard).toEqual([{ last: 'The first is older.', at: 2_000 }])
  })

  it('a reply that was stopped did not play to its end', () => {
    listen()
    noteSpoken('Which one should I open?')
    noteReplyComplete()
    noteVoiceCut()
    noteVoiceIdle(1_000)
    expect(heard).toEqual([])
  })

  it('a stop before its last line is handed to speech also counts', () => {
    listen()
    noteSpoken('I found two files.')
    noteVoiceCut()
    noteReplyComplete()
    noteVoiceIdle(1_000)
    expect(heard).toEqual([])
  })

  it('a reply cut early stays cut: the lines of it that play after do not make it whole', () => {
    listen()
    noteSpoken('I found two files.')
    noteVoiceCut()
    noteSpoken('Which should I open?')
    noteReplyComplete()
    noteVoiceIdle(3_000)
    expect(heard).toEqual([])
  })

  it('the next line after a whole reply starts a new reply', () => {
    listen()
    noteSpoken('Done.')
    noteReplyComplete()
    noteVoiceCut()
    noteSpoken('Fresh one?')
    noteReplyComplete()
    noteVoiceIdle(3_000)
    expect(heard).toEqual([{ last: 'Fresh one?', at: 3_000 }])
  })

  it('a new reply that starts after a cut one is whole of its own', () => {
    listen()
    noteSpoken('Stopped one?')
    noteVoiceCut()
    noteReplyStart()
    noteSpoken('Fresh one?')
    noteReplyComplete()
    noteVoiceIdle(3_000)
    expect(heard).toEqual([{ last: 'Fresh one?', at: 3_000 }])
  })

  it('an unsubscribed listener hears nothing', () => {
    const listener = vi.fn()
    const stop = onReplyPlayed(listener)
    stop()
    listen()
    noteSpoken('Done.')
    noteReplyComplete()
    noteVoiceIdle(1_000)
    expect(listener).not.toHaveBeenCalled()
    expect(heard).toHaveLength(1)
  })
})
