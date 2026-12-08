import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import { MessageSquare, Mic, MicOff, Send, Trash2, UserPlus, Volume2, X } from 'lucide-react'
import { api, type CameraStatus, type ConvoMessage, type Status } from '../api'
import { cx } from '../lib/cx'
import { timeAgo } from '../lib/format'
import { useStatus } from '../lib/status'
import { errorMessage, useToast } from '../lib/toast'
import { usePoll } from '../lib/usePoll'
import { Badge, Button, Card } from './ui'

interface SpeechRecognitionLike {
  lang: string
  interimResults: boolean
  maxAlternatives: number
  onresult: ((ev: { results: ArrayLike<ArrayLike<{ transcript: string }>> }) => void) | null
  onerror: ((ev: { error: string }) => void) | null
  onend: (() => void) | null
  start: () => void
  stop: () => void
}

function getSpeechRecognition(): (new () => SpeechRecognitionLike) | null {
  const w = window as unknown as {
    SpeechRecognition?: new () => SpeechRecognitionLike
    webkitSpeechRecognition?: new () => SpeechRecognitionLike
  }
  return w.SpeechRecognition ?? w.webkitSpeechRecognition ?? null
}

const QUICK_PROMPTS = [
  'Any intruders today?',
  'Who is on camera?',
  'Who is enrolled?',
  'System status',
]

function VisitorBanner({ camera, onDone }: { camera: CameraStatus; onDone: () => void }) {
  const notify = useToast()
  const [name, setName] = useState('')
  const [busy, setBusy] = useState<'enroll' | 'dismiss' | null>(null)
  const v = camera.visitor
  if (!v?.active || v.status !== 'asking') return null

  const enroll = async (e: FormEvent) => {
    e.preventDefault()
    if (!name.trim()) return
    setBusy('enroll')
    try {
      const saved = await api.enrollVisitor(camera.id, name.trim())
      notify(saved.warning ?? `Enrolled ${saved.name}'s face`, saved.warning ? 'info' : 'success')
      setName('')
      onDone()
    } catch (err) {
      notify(errorMessage(err), 'error')
    } finally {
      setBusy(null)
    }
  }

  const dismiss = async () => {
    setBusy('dismiss')
    try {
      await api.dismissVisitor(camera.id)
      onDone()
    } catch (err) {
      notify(errorMessage(err), 'error')
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="mb-4 rounded-lg border border-blue-500/40 bg-blue-950/30 p-3">
      <div className="flex items-start gap-3">
        {v.face_thumbnail ? (
          <img src={v.face_thumbnail} alt="Visitor" className="h-14 w-14 shrink-0 rounded-md border border-zinc-700 object-cover" />
        ) : (
          <div className="flex h-14 w-14 shrink-0 items-center justify-center rounded-md border border-zinc-700 bg-zinc-900 text-blue-400">
            <UserPlus className="h-6 w-6" />
          </div>
        )}
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-semibold text-blue-200">
              Visitor with {v.hosts.length ? v.hosts.join(', ') : 'known insider'}
            </span>
            <Badge className={v.face_ready ? 'bg-emerald-500/15 text-emerald-300 ring-emerald-500/30' : 'bg-amber-500/15 text-amber-300 ring-amber-500/30'}>
              {v.face_ready ? 'Face captured' : 'Waiting for clear face'}
            </Badge>
          </div>
          {v.prompt && <p className="mt-1 text-xs text-zinc-300">“{v.prompt}”</p>}
          <form onSubmit={enroll} className="mt-2.5 flex flex-wrap gap-2">
            <input
              className="input h-8 min-w-[160px] flex-1 py-1 text-xs"
              maxLength={64}
              placeholder="Visitor's name (e.g. Zayan)"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
            <Button size="sm" type="submit" variant="primary" icon={<UserPlus className="h-3.5 w-3.5" />} loading={busy === 'enroll'} disabled={!name.trim()}>
              Enroll face
            </Button>
            <Button size="sm" type="button" variant="ghost" icon={<X className="h-3.5 w-3.5" />} loading={busy === 'dismiss'} onClick={dismiss}>
              Skip
            </Button>
          </form>
        </div>
      </div>
    </div>
  )
}

function Bubble({ msg, serverTime }: { msg: ConvoMessage; serverTime: number }) {
  const isUser = msg.role === 'user'
  return (
    <div className={cx('flex flex-col gap-0.5', isUser ? 'items-end' : 'items-start')}>
      <div className="flex items-center gap-1.5 text-[11px] text-zinc-500">
        <span className={cx('font-medium', isUser ? 'text-zinc-300' : 'text-blue-400')}>
          {msg.speaker || (isUser ? 'You' : 'Guardian')}
        </span>
        {isUser && msg.speaker_status === 'known' && (
          <span className="rounded bg-emerald-500/15 px-1 text-[10px] text-emerald-300">recognised</span>
        )}
        <span>{timeAgo(msg.timestamp, serverTime)}</span>
      </div>
      <div
        className={cx(
          'max-w-[85%] rounded-lg px-3 py-2 text-sm',
          isUser ? 'bg-blue-600/25 text-zinc-100 ring-1 ring-blue-500/30' : 'bg-zinc-950/80 text-zinc-200 ring-1 ring-zinc-800',
        )}
      >
        {msg.text}
      </div>
    </div>
  )
}

export default function ConvoPanel({ camera, status }: { camera: CameraStatus; status: Status }) {
  const notify = useToast()
  const { refresh: refreshStatus } = useStatus()
  const { data, refresh } = usePoll(useCallback(() => api.convo(camera.id), [camera.id]), 2000)
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const [listening, setListening] = useState(false)
  const [transcribing, setTranscribing] = useState(false)
  const [micLevel, setMicLevel] = useState(0)
  const [speakAloud, setSpeakAloud] = useState(true)
  const [browserVoice, setBrowserVoice] = useState(false)
  const [autoListen, setAutoListen] = useState(false)

  const listRef = useRef<HTMLDivElement>(null)
  const recorderRef = useRef<MediaRecorder | null>(null)
  const streamRef = useRef<MediaStream | null>(null)
  const audioCtxRef = useRef<AudioContext | null>(null)
  const vadTimerRef = useRef<number | null>(null)
  const chunksRef = useRef<Blob[]>([])
  const speechRef = useRef<SpeechRecognitionLike | null>(null)
  const lastPromptIdRef = useRef<number>(0)

  const messages = useMemo(() => data?.messages ?? [], [data?.messages])
  useEffect(() => {
    const el = listRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [messages.length, transcribing, sending])

  const cleanupMic = useCallback(() => {
    if (vadTimerRef.current !== null) {
      window.clearInterval(vadTimerRef.current)
      vadTimerRef.current = null
    }
    if (audioCtxRef.current) {
      void audioCtxRef.current.close().catch(() => {})
      audioCtxRef.current = null
    }
    streamRef.current?.getTracks().forEach((t) => t.stop())
    streamRef.current = null
    setMicLevel(0)
  }, [])

  useEffect(() => {
    return () => {
      try {
        recorderRef.current?.stop()
      } catch {
        // ignore
      }
      try {
        speechRef.current?.stop()
      } catch {
        // ignore
      }
      cleanupMic()
    }
  }, [cleanupMic])

  const speakInBrowser = (line: string) => {
    if (!browserVoice || typeof window === 'undefined' || !('speechSynthesis' in window)) return
    window.speechSynthesis.cancel()
    window.speechSynthesis.speak(new SpeechSynthesisUtterance(line))
  }

  const sendMessage = async (msgText: string) => {
    const trimmed = msgText.trim()
    if (!trimmed || sending) return
    setSending(true)
    try {
      const res = await api.sendConvoMessage(trimmed, camera.id, speakAloud)
      setText('')
      speakInBrowser(res.reply.text)
      await Promise.all([refresh(), refreshStatus()])
    } catch (err) {
      notify(errorMessage(err), 'error')
    } finally {
      setSending(false)
    }
  }

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    await sendMessage(text)
  }

  const clearChat = async () => {
    try {
      await api.clearConvo(camera.id)
      await refresh()
    } catch (err) {
      notify(errorMessage(err), 'error')
    }
  }

  const stopRecording = useCallback(() => {
    if (speechRef.current) {
      try {
        speechRef.current.stop()
      } catch {
        // ignore
      }
      speechRef.current = null
      setListening(false)
      return
    }
    const rec = recorderRef.current
    if (rec && rec.state !== 'inactive') {
      rec.stop()
    }
    setListening(false)
  }, [])

  const startVoice = useCallback(async () => {
    if (listening) {
      stopRecording()
      return
    }
    const serverSttOk = status.stt?.available !== false
    const SpeechRec = getSpeechRecognition()

    if (!serverSttOk && SpeechRec) {
      const rec = new SpeechRec()
      rec.lang = 'en-US'
      rec.interimResults = false
      rec.maxAlternatives = 1
      rec.onresult = (ev) => {
        const transcript = ev.results?.[0]?.[0]?.transcript?.trim()
        if (transcript) {
          void sendMessage(transcript)
        }
      }
      rec.onerror = (ev) => {
        notify(`Voice input error: ${ev.error}`, 'error')
        setListening(false)
      }
      rec.onend = () => {
        setListening(false)
        speechRef.current = null
      }
      speechRef.current = rec
      setListening(true)
      rec.start()
      return
    }

    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
      if (SpeechRec) {
        const rec = new SpeechRec()
        rec.onresult = (ev) => {
          const transcript = ev.results?.[0]?.[0]?.transcript?.trim()
          if (transcript) void sendMessage(transcript)
        }
        rec.onend = () => setListening(false)
        speechRef.current = rec
        setListening(true)
        rec.start()
        return
      }
      notify('Microphone recording is not supported in this browser (HTTPS or localhost required)', 'error')
      return
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      })
      streamRef.current = stream
      chunksRef.current = []
      const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus']
      const mime = candidates.find((m) => typeof MediaRecorder.isTypeSupported === 'function' && MediaRecorder.isTypeSupported(m)) ?? ''
      const rec = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream)

      // Voice Activity Detection: auto-stop ~1.3s after user stops speaking
      const Ctx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
      if (Ctx) {
        const ctx = new Ctx()
        audioCtxRef.current = ctx
        const src = ctx.createMediaStreamSource(stream)
        const analyser = ctx.createAnalyser()
        analyser.fftSize = 512
        src.connect(analyser)
        const buf = new Uint8Array(analyser.fftSize)
        const startedAt = Date.now()
        let heardSpeech = false
        let lastLoudAt = startedAt

        vadTimerRef.current = window.setInterval(() => {
          analyser.getByteTimeDomainData(buf)
          let sum = 0
          for (let i = 0; i < buf.length; i++) {
            const v = (buf[i] - 128) / 128
            sum += v * v
          }
          const rms = Math.sqrt(sum / buf.length)
          setMicLevel(Math.min(100, Math.round(rms * 450)))
          const now = Date.now()
          if (rms > 0.015) {
            heardSpeech = true
            lastLoudAt = now
          } else if (heardSpeech && now - lastLoudAt > 1300 && now - startedAt > 1200) {
            stopRecording()
          } else if (!heardSpeech && now - startedAt > 8000) {
            stopRecording()
          }
        }, 80)
      }

      rec.ondataavailable = (ev) => {
        if (ev.data.size > 0) chunksRef.current.push(ev.data)
      }
      rec.onstop = async () => {
        cleanupMic()
        recorderRef.current = null
        const mimeType = chunksRef.current[0]?.type || rec.mimeType || mime || 'audio/webm'
        const blob = new Blob(chunksRef.current, { type: mimeType })
        if (blob.size < 400) return
        setTranscribing(true)
        try {
          const low = mimeType.toLowerCase()
          const ext = low.includes('mp4') || low.includes('aac') || low.includes('m4a')
            ? 'speech.mp4'
            : low.includes('ogg')
              ? 'speech.ogg'
              : low.includes('wav')
                ? 'speech.wav'
                : 'speech.webm'
          const res = await api.transcribeAudio(blob, camera.id, true, speakAloud, ext)
          if (!res.text) {
            notify('Could not hear clear speech. Try speaking closer to the mic.', 'info')
          } else {
            if (res.convo?.reply.text) speakInBrowser(res.convo.reply.text)
            await Promise.all([refresh(), refreshStatus()])
          }
        } catch (err) {
          notify(errorMessage(err), 'error')
        } finally {
          setTranscribing(false)
        }
      }
      recorderRef.current = rec
      setListening(true)
      // Start without a timeslice so Safari (audio/mp4) writes a complete container header/moov atom.
      rec.start()
    } catch (err) {
      cleanupMic()
      notify(`Could not access microphone: ${errorMessage(err)}`, 'error')
      setListening(false)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [listening, stopRecording, cleanupMic, status.stt?.available, camera.id, speakAloud])

  // Optional auto-listen when Guardian asks a visitor question
  useEffect(() => {
    if (!autoListen || listening || transcribing || sending) return
    const latest = messages[messages.length - 1]
    if (!latest || latest.id <= lastPromptIdRef.current) return
    if (latest.role === 'assistant' && ['visitor_prompt', 'visitor_ask_name', 'visitor_confirm'].includes(latest.action ?? '')) {
      lastPromptIdRef.current = latest.id
      const timer = window.setTimeout(() => {
        void startVoice()
      }, 1500)
      return () => window.clearTimeout(timer)
    }
  }, [autoListen, messages, listening, transcribing, sending, startVoice])

  return (
    <Card
      title={`Guardian Assistant · ${camera.name}`}
      actions={
        <div className="flex flex-wrap items-center gap-3">
          {status.stt?.mic_listening && (
            <Badge className="bg-emerald-500/15 text-emerald-300 ring-emerald-500/30">Host mic active</Badge>
          )}
          <label className="flex items-center gap-1.5 text-xs text-zinc-400" title="Automatically open mic after Guardian asks about a visitor">
            <input type="checkbox" checked={autoListen} onChange={(e) => setAutoListen(e.target.checked)} className="accent-blue-500" />
            Auto-listen
          </label>
          <label className="flex items-center gap-1.5 text-xs text-zinc-400" title="Play replies on the camera / server speaker">
            <input type="checkbox" checked={speakAloud} onChange={(e) => setSpeakAloud(e.target.checked)} className="accent-blue-500" />
            Speaker
          </label>
          <label className="flex items-center gap-1.5 text-xs text-zinc-400" title="Also speak replies in this browser tab">
            <input type="checkbox" checked={browserVoice} onChange={(e) => setBrowserVoice(e.target.checked)} className="accent-blue-500" />
            <Volume2 className="h-3.5 w-3.5" />
          </label>
          {messages.length > 0 && (
            <Button size="sm" variant="ghost" icon={<Trash2 className="h-3.5 w-3.5" />} onClick={clearChat} title="Clear conversation" />
          )}
        </div>
      }
    >
      <VisitorBanner
        camera={camera}
        onDone={() => {
          void refresh()
          void refreshStatus()
        }}
      />

      <div
        ref={listRef}
        className="max-h-64 min-h-[7rem] space-y-3 overflow-y-auto rounded-md border border-zinc-800/80 bg-zinc-900/50 p-3"
      >
        {messages.length === 0 && !transcribing && !sending ? (
          <div className="flex h-20 flex-col items-center justify-center gap-1 text-center text-xs text-zinc-500">
            <MessageSquare className="h-4 w-4 text-zinc-600" />
            <span>Click Voice and speak (auto-sends when you pause), or ask a security question below.</span>
          </div>
        ) : (
          <>
            {messages.map((m) => <Bubble key={m.id} msg={m} serverTime={status.server_time} />)}
            {(transcribing || sending) && (
              <div className="text-xs italic text-zinc-400">
                {transcribing ? 'Transcribing speech…' : 'Guardian is thinking…'}
              </div>
            )}
          </>
        )}
      </div>

      <div className="mt-2.5 flex flex-wrap gap-1.5">
        {QUICK_PROMPTS.map((q) => (
          <button
            key={q}
            type="button"
            disabled={sending || transcribing}
            onClick={() => void sendMessage(q)}
            className="rounded-full border border-zinc-800 bg-zinc-900 px-2.5 py-1 text-xs text-zinc-300 transition-colors hover:border-zinc-700 hover:bg-zinc-800 hover:text-white disabled:opacity-50"
          >
            {q}
          </button>
        ))}
      </div>

      <form onSubmit={submit} className="mt-3 flex items-center gap-2">
        <Button
          type="button"
          variant={listening ? 'danger' : 'secondary'}
          icon={listening ? <MicOff className="h-4 w-4 animate-pulse" /> : <Mic className="h-4 w-4" />}
          loading={transcribing}
          disabled={sending}
          onClick={() => void startVoice()}
          title={listening ? 'Stop and send now' : 'Speak with microphone (auto-sends after pause)'}
        >
          {listening ? 'Stop' : transcribing ? 'Hearing…' : 'Voice'}
        </Button>
        {listening && (
          <div className="h-2 w-12 overflow-hidden rounded-full bg-zinc-800" title="Mic level">
            <div className="h-full bg-emerald-400 transition-all duration-75" style={{ width: `${Math.max(8, micLevel)}%` }} />
          </div>
        )}
        <input
          className="input flex-1"
          maxLength={500}
          placeholder={listening ? 'Listening… pause when finished' : 'Ask a security question or reply about a visitor…'}
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        <Button type="submit" variant="primary" icon={<Send className="h-4 w-4" />} loading={sending} disabled={!text.trim() || transcribing}>
          Send
        </Button>
      </form>
    </Card>
  )
}
