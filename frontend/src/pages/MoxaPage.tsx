import { useCallback, useEffect, useRef, useState } from 'react';
import type React from 'react';
import { useNavigate } from 'react-router';
import { History, Mic, MicOff, Send, Settings2, Square, Trash2, X } from 'lucide-react';
import { authHeaders, synthesizeSpeech, transcribeAudio } from '../lib/api';
import { drawSphere, fire, makeMesh } from '../lib/neuralSphere';
import { NeuralOrb } from '../lib/neuralOrb';
import { MoxaTour, VOICE } from '../components/MoxaTour';
import { OrbParams, demoFrame, resolveOrbState, splitStatusFrames, type Effort, type OrbEvent, type OrbState } from '../lib/orbStates';

/**
 * Ultron voice mode — a holographic HUD around a reactive core.
 * Loop: listen (browser VAD) -> transcribe -> stream reply (OmniRoute cloud
 * combo, local model as backup) -> speak sentence by sentence -> listen.
 * Rings are SVG rotated by CSS (GPU, crisp at any DPI); the core is the v3
 * neural orb (WebGL, lib/neuralOrb.ts), with the classic canvas web as fallback.
 */

const REPO = 'github.com/bikash-20/moxa-online-vs-local-voice-assistant';

type Phase = 'idle' | 'listening' | 'thinking' | 'speaking';
type Look = 'orb' | 'humanoid';
type Line = { role: 'user' | 'ultron' | 'system'; text: string; meta?: string };

const ACCENTS = {
  chocolate: { label: 'Dark Chocolate', c: '#dda168' },
  truffle: { label: 'Cocoa Truffle', c: '#c88654' },
  hazelnut: { label: 'Toasted Hazelnut', c: '#e8b67b' },
  espresso: { label: 'Espresso Gold', c: '#f0be6e' },
  cocoaRose: { label: 'Cocoa Rose', c: '#de9686' },
  matcha: { label: 'Matcha Cocoa', c: '#8fd1a6' },
  slate: { label: 'Warm Slate', c: '#8ebde0' },
} as const;
type Accent = keyof typeof ACCENTS;

// Strictly male voices across every backend (no female voices accepted in Moxa).
const EDGE_MALE_VOICES = [
  ['en-US-BrianMultilingualNeural', 'Brian — Calm deep natural male (Recommended)'],
  ['en-US-AndrewMultilingualNeural', 'Andrew — Expressive natural male'],
  ['en-US-ChristopherNeural', 'Christopher — Classic studio male'],
  ['en-GB-RyanNeural', 'Ryan UK — British natural male'],
  ['en-GB-ThomasNeural', 'Thomas UK — Crisp British male'],
  ['hi-IN-MadhurNeural', 'Madhur — Natural Hindi male'],
] as const;

const ELEVENLABS_MALE_VOICES = [
  ['George', 'George — Warm British male (ElevenLabs)'],
  ['Brian', 'Brian — Deep smooth American male (ElevenLabs)'],
  ['Adam', 'Adam — Rich studio male (ElevenLabs)'],
  ['Daniel', 'Daniel — Authoritative British male (ElevenLabs)'],
  ['Chris', 'Chris — Natural conversational male (ElevenLabs)'],
  ['Callum', 'Callum — Warm deep male (ElevenLabs)'],
] as const;

const MLX_MALE_VOICES = [
  ['Ryan', 'Ryan — Deep natural male (Apple Silicon MLX)'],
  ['Aiden', 'Aiden — Warm American male (Apple Silicon MLX)'],
  ['Dylan', 'Dylan — Smooth male (Apple Silicon MLX)'],
  ['Eric', 'Eric — Clear male (Apple Silicon MLX)'],
] as const;

const KOKORO_VOICES = [
  ['bm_daniel', 'Daniel — British male (Kokoro CPU)'],
  ['am_michael', 'Michael — American male (Kokoro CPU)'],
  ['bm_george', 'George — British male (Kokoro CPU)'],
  ['bm_lewis', 'Lewis — British male (Kokoro CPU)'],
  ['bm_fable', 'Fable — British male (Kokoro CPU)'],
  ['am_adam', 'Adam — American male (Kokoro CPU)'],
  ['am_fenrir', 'Fenrir — Deep male (Kokoro CPU)'],
] as const;

const FEMALE_VOICE_NAME = /\b(samantha|victoria|karen|moira|tessa|veena|siri.*female|zira|jenny|aria|emma|sonia|libby|hazel|susan|heera|kalpana|catherine|martha|kathy|princess|vicki|allison|ava|nicky|fiona|kate|serena|vivian|bella|nicole|sarah|sky|heart|isabella|nova|shimmer)\b/i;

type Settings = {
  accent: Accent;
  ears: 'browser' | 'whisper';
  lang: 'en-IN' | 'en-GB' | 'en-US' | 'hi-IN';
  engine: 'moxa-auto' | 'elevenlabs' | 'edge' | 'moxa-local' | 'kokoro' | 'browser';
  onlineVoice: string; // Clean zero-FX Edge male voice
  elevenLabsVoice: string; // ElevenLabs male voice (requires ELEVENLABS_API_KEY)
  localVoice: string; // Apple Silicon MLX male voice
  browserVoice: string; // '' = best male voice available
  kokoroVoice: string;
  rate: number;
  model: 'ultron-free' | 'local';
  replyStyle: 'short' | 'detailed';
  callMe: string;
  creator: string;
  wakeWord: boolean;
  sensitivity: number;
  pauseMs: number;
  bargeIn: boolean;
  orb: 'neural' | 'classic';
};

const DEFAULTS: Settings = {
  accent: 'chocolate',
  ears: 'browser',
  lang: 'en-US',
  engine: 'moxa-auto',
  onlineVoice: 'en-US-BrianMultilingualNeural',
  elevenLabsVoice: 'George',
  localVoice: 'Ryan',
  browserVoice: '',
  kokoroVoice: 'bm_daniel',
  rate: 1.0,
  model: 'ultron-free',
  replyStyle: 'short',
  callMe: '',
  creator: 'Bikash Talukder',
  wakeWord: false,
  sensitivity: 3,
  pauseMs: 1600,
  bargeIn: true,
  orb: 'neural',
};

const LOCAL_MODEL_KEY = 'local';
const ONSET_MS = 120;
const MAX_UTTERANCE_MS = 20000;
const IDLE_RECORDER_RESET_MS = 12000;
const HISTORY_LIMIT = 12;
const FOLLOW_UP_MS = 30000; // wake word needed again after 30 s of quiet
// Saying just one of these while Moxa talks stops it, with no reply.
const LEARN_VOICE = /\b(learn|train on|record|set up|remember) my voice\b/i;
const CLEAR_HISTORY_CMD = /^\s*(?:(?:hey|ok|okay)\s+)?(?:(?:moxa|moksha)\s+)?(?:please\s+|can you\s+|could you\s+)?(?:(?:clear|delete|reset|wipe|erase)\s+(?:my\s+|the\s+)?(?:chat|conversation|transcript|context|message)?\s*history|(?:clear|delete|reset|wipe)\s+(?:my\s+|the\s+)?(?:chat|conversation|transcript|context)|(?:start\s+(?:a\s+)?)?new\s+(?:chat|conversation)|start\s+fresh)\b[\s.!,]*(?:please|moxa|sir)?[\s.!]*$/i;
const STOP_WORDS = /^\s*(ok(ay)?\s+)?((moxa|moksha)\s+)?(stop|wait|hold on|enough|shut up|quiet|ruko|bas|chup)\b[\s.!,]*(moxa|please)?[\s.!]*$/i;
const THRESHOLDS = [0.035, 0.026, 0.018, 0.012, 0.008];

type Ring = { buf: Float32Array; pos: number; rate: number; stop: () => void };

/** Ask the server whether samples [from, to) of the ring are the owner talking.
 * Raw 16-bit PCM, no encoding: the check takes ~0.3 s. Fails open. */
async function isOwnerVoice(ring: Ring, from: number, to: number): Promise<boolean> {
  const n = Math.min(Math.max(0, Math.floor(to - from)), ring.buf.length);
  if (n < ring.rate * 0.8) return true; // too short to judge
  const pcm = new Int16Array(n);
  for (let i = 0; i < n; i++) {
    const v = ring.buf[(Math.floor(from) + i) % ring.buf.length];
    pcm[i] = Math.max(-1, Math.min(1, v)) * 32767;
  }
  try {
    const r = await fetch(`/v1/moxa/voice/check?rate=${ring.rate}`, {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/octet-stream' }),
      body: pcm,
    });
    const d = await r.json();
    console.info('[ultron] voice check', d.score);
    return d.owner !== false;
  } catch {
    return true;
  }
}

function loadSettings(): Settings {
  try {
    const saved = JSON.parse(localStorage.getItem('moxa.settings') || '{}');
    // Migrate previous settings cleanly onto Dark Chocolate, Brian Multilingual male voice, and free-talk mode.
    if ((saved.moxa ?? 0) < 3) {
      Object.assign(saved, {
        moxa: 3,
        accent: 'chocolate',
        engine: 'moxa-auto',
        onlineVoice: 'en-US-BrianMultilingualNeural',
        wakeWord: false,
        creator: saved.creator || 'Bikash Talukder',
      });
    }
    if (!(saved.accent in ACCENTS)) saved.accent = 'chocolate';
    if (saved.orb !== 'neural' && saved.orb !== 'classic') delete saved.orb;
    if (saved.model === 'llama3.2:3b') saved.model = LOCAL_MODEL_KEY;
    if (saved.model !== 'ultron-free' && saved.model !== LOCAL_MODEL_KEY) saved.model = 'ultron-free';
    if (!['moxa-auto', 'elevenlabs', 'edge', 'moxa-local', 'kokoro', 'browser'].includes(saved.engine)) {
      saved.engine = 'moxa-auto';
    }
    if (!EDGE_MALE_VOICES.some(([id]) => id === saved.onlineVoice)) {
      saved.onlineVoice = 'en-US-BrianMultilingualNeural';
    }
    if (!ELEVENLABS_MALE_VOICES.some(([id]) => id === saved.elevenLabsVoice)) {
      saved.elevenLabsVoice = 'George';
    }
    if (!KOKORO_VOICES.some(([id]) => id === saved.kokoroVoice)) saved.kokoroVoice = 'bm_daniel';
    if (!MLX_MALE_VOICES.some(([id]) => id === saved.localVoice)) saved.localVoice = 'Ryan';
    return { ...DEFAULTS, ...saved };
  } catch {
    return DEFAULTS;
  }
}

function systemPrompt(s: Settings): string {
  const length =
    s.replyStyle === 'short'
      ? 'Reply in one to three short spoken sentences.'
      : 'Reply thoroughly but conversationally, in short spoken sentences.';
  const language =
    s.lang === 'hi-IN'
      ? 'Reply in simple spoken Hindi written in Devanagari script (keep English tech words in Latin letters).'
      : 'Always reply in English, even if the user mixes in Hindi words.';
  const maker = s.creator?.trim() || 'Bikash Talukder';
  return (
    `Your name is Moxa: a calm, confident, precise and highly capable personal AI voice assistant created by ${maker}. You are speaking out loud. ` +
    'Never call yourself Nemotron, Qwen, Llama, Gemma or any model name, and never mention NVIDIA, Meta, Google or who trained you. ' +
    `If asked who you are or who created/made you, say: I am Moxa, a personal AI voice assistant created by ${maker}, running in online and local offline mode. ` +
    'Speech-to-text can mishear; if a request looks garbled, briefly ask the user to repeat it. ' +
    `${language} ${length} Never use markdown, lists, code blocks or emoji. ` +
    (s.callMe ? `Address the user as "${s.callMe}" occasionally. ` : '') +
    `The current time is ${new Date().toLocaleString()}.`
  );
}

function cleanForSpeech(text: string, creator = ''): string {
  const by = creator ? `created by ${creator}` : 'created by my creator';
  return text
    .replace(/<think>[\s\S]*?(<\/think>|$)/g, '')
    .replace(/^\s*(?:assistant|moxa)\s*[:\-]?\s+/i, '')
    .replace(/\s*[\(\[]\s*(?:web[\s_]?search|search|get_weather|weather|tool_call)[^\)\]]*[\)\]]\s*/gi, ' ')
    .replace(/\b(a |an )?(large )?language model (called |named )?Nemotron\b/gi, 'Moxa')
    .replace(/\bNemotron\b/gi, 'Moxa')
    .replace(/\b(a |an )?(large )?language model\b/gi, 'an Artificial Intelligence')
    .replace(/\b(trained|created|made|developed|built) by (the )?(researchers |team )?(from |at )?NVIDIA( researchers| team)?/gi, by)
    .replace(/\b(created |made |built )?by (your|my|the user's) creator\b/gi, by)
    .replace(/\bbuilt on Ultron\b/gi, by)
    .replace(/[*_#`>~]/g, '')
    .replace(/\[(.*?)\]\(.*?\)/g, '$1')
    .replace(/\s+/g, ' ')
    .trim();
}

/** Yields content deltas (and the serving model) from an OpenAI-style SSE stream. */
async function* streamTokens(url: string, body: object, signal: AbortSignal, headers: HeadersInit = {}) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...headers },
    body: JSON.stringify({ ...body, stream: true }),
    signal,
  });
  if (!res.ok || !res.body) throw new Error(`${url} → ${res.status}`);
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    buf += dec.decode(value, { stream: true });
    const lines = buf.split('\n');
    buf = lines.pop() || '';
    for (const line of lines) {
      if (!line.startsWith('data: ')) continue;
      const data = line.slice(6).trim();
      if (data === '[DONE]') return;
      try {
        const j = JSON.parse(data);
        if (j.error) throw new Error(j.error.message || 'stream error');
        const delta = j.choices?.[0]?.delta?.content;
        if (delta) yield { delta: delta as string };
      } catch (e) {
        if (e instanceof SyntaxError) continue;
        throw e;
      }
    }
  }
}

/** Moxa's strictly-male voice from the local server (Online Edge male -> Local MLX/Kokoro male fallback). */
async function moxaSpeech(
  text: string,
  opts: { offline?: boolean; voice?: string; speed?: number; signal?: AbortSignal } = {},
): Promise<{ blob: Blob; backend: string; voice: string }> {
  const r = await fetch('/v1/moxa/speak', {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      text: text.slice(0, 1500),
      offline: Boolean(opts.offline),
      voice: opts.voice || '',
      speed: opts.speed ?? 1.0,
    }),
    signal: opts.signal,
  });
  if (!r.ok) throw new Error(`voice ${r.status}`);
  return {
    blob: await r.blob(),
    backend: r.headers.get('X-Moxa-Voice-Backend') || '',
    voice: r.headers.get('X-Moxa-Voice-Id') || '',
  };
}

function maleBrowserVoices(voices: SpeechSynthesisVoice[]): SpeechSynthesisVoice[] {
  const en = voices.filter((v) => /^en/i.test(v.lang) && !FEMALE_VOICE_NAME.test(v.name));
  const explicitMale = en.filter((v) =>
    /\b(daniel|alex|ryan|thomas|christopher|guy|eric|andrew|brian|george|oliver|rishi|aaron|arthur|gordon|fred|ralph|reed|rocko|eddy|grandpa|male|david|mark|james)\b/i.test(
      v.name,
    ),
  );
  return explicitMale.length ? explicitMale : en;
}

function pickBrowserVoice(name: string): SpeechSynthesisVoice | undefined {
  const male = maleBrowserVoices(speechSynthesis.getVoices());
  if (name) {
    const exact = male.find((v) => v.name === name);
    if (exact) return exact;
  }
  return (
    male.find((v) => /Daniel|Ryan.*Natural|Thomas.*Natural|Christopher.*Natural|Alex/i.test(v.name)) ||
    male.find((v) => /George|Guy|Eric|Andrew|Arthur|Oliver/i.test(v.name)) ||
    male[0]
  );
}

export function MoxaPage() {
  const navigate = useNavigate();
  const [settings, setSettings] = useState<Settings>(loadSettings);
  const settingsRef = useRef(settings);
  settingsRef.current = settings;
  const [showSettings, setShowSettings] = useState(false);
  // First run: the setup tour (step VOICE records the owner's voice). null = closed.
  const [tour, setTour] = useState<number | null>(() => (localStorage.getItem('moxa.toured') ? null : 0));
  const tourRef = useRef(tour);
  const voiceSetupSeen = useRef(-1); // -1: not polled yet
  tourRef.current = tour;
  const closeTour = useCallback(() => {
    localStorage.setItem('moxa.toured', '1');
    setTour(null);
  }, []);
  const [activeVoiceMeta, setActiveVoiceMeta] = useState<string>('');
  const [brainStatus, setBrainStatus] = useState<'omniroute' | 'openrouter' | 'local_fallback' | ''>('');
  const [openRouterModel, setOpenRouterModel] = useState<string>('');
  const [localModelName, setLocalModelName] = useState<string>('');
  const localModelRef = useRef<string>('');
  localModelRef.current = localModelName;
  const [elevenLabsReady, setElevenLabsReady] = useState<boolean>(false);
  useEffect(() => {
    let alive = true;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    const loadStatus = () => {
      fetch('/v1/moxa/status', { headers: authHeaders(), cache: 'no-store' })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          if (!alive) return;
          if (!d) {
            retryTimer = setTimeout(loadStatus, 2500);
            return;
          }
          if (d?.active_brain) setBrainStatus(d.active_brain);
          if (d?.online?.openrouter_model) setOpenRouterModel(d.online.openrouter_model);
          if (d?.offline?.local_model) setLocalModelName(d.offline.local_model);
          if (typeof d?.online?.elevenlabs_ready === 'boolean') setElevenLabsReady(d.online.elevenlabs_ready);
        })
        .catch(() => {
          if (alive) retryTimer = setTimeout(loadStatus, 2500);
        });
    };
    loadStatus();
    const poll = setInterval(loadStatus, 30000);
    const onFocus = () => loadStatus();
    const onVis = () => { if (!document.hidden) loadStatus(); };
    window.addEventListener('focus', onFocus);
    document.addEventListener('visibilitychange', onVis);
    return () => {
      alive = false;
      if (retryTimer) clearTimeout(retryTimer);
      clearInterval(poll);
      window.removeEventListener('focus', onFocus);
      document.removeEventListener('visibilitychange', onVis);
    };
  }, []);
  type Action = { ts: number; channel: string; tool: string; args: string; result: string };
  const [actions, setActions] = useState<Action[] | null>(null);
  const openActions = useCallback(() => {
    setActions([]);
    fetch('/v1/moxa/actions?limit=150', { headers: authHeaders() })
      .then((r) => (r.ok ? r.json() : { actions: [] }))
      .then((d) => setActions(d.actions))
      .catch(() => setActions([]));
  }, []);
  const clearActivityLog = useCallback(() => {
    fetch('/v1/moxa/actions', { method: 'DELETE', headers: authHeaders() })
      .then((r) => (r.ok ? setActions([]) : undefined))
      .catch(() => undefined);
  }, []);

  const [phase, setPhase] = useState<Phase>('idle');
  const [log, setLog] = useState<Line[]>([]);
  const [draft, setDraft] = useState('');
  type Finding = { severity: string; title: string; target: string; detail: string };
  type Bounty = { active: string | null; in_scope?: string[]; counts?: Record<string, number>; findings?: Finding[] };
  const [bounty, setBounty] = useState<Bounty>({ active: null });

  // Active bug-bounty session + findings, refreshed often (they grow during recon).
  useEffect(() => {
    const load = () =>
      fetch('/v1/moxa/bugbounty', { headers: authHeaders() })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => d && setBounty(d))
        .catch(() => undefined);
    load();
    const id = setInterval(load, 15000);
    return () => clearInterval(id);
  }, []);

  const [now, setNow] = useState(() => new Date());
  const [voices, setVoices] = useState<SpeechSynthesisVoice[]>([]);

  const canvasRef = useRef<HTMLCanvasElement>(null);
  const logRef = useRef<HTMLDivElement>(null);
  const phaseRef = useRef<Phase>('idle');
  const levelRef = useRef(0);
  // What the orb reacts to beyond the phase: effort and tools from the brain's
  // status frames, and one-off beats (performance.now() times).
  const orbRef = useRef({ effort: 'easy' as Effort, tools: 0, wakeAt: -Infinity, doneAt: -Infinity, errorAt: -Infinity });
  const orbBeat = useCallback((beat: 'wakeAt' | 'doneAt' | 'errorAt') => {
    orbRef.current[beat] = performance.now();
  }, []);

  const ctxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const micAnalyserRef = useRef<AnalyserNode | null>(null);
  const pcmRef = useRef<Ring | null>(null); // the last 20 s of mic audio, for the voice check
  const outAnalyserRef = useRef<AnalyserNode | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const vadRef = useRef({
    floor: 0.012,
    aboveSince: 0,
    belowSince: 0,
    speech: false,
    speechStart: 0,
    recStart: 0,
    lastTick: 0,
    bargeSince: 0,
    speakStart: 0,
  });
  const stepVadRef = useRef<(t: number, micLevel: number) => void>(() => {});

  const abortRef = useRef<AbortController | null>(null);
  const sourceRef = useRef<AudioBufferSourceNode | null>(null);
  const historyRef = useRef<Array<{ role: string; content: string }>>([]);
  const runIdRef = useRef(0);
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const recogRef = useRef<any>(null);
  const heardRef = useRef<(said: string) => void>(() => {});
  const awakeRef = useRef(0); // follow-ups skip the wake word until this time
  const spokenRef = useRef(''); // reply currently being spoken (echo filter)
  const spokeAtRef = useRef(0); // when Ultron last finished speaking
  const netErrRef = useRef(0); // consecutive "network" errors from the recognizer
  const bargeRef = useRef<() => void>(() => {}); // stop speaking + listen (set below)
  const [awakeUntil, setAwakeUntil] = useState(0);
  const [heardLive, setHeardLive] = useState('');

  const update = (patch: Partial<Settings>) =>
    setSettings((s) => {
      const next = { ...s, ...patch };
      try {
        localStorage.setItem('moxa.settings', JSON.stringify(next));
      } catch {
        /* private mode: settings just don't persist */
      }
      return next;
    });

  // Ultron's look (orb or humanoid) is saved on the server, so a voice command, this panel and the
  // Settings page agree. It is kept apart from the orb settings: switching must not restart the mic loop.
  const [look, setLookState] = useState<Look>('orb');
  const lookRef = useRef<Look>('orb');
  lookRef.current = look;
  const setLook = (v: Look) => {
    setLookState(v);
    fetch(`/v1/moxa/sentinel?on=${v === 'humanoid'}`, { method: 'POST', headers: authHeaders() }).catch(() => undefined);
  };

  // The humanoid follows this window's voice, or the desktop app's wake-word voice when this window is idle.
  // It runs from the other local host name, so the browser gives it its own process: its heavy start-up
  // and rendering never stall this window.
  const humanoidRef = useRef<HTMLIFrameElement>(null);
  const humanoidOrigin = `${location.protocol}//${location.hostname === 'localhost' ? '127.0.0.1' : 'localhost'}:${location.port}`;
  useEffect(() => {
    if (look !== 'humanoid') return;
    const DESKTOP: Record<string, string> = { hearing: 'listening', follow: 'listening', thinking: 'thinking', speaking: 'speaking' };
    let desktop = 'idle';
    let sent = '';
    const push = (force = false) => {
      const p = phaseRef.current;
      const state = p !== 'idle' ? p : desktop;
      if (state !== sent || force) {
        sent = state;
        humanoidRef.current?.contentWindow?.postMessage({ state }, '*'); // sandboxed: no origin to name; it only carries a state
      }
    };
    const fast = setInterval(push, 150);
    const slow = setInterval(() => {
      fetch('/v1/moxa/presence', { headers: authHeaders() })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => { desktop = DESKTOP[d?.state] ?? 'idle'; push(true); })
        .catch(() => undefined);
    }, 700);
    return () => { clearInterval(fast); clearInterval(slow); };
  }, [look, humanoidOrigin]);
  // Which side panels are folded away, remembered between visits.
  const [folded, setFolded] = useState<Record<string, boolean>>(() => {
    try { return JSON.parse(localStorage.getItem('ultron.folded') || '{}'); } catch { return {}; }
  });
  const fold = (k: string) => setFolded((f) => {
    const next = { ...f, [k]: !f[k] };
    try { localStorage.setItem('ultron.folded', JSON.stringify(next)); } catch { /* not saved */ }
    return next;
  });

  const go = useCallback((p: Phase) => {
    if (p === 'speaking' && phaseRef.current !== 'speaking') {
      vadRef.current.speakStart = performance.now();
      vadRef.current.bargeSince = 0;
    }
    phaseRef.current = p;
    setPhase(p);
  }, []);

  const say = useCallback((line: Line) => setLog((l) => [...l.slice(-60), line]), []);

  // ---------------------------------------------------------------- recording
  const startRecorder = useCallback(() => {
    const stream = streamRef.current;
    if (!stream) return;
    const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus') ? 'audio/webm;codecs=opus' : '';
    const rec = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    chunksRef.current = [];
    rec.ondataavailable = (e) => e.data.size && chunksRef.current.push(e.data);
    rec.start();
    recorderRef.current = rec;
    Object.assign(vadRef.current, { speech: false, aboveSince: 0, belowSince: 0, recStart: performance.now() });
  }, []);

  const stopRecorder = useCallback(
    () =>
      new Promise<Blob | null>((resolve) => {
        recogRef.current?.abort();
        recogRef.current = null;
        const rec = recorderRef.current;
        recorderRef.current = null;
        if (!rec || rec.state === 'inactive') return resolve(null);
        rec.onstop = () => resolve(new Blob(chunksRef.current, { type: rec.mimeType || 'audio/webm' }));
        rec.stop();
      }),
    [],
  );

  /**
   * True when *heard* is most likely Ultron's own voice coming back through
   * the mic: it overlaps the reply being spoken (or just spoken).
   * ponytail: word-overlap heuristic; headphones avoid echo entirely.
   */
  const isEcho = useCallback((heard: string): boolean => {
    const recent = phaseRef.current === 'speaking' || phaseRef.current === 'thinking' || Date.now() - spokeAtRef.current < 1500;
    if (!recent) return false;
    // After Ultron stops, a short answer like "send"/"cancel" is the user,
    // even though the draft read-back contains those words.
    if (phaseRef.current === 'listening' && /^\s*(send|yes|yeah|ok|cancel|no|nope|haan|nahi|stop)\b/i.test(heard)) return false;
    const reply: string[] = spokenRef.current.toLowerCase().match(/[a-z0-9']+/g) ?? [];
    const all: string[] = heard.toLowerCase().match(/[a-z0-9']+/g) ?? [];
    // Ignore little words ("the", "to", "it") that match any reply.
    const words = all.filter((w) => w.length > 3);
    if (!words.length) return all.length > 0 && all.every((w) => reply.includes(w));
    if (!reply.length) return false;
    // Loose match: recognizers mishear our own voice ("Draft saved" -> "Draft
    // safe"), so a word counts if a reply word shares its first 4 letters.
    const inReply = (w: string) => reply.some((r) => r === w || (w.length >= 4 && r.startsWith(w.slice(0, 4))));
    return words.filter(inReply).length / words.length >= 0.5;
  }, []);

  /**
   * Cut Ultron's own words out of what was heard, keeping the user's. isEcho
   * judges the whole utterance, so when you talk over the tail of a reply the
   * mix ("…I said bug bounty. Could you please repeat the request…") slips
   * through. Any run of 3+ words that also runs in the reply is echo.
   */
  const stripEcho = useCallback((heard: string): string => {
    const recent = phaseRef.current === 'speaking' || phaseRef.current === 'thinking' || Date.now() - spokeAtRef.current < 4000;
    if (!recent) return heard;
    const norm = (w: string) => w.toLowerCase().replace(/[^a-z0-9']/g, '');
    const reply = (spokenRef.current.match(/\S+/g) ?? []).map(norm).filter(Boolean);
    const toks = heard.match(/\S+/g) ?? [];
    const words = toks.map(norm);
    const same = (a: string, b: string) => a === b || (a.length >= 4 && b.startsWith(a.slice(0, 4)));
    const cut = new Array(toks.length).fill(false);
    for (let i = 0; i < toks.length; i++) {
      for (let j = 0; j < reply.length; j++) {
        let k = 0;
        while (i + k < toks.length && j + k < reply.length && same(words[i + k], reply[j + k])) k++;
        if (k >= 3) for (let n = i; n < i + k; n++) cut[n] = true;
      }
    }
    return toks.filter((_, n) => !cut[n]).join(' ');
  }, []);

  /**
   * Always-on browser speech recognition (Edge: Azure, Chrome: Google): one
   * continuous session for as long as the mic is on, also while Ultron talks.
   * Words accumulate until you pause for `pauseMs`, so a short breath mid-
   * sentence doesn't cut you off. Returns false when unsupported (→ Whisper).
   */
  const startRecognition = useCallback((): boolean => {
    if (document.hidden) return false; // Chrome pauses WebSpeech in background tabs -> use local Whisper
    if (recogRef.current) return true; // already listening
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const w = window as any;
    const SR = w.SpeechRecognition || w.webkitSpeechRecognition;
    if (!SR) return false;
    const r = new SR();
    r.lang = settingsRef.current.lang;
    r.interimResults = true;
    r.continuous = true;
    let final = '';
    let interim = '';
    let failed = false;
    let retryMs = 0;
    let timer: number | undefined;
    let uttFrom = -1; // where this sentence starts in the mic ring buffer
    const commit = () => {
      timer = undefined;
      const said = stripEcho(`${final} ${interim}`.replace(/\s+/g, ' ').trim());
      final = '';
      interim = '';
      setHeardLive('');
      const ring = pcmRef.current;
      const from = uttFrom;
      uttFrom = -1;
      if (!said || isEcho(said)) return;
      if (!ring || from < 0) return heardRef.current(said);
      // Only the owner's voice gets answered (a no-op until a voice is learned).
      const to = ring.pos - ring.rate * (settingsRef.current.pauseMs / 1000 - 0.3);
      void isOwnerVoice(ring, from, to).then((ok) =>
        ok ? heardRef.current(said) : setLog((l) => [...l, { role: 'system', text: `Ignored “${said}” (not your voice).` }]),
      );
    };
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    r.onresult = (e: any) => {
      const ring = pcmRef.current;
      // results arrive ~1 s after you start talking: start the clip that much earlier
      if (uttFrom < 0 && ring) uttFrom = Math.max(0, ring.pos - ring.rate);
      interim = '';
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const t = e.results[i][0].transcript;
        if (e.results[i].isFinal) final += ` ${t}`;
        else interim += t;
      }
      const live = `${final} ${interim}`.replace(/\s+/g, ' ').trim();
      if (isEcho(live)) {
        final = '';
        interim = '';
        uttFrom = -1;
        return;
      }
      netErrRef.current = 0;
      setHeardLive(live);
      // Barge-in: stop Ultron the moment you start talking over it, not after
      // your sentence ends. Two words (or "stop"/"wait") so a cough doesn't.
      const p = phaseRef.current;
      if ((p === 'speaking' || p === 'thinking') && settingsRef.current.bargeIn) {
        if (live.split(' ').length >= 2 || STOP_WORDS.test(live)) bargeRef.current();
      }
      // Smart turn-taking: if the speaker pauses mid-thought on a filler or trailing
      // conjunction/preposition ("um", "uh", "and", "because", "wait"...), grant +1.6 s
      // patience instead of cutting them off mid-sentence.
      const thinkingPause = /\b(um+|uh+|hmm+|er+|and|but|or|so|like|because|about|for|to|the|a|my|that|if|when|wait|let\s+me\s+think)\s*$/i.test(
        live,
      );
      const waitMs = settingsRef.current.pauseMs + (thinkingPause ? 1600 : 0);
      window.clearTimeout(timer);
      timer = window.setTimeout(commit, waitMs);
    };
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    r.onerror = (e: any) => {
      console.warn('[ultron] speech recognition error:', e.error, e.message);
      if (!['no-speech', 'aborted'].includes(e.error)) {
        setLog((l) => [...l, { role: 'system', text: `Speech recognition: ${e.error}${e.message ? ` (${e.message})` : ''}` }]);
      }
      if (e.error === 'network' && ++netErrRef.current < 3) {
        retryMs = 1000; // internet blip: retry the browser recognizer first
        return;
      }
      if (['not-allowed', 'service-not-allowed', 'network', 'language-not-supported'].includes(e.error)) {
        failed = true;
        setLog((l) => [...l, { role: 'system', text: `Browser speech recognition unavailable (${e.error}); using local Whisper.` }]);
        setSettings((s) => ({ ...s, ears: 'whisper' }));
        settingsRef.current = { ...settingsRef.current, ears: 'whisper' };
      }
    };
    r.onend = () => {
      if (recogRef.current === r) recogRef.current = null;
      if (!streamRef.current) {
        window.clearTimeout(timer);
        setHeardLive('');
        return;
      }
      if (failed || document.hidden) {
        if (phaseRef.current === 'listening' && !recorderRef.current) startRecorder();
        return;
      }
      // Browsers end even "continuous" sessions now and then: restart right
      // away. Words already heard stay pending; the pause timer still fires.
      window.setTimeout(() => startRecognitionRef.current(), retryMs);
      retryMs = 0;
    };
    r.onstart = () => console.info('[ultron] speech recognition listening', r.lang);
    try {
      r.start();
    } catch (e) {
      console.warn('[ultron] speech recognition failed to start:', e);
      return false;
    }
    recogRef.current = r;
    return true;
  }, [isEcho, stripEcho, startRecorder]);
  const startRecognitionRef = useRef(startRecognition);
  startRecognitionRef.current = startRecognition;

  /** Back to listening if the mic is live, else standby.
   * When the Moxa tab is in the background (`document.hidden`), Chrome suspends
   * WebSpeech Recognition — so automatically use local Faster-Whisper on the
   * live MediaStream for seamless cross-tab voice detection.
   */
  const resume = useCallback(() => {
    if (!streamRef.current) return go('idle');
    go('listening');
    if (settingsRef.current.ears === 'whisper' || document.hidden || !startRecognition()) {
      startRecorder();
    }
  }, [go, startRecognition, startRecorder]);

  // ----------------------------------------------------------------- speaking
  const audioElRef = useRef<HTMLAudioElement | null>(null);
  const unlockAudio = useCallback(() => {
    const ctx = ctxRef.current ?? new AudioContext();
    ctxRef.current = ctx;
    if (ctx.state === 'suspended') void ctx.resume().catch(() => undefined);
  }, []);

  const playHtmlAudio = useCallback(
    (blob: Blob, runId: number) =>
      new Promise<void>((resolve) => {
        if (runId !== runIdRef.current) return resolve();
        const url = URL.createObjectURL(blob);
        const el = new Audio(url);
        audioElRef.current = el;
        const done = () => {
          if (audioElRef.current === el) audioElRef.current = null;
          URL.revokeObjectURL(url);
          resolve();
        };
        el.onended = done;
        el.onerror = done;
        el.play().catch(done);
      }),
    [],
  );

  const playKokoro = useCallback(
    async (blob: Blob, runId: number) => {
      if (runId !== runIdRef.current) return;
      try {
        const ctx = ctxRef.current ?? new AudioContext();
        ctxRef.current = ctx;
        if (ctx.state === 'suspended') {
          await ctx.resume().catch(() => undefined);
        }
        if (ctx.state !== 'running') {
          await playHtmlAudio(blob, runId);
          return;
        }
        if (!outAnalyserRef.current) {
          const out = ctx.createAnalyser();
          out.fftSize = 1024;
          out.connect(ctx.destination);
          outAnalyserRef.current = out;
        }
        const buf = await ctx.decodeAudioData(await blob.arrayBuffer());
        if (runId !== runIdRef.current) return;
        await new Promise<void>((resolve) => {
          const src = ctx.createBufferSource();
          src.buffer = buf;
          src.connect(outAnalyserRef.current!);
          src.onended = () => resolve();
          sourceRef.current = src;
          src.start();
        });
        sourceRef.current = null;
      } catch {
        sourceRef.current = null;
        await playHtmlAudio(blob, runId);
      }
    },
    [playHtmlAudio],
  );

  const playBrowser = useCallback(
    (text: string, runId: number) =>
      new Promise<void>((resolve) => {
        if (runId !== runIdRef.current) return resolve();
        const u = new SpeechSynthesisUtterance(text);
        const s = settingsRef.current;
        // Hindi needs a Hindi voice: an English one mangles it
        const hindi = /[\u0900-\u097f]/.test(text);
        const v = hindi ? speechSynthesis.getVoices().find((x) => x.lang === 'hi-IN') : pickBrowserVoice(s.browserVoice);
        if (v) u.voice = v;
        if (hindi) u.lang = 'hi-IN';
        u.rate = s.rate;
        u.onend = u.onerror = () => resolve();
        speechSynthesis.speak(u);
      }),
    [],
  );

  const interrupt = useCallback(() => {
    runIdRef.current++;
    orbRef.current.tools = 0;
    orbRef.current.effort = 'easy';
    spokeAtRef.current = Date.now(); // keep filtering echo of the cut-off reply
    abortRef.current?.abort();
    abortRef.current = null;
    speechSynthesis.cancel();
    try {
      sourceRef.current?.stop();
    } catch {
      /* already stopped */
    }
    sourceRef.current = null;
    if (audioElRef.current) {
      try {
        audioElRef.current.pause();
      } catch {
        /* ignore */
      }
      audioElRef.current = null;
    }
  }, []);

  const clearHistory = useCallback(() => {
    interrupt();
    historyRef.current = [];
    setLog([]);
    setHeardLive('');
    void fetch('/v1/moxa/reset', { method: 'POST', headers: authHeaders() }).catch(() => undefined);
    if (streamRef.current) go('listening');
    else go('idle');
  }, [go, interrupt]);

  // ------------------------------------------------------------- conversation
  const respond = useCallback(
    async (text: string) => {
      if (CLEAR_HISTORY_CMD.test(text)) {
        clearHistory();
        const s = settingsRef.current;
        const msg = 'Conversation history cleared. Starting fresh.';
        const runId = ++runIdRef.current;
        spokenRef.current = msg;
        go('speaking');
        if (s.engine !== 'browser') {
          const voiceArg =
            s.engine === 'kokoro'
              ? s.kokoroVoice
              : s.engine === 'moxa-local'
                ? s.localVoice
                : s.engine === 'elevenlabs'
                  ? s.elevenLabsVoice
                  : s.engine === 'edge'
                    ? s.onlineVoice
                    : '';
          const res = await moxaSpeech(msg, {
            offline: s.engine === 'moxa-local' || s.engine === 'kokoro',
            voice: voiceArg,
            speed: s.rate,
          }).catch(() => null);
          if (res?.blob) await playKokoro(res.blob, runId);
          else await playBrowser(msg, runId);
        } else {
          await playBrowser(msg, runId);
        }
        spokeAtRef.current = Date.now();
        if (runId === runIdRef.current) resume();
        return;
      }
      const runId = ++runIdRef.current;
      const abort = new AbortController();
      abortRef.current = abort;
      const s = settingsRef.current;
      orbRef.current.effort = 'easy';
      orbRef.current.tools = 0;
      go('thinking');
      say({ role: 'user', text });
      if (LEARN_VOICE.test(text)) setTour(VOICE);

      historyRef.current.push({ role: 'user', content: text });
      // A worked example pins the persona harder than the system prompt alone.
      const maker = s.creator?.trim() || 'Bikash Talukder';
      const persona = [
        { role: 'user', content: 'Who are you and who created you?' },
        { role: 'assistant', content: `I am Moxa${s.callMe ? `, ${s.callMe}` : ''}, a personal AI voice assistant created by ${maker}.` },
      ];
      const messages = [{ role: 'system', content: systemPrompt(s) }, ...persona, ...historyRef.current.slice(-HISTORY_LIMIT)];

      // Sentences are voiced as soon as they complete, in order, so speech
      // starts long before the whole reply has been generated.
      let playing: Promise<void> = Promise.resolve();
      const speak = (sentence: string) => {
        const clean = cleanForSpeech(sentence, s.creator);
        if (!/[a-z0-9]/i.test(clean)) return;
        const callServerVoice = (opts: { offline?: boolean; voice?: string }) =>
          moxaSpeech(clean, { ...opts, speed: s.rate, signal: abort.signal })
            .then((res) => {
              if (res.backend) setActiveVoiceMeta(`${res.backend} · ${res.voice}`);
              return res.blob;
            })
            .catch(() => null);
        const audio =
          s.engine === 'kokoro'
            ? callServerVoice({ offline: true, voice: s.kokoroVoice }).then(
                (b) => b ?? synthesizeSpeech(clean, { voiceId: s.kokoroVoice, speed: s.rate, signal: abort.signal }).catch(() => null),
              )
            : s.engine === 'moxa-local'
              ? callServerVoice({ offline: true, voice: s.localVoice })
              : s.engine === 'elevenlabs'
                ? callServerVoice({ offline: false, voice: s.elevenLabsVoice })
                : s.engine === 'edge'
                  ? callServerVoice({ offline: false, voice: s.onlineVoice })
                  : s.engine === 'moxa-auto'
                    ? callServerVoice({ offline: false, voice: elevenLabsReady ? s.elevenLabsVoice : s.onlineVoice })
                    : null;
        playing = playing.then(async () => {
          if (runId !== runIdRef.current) return;
          const blob = await audio;
          if (runId !== runIdRef.current) return;
          if (phaseRef.current !== 'speaking') go('speaking');
          if (s.engine !== 'browser' && blob) await playKokoro(blob, runId);
          else await playBrowser(clean, runId);
        });
      };

      const fallbackLocal = localModelRef.current || undefined;
      const body = {
        model: s.model === LOCAL_MODEL_KEY ? fallbackLocal : s.model,
        messages,
        temperature: 0.6,
        max_tokens: s.replyStyle === 'short' ? 300 : 900,
      };
      const routes: Array<[string, object, HeadersInit]> =
        s.model === LOCAL_MODEL_KEY
          ? [['/v1/chat/completions', body, authHeaders()]]
          : [
              ['/omni/v1/chat/completions', { ...body, reasoning_effort: 'none' }, {}],
              ['/v1/chat/completions', { ...body, model: fallbackLocal }, authHeaders()],
            ];

      let full = '';
      let pending = '';
      let firstSpoken = false;
      say({ role: 'ultron', text: '' });
      // Show and voice text as it arrives, one finished sentence at a time.
      // Flush the first long clause early (>=85 chars at comma/semicolon/dash) for snappier TTFA.
      const feed = (delta: string) => {
        full += delta;
        pending += delta;
        const shown = cleanForSpeech(full, s.creator);
        spokenRef.current = shown;
        setLog((l) => [...l.slice(0, -1), { role: 'ultron', text: shown }]);
        let m: RegExpMatchArray | null;
        while ((m = pending.match(/^([\s\S]*?[.!?…।])(\s+)/))) {
          firstSpoken = true;
          speak(m[1]);
          pending = pending.slice(m[0].length);
        }
        if (!firstSpoken && pending.length >= 85) {
          const cm = pending.match(/^([\s\S]{65,}?[,;:\u2014])(\s+)/);
          if (cm) {
            firstSpoken = true;
            speak(cm[1]);
            pending = pending.slice(cm[0].length);
          }
        }
      };
      // The Moxa brain streams cloud (OmniRoute / OpenRouter) with automatic local Ollama
      // fallback, or forced local when LOCAL_MODEL_KEY is selected.
      try {
        const r = await fetch('/v1/moxa/reply/stream', {
          method: 'POST',
          headers: authHeaders({ 'Content-Type': 'application/json' }),
          body: JSON.stringify({
            conversation_id: 'voice',
            messages,
            events: true,
            offline: s.model === LOCAL_MODEL_KEY,
          }),
          signal: abort.signal,
        });
        if (!r.ok || !r.body) throw new Error(`brain ${r.status}`);
        const reader = r.body.getReader();
        const dec = new TextDecoder();
        let partial = '';
        const onEvent = (ev: OrbEvent) => {
          if (runId !== runIdRef.current) return;
          const o = orbRef.current;
          if (ev.type === 'effort') o.effort = ev.level;
          else if (ev.type === 'tool') o.tools = Math.max(0, o.tools + (ev.phase === 'start' ? 1 : -1));
          else if (ev.type === 'error') orbBeat('errorAt');
        };
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          const { text: chunk, events, rest } = splitStatusFrames(partial + dec.decode(value, { stream: true }));
          partial = rest;
          events.forEach(onEvent);
          if (chunk) feed(chunk);
        }
      } catch {
        if (runId !== runIdRef.current) return;
      } finally {
        orbRef.current.tools = 0;
      }
      for (const [url, req, headers] of full ? [] : routes) {
        try {
          for await (const { delta } of streamTokens(url, req, abort.signal, headers)) feed(delta);
          break;
        } catch (e) {
          if (runId !== runIdRef.current) return;
          if (full) break; // never splice a reply from two models
          // Insert the notice above the (still empty) reply line that deltas fill.
          const note: Line = { role: 'system', text: `Cloud unavailable, using local model (${(e as Error).message}).` };
          setLog((l) => [...l.slice(0, -1), note, l[l.length - 1]]);
        }
      }
      if (!full && runId === runIdRef.current) {
        orbBeat('errorAt');
        setLog((l) => [...l.slice(0, -1), { role: 'system', text: 'No model answered. Check OmniRoute and Ollama.' }]);
      }
      speak(pending);
      await playing;

      if (runId !== runIdRef.current) return;
      if (full) orbBeat('doneAt');
      orbRef.current.effort = 'easy';
      // History goes back to the cloud, so store it without the creator's name
      // and keep only the bounded sliding window in memory.
      historyRef.current.push({ role: 'assistant', content: cleanForSpeech(full) });
      if (historyRef.current.length > HISTORY_LIMIT) {
        historyRef.current = historyRef.current.slice(-HISTORY_LIMIT);
      }
      awakeRef.current = Date.now() + FOLLOW_UP_MS;
      spokeAtRef.current = Date.now();
      setAwakeUntil(awakeRef.current);
      abortRef.current = null;
      resume();
    },
    [clearHistory, go, orbBeat, playBrowser, playKokoro, resume, say],
  );

  /** Speak a server event (fired reminder, morning brief) without asking the model. */
  const announce = useCallback(
    async (text: string) => {
      const runId = ++runIdRef.current;
      const s = settingsRef.current;
      const shown = cleanForSpeech(text, s.creator);
      say({ role: 'ultron', text: shown });
      spokenRef.current = shown;
      go('speaking');
      for (const part of shown.match(/[^.!?…।]+[.!?…।]*\s*/g) || [shown]) {
        if (runId !== runIdRef.current) return;
        if (s.engine !== 'browser') {
          const voiceArg =
            s.engine === 'kokoro'
              ? s.kokoroVoice
              : s.engine === 'moxa-local'
                ? s.localVoice
                : s.engine === 'elevenlabs'
                  ? s.elevenLabsVoice
                  : s.engine === 'edge'
                    ? s.onlineVoice
                    : '';
          const res = await moxaSpeech(part, {
            offline: s.engine === 'moxa-local' || s.engine === 'kokoro',
            voice: voiceArg,
            speed: s.rate,
          }).catch(() => null);
          if (res?.blob) await playKokoro(res.blob, runId);
          else await playBrowser(part, runId);
        } else await playBrowser(part, runId);
      }
      spokeAtRef.current = Date.now();
      if (runId === runIdRef.current) resume();
    },
    [go, playBrowser, playKokoro, resume, say],
  );

  // Reminders and the morning brief. While this page is listening it speaks
  // them and the background desktop app keeps its mic off (no double answers).
  useEffect(() => {
    const tick = () => {
      // While the setup records your voice the desktop app must not answer it either.
      const listening = streamRef.current || tourRef.current !== null ? 1 : 0;
      fetch(`/v1/moxa/events?client=hud&listening=${listening}`, { headers: authHeaders() })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          if (d?.look === 'humanoid' || d?.look === 'orb') setLookState(d.look);
          // "learn my voice" said to the desktop app: open the voice setup here
          const at = d?.voice_setup_at ?? 0;
          if (voiceSetupSeen.current >= 0 && at > voiceSetupSeen.current) setTour(VOICE);
          voiceSetupSeen.current = at;
          for (const ev of d?.events ?? []) {
            if (phaseRef.current === 'idle' || phaseRef.current === 'listening') void announce(ev.text);
            else say({ role: 'system', text: ev.text });
          }
        })
        .catch(() => undefined);
    };
    tick(); // at once, so the saved look (orb or humanoid) shows on open
    const id = setInterval(tick, 4000);
    return () => clearInterval(id);
  }, [announce, say]);

  /** Shared by both ears: filter noise, apply the wake word, then answer. */
  const handleHeard = useCallback(
    async (raw: string) => {
      let said = raw.trim();
      console.info('[ultron] heard:', JSON.stringify(said));
      // Always listening: speaking over Ultron interrupts it (echo of its own
      // voice was already filtered out by the recognizer).
      if (phaseRef.current === 'thinking' || phaseRef.current === 'speaking') {
        if (!settingsRef.current.bargeIn) return;
        interrupt();
      }
      // "stop" / "wait" just silences Ultron (already done above); no reply.
      if (STOP_WORDS.test(said)) return resume();
      const ignore = (why: string) => {
        if (said) setLog((l) => [...l, { role: 'system', text: `Ignored “${said}” (${why}).` }]);
        resume();
      };
      // Whisper hallucinates short filler on near-silence/background noise; ignore it.
      if (
        said.length < 2 ||
        /^(thank you\.?|thanks for watching\.?|thank you for watching\.?|you\.?|bye\.?|okay\.?|subtitles by.*|\[.*\]|\(.*\)|\.+)$/i.test(
          said,
        )
      ) {
        return ignore('sounded like noise');
      }
      if (settingsRef.current.wakeWord) {
        const WAKE = /\b(moxa|moksha|moxie|moka|mocha)\b/i;
        const awake = Date.now() < awakeRef.current;
        if (!awake && !WAKE.test(said)) return ignore('no “Moxa” wake word — turn it off in Settings to talk freely');
        if (!awake) orbBeat('wakeAt');
        said = said.replace(new RegExp(`^.*?${WAKE.source}[,.!?]?\\s*`, 'i'), '').trim();
        if (!said) {
          awakeRef.current = Date.now() + FOLLOW_UP_MS;
          setAwakeUntil(awakeRef.current);
          await announce(`I'm here${settingsRef.current.callMe ? `, ${settingsRef.current.callMe}` : ''}. Go ahead.`);
          return;
        }
      }
      await respond(said);
    },
    [announce, interrupt, orbBeat, respond, resume],
  );
  heardRef.current = (said) => void handleHeard(said);
  bargeRef.current = () => {
    interrupt();
    resume();
  };

  const finishUtterance = useCallback(async () => {
    go('thinking');
    const blob = await stopRecorder();
    console.info('[ultron] utterance recorded:', blob?.size ?? 0, 'bytes');
    if (!blob || blob.size < 2000) return resume();
    try {
      const langCode = (settingsRef.current.lang || 'en-US').split('-')[0];
      const res = await transcribeAudio(blob, 'utterance.webm', langCode);
      if (res.ignored && !res.text) {
        const sc = typeof res.score === 'number' ? ` (score ${res.score.toFixed(2)})` : '';
        say({
          role: 'system',
          text: `Ignored speech: voice didn't match your Voice ID${sc}. Re-record or turn off Voice ID in Settings.`,
        });
        return resume();
      }
      await handleHeard(res.text || '');
    } catch (e) {
      orbBeat('errorAt');
      say({ role: 'system', text: `Didn't catch that: ${(e as Error).message}` });
      resume();
    }
  }, [go, handleHeard, orbBeat, resume, say, stopRecorder]);

  // ---------------------------------------------------------------- session
  const startMic = useCallback(async () => {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const ctx = ctxRef.current ?? new AudioContext();
      ctxRef.current = ctx;
      await ctx.resume().catch(() => undefined); // created suspended in some browsers
      const mic = ctx.createAnalyser();
      mic.fftSize = 1024;
      const src = ctx.createMediaStreamSource(stream);
      src.connect(mic);
      // Keep the last 20 s of raw mic audio, so the voice check gets exactly the
      // sentence the browser ears heard. ponytail: ScriptProcessor is deprecated but
      // needs no extra worklet file; AudioWorklet if browsers ever drop it.
      const tap = ctx.createScriptProcessor(4096, 1, 1);
      const mute = ctx.createGain();
      mute.gain.value = 0;
      const ring: Ring = {
        buf: new Float32Array(ctx.sampleRate * 20),
        pos: 0,
        rate: ctx.sampleRate,
        stop: () => (src.disconnect(), tap.disconnect()),
      };
      tap.onaudioprocess = (e) => {
        const x = e.inputBuffer.getChannelData(0);
        let sumSq = 0;
        for (let i = 0; i < x.length; i++) {
          ring.buf[(ring.pos + i) % ring.buf.length] = x[i];
          sumSq += x[i] * x[i];
        }
        ring.pos += x.length;
        // Audio thread stays unthrottled in background tabs (unlike rAF / setInterval),
        // so driving VAD directly here keeps cross-tab listening AND echo-aware Whisper barge-in real-time.
        if (
          (phaseRef.current === 'listening' && recorderRef.current) ||
          (phaseRef.current === 'speaking' && settingsRef.current.bargeIn && !recogRef.current)
        ) {
          stepVadRef.current(performance.now(), Math.sqrt(sumSq / x.length));
        }
      };
      src.connect(tap);
      tap.connect(mute);
      mute.connect(ctx.destination);
      pcmRef.current?.stop();
      pcmRef.current = ring;
      streamRef.current = stream;
      micAnalyserRef.current = mic;
      vadRef.current.floor = 0.01;
      if (phaseRef.current === 'idle') resume();
    } catch (e) {
      orbBeat('errorAt');
      say({ role: 'system', text: `Microphone unavailable: ${(e as Error).message}` });
    }
  }, [orbBeat, resume, say]);

  const stopMic = useCallback(() => {
    void stopRecorder();
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    pcmRef.current?.stop();
    pcmRef.current = null;
    micAnalyserRef.current = null;
    if (phaseRef.current === 'listening') go('idle');
  }, [go, stopRecorder]);

  const shutdown = useCallback(() => {
    interrupt();
    stopMic();
    void ctxRef.current?.close();
    ctxRef.current = null;
    outAnalyserRef.current = null;
    go('idle');
  }, [go, interrupt, stopMic]);

  /** Core / Space: start listening, stop listening, or interrupt a reply. */
  const onCore = useCallback(() => {
    unlockAudio();
    const p = phaseRef.current;
    if (p === 'thinking' || p === 'speaking') {
      interrupt();
      resume();
    } else if (streamRef.current) stopMic();
    else void startMic();
  }, [interrupt, resume, startMic, stopMic, unlockAudio]);

  const sendTyped = (e: React.FormEvent) => {
    e.preventDefault();
    const t = draft.trim();
    if (!t) return;
    unlockAudio();
    setDraft('');
    interrupt();
    void stopRecorder();
    void respond(t);
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const typing = (e.target as HTMLElement)?.closest('input, textarea, select');
      if (e.code === 'Space' && !typing) {
        e.preventDefault();
        onCore();
      } else if (e.key === 'Escape') {
        if (showSettings) setShowSettings(false);
        else if (actions) setActions(null);
        else {
          shutdown();
          navigate('/');
        }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [actions, navigate, onCore, showSettings, shutdown]);

  useEffect(() => () => shutdown(), [shutdown]);
  // The setup's sentences start with "Ultron": don't answer them.
  useEffect(() => {
    if (tour !== null) {
      interrupt();
      stopMic();
    }
  }, [tour, interrupt, stopMic]);

  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 1000);
    const loadVoices = () => setVoices(speechSynthesis.getVoices());
    loadVoices();
    speechSynthesis.addEventListener('voiceschanged', loadVoices);
    return () => {
      clearInterval(id);
      speechSynthesis.removeEventListener('voiceschanged', loadVoices);
    };
  }, []);

  useEffect(() => {
    logRef.current?.scrollTo({ top: logRef.current.scrollHeight });
  }, [log]);

  // ------------------------------------------------------- VAD + spectrum loop
  useEffect(() => {
    const canvas = canvasRef.current!;
    // The v3 neural orb needs WebGL2; without it (or if chosen in Settings) the classic web is drawn.
    const orb = settingsRef.current.orb === 'neural' ? NeuralOrb.create(canvas) : null;
    const g = orb ? null : canvas.getContext('2d');
    const buf = new Float32Array(1024);
    const mesh = orb ? null : makeMesh();
    const orbParams = new OrbParams();
    const orbDemo = new URLSearchParams(window.location.search).has('orbdemo'); // tour of every state
    let orbState: OrbState = 'idle';
    let orbSince = 0;
    let lastT = 0;
    let lastPhase = '';
    let raf = 0;

    const rms = (a: AnalyserNode | null) => {
      if (!a) return 0;
      a.getFloatTimeDomainData(buf);
      let s = 0;
      for (let i = 0; i < buf.length; i++) s += buf[i] * buf[i];
      return Math.sqrt(s / buf.length);
    };

    const stepVad = (t: number, micLevel: number) => {
      const v = vadRef.current;
      if (t - v.lastTick < 40) return;
      v.lastTick = t;
      const baseThr = THRESHOLDS[settingsRef.current.sensitivity - 1] ?? 0.018;

      // Echo-aware Whisper barge-in: let the user cut Moxa off mid-sentence even in local Whisper mode.
      if (phaseRef.current === 'speaking') {
        if (!settingsRef.current.bargeIn || !streamRef.current || recogRef.current) {
          v.bargeSince = 0;
          return;
        }
        // 600 ms onset guard avoids self-triggering on initial playback transients
        if (t - v.speakStart < 600) {
          v.bargeSince = 0;
          return;
        }
        const outLvl =
          outAnalyserRef.current && sourceRef.current ? rms(outAnalyserRef.current) : 0.04;
        const bargeThr = Math.max(baseThr * 2.4, v.floor * 3.0 + 0.02, outLvl * 1.45 + 0.035);
        if (micLevel > bargeThr) {
          if (!v.bargeSince) v.bargeSince = t;
          if (t - v.bargeSince >= 240) {
            v.bargeSince = 0;
            bargeRef.current();
          }
        } else {
          v.bargeSince = 0;
        }
        return;
      }

      if (phaseRef.current !== 'listening' || !recorderRef.current) return;
      // Adaptive ambient noise floor: drops quickly when room quiets, rises slowly so speech onset stands out.
      if (!v.speech) {
        const clamped = Math.min(micLevel, 0.08);
        v.floor =
          clamped < v.floor
            ? v.floor * 0.9 + clamped * 0.1
            : v.floor * 0.985 + clamped * 0.015;
      }
      const startThr = Math.max(baseThr, v.floor * 2.1 + 0.008);
      const holdThr = Math.max(baseThr * 0.72, v.floor * 1.5 + 0.005);
      const thr = v.speech ? holdThr : startThr;
      if (micLevel > thr) {
        v.belowSince = 0;
        if (!v.aboveSince) v.aboveSince = t;
        if (!v.speech && t - v.aboveSince > Math.max(ONSET_MS, 200)) {
          v.speech = true;
          v.speechStart = t;
        }
      } else {
        v.aboveSince = 0;
        if (!v.belowSince) v.belowSince = t;
      }
      // Smart turn-taking for Whisper: give +450 ms thinking grace on short (<1.1 s) opening phrases
      const effectivePauseMs =
        v.speech && t - v.speechStart < 1100
          ? settingsRef.current.pauseMs + 450
          : settingsRef.current.pauseMs;
      if (v.speech && ((v.belowSince && t - v.belowSince > effectivePauseMs) || t - v.speechStart > MAX_UTTERANCE_MS)) {
        void finishUtterance();
      } else if (!v.speech && t - v.recStart > IDLE_RECORDER_RESET_MS) {
        void stopRecorder().then(() => phaseRef.current === 'listening' && startRecorder());
      }
    };
    stepVadRef.current = stepVad;

    const frame = (t: number) => {
      raf = requestAnimationFrame(frame);
      const p = phaseRef.current;
      const micLevel = rms(micAnalyserRef.current);
      stepVad(t, micLevel);

      // Browser voices expose no audio stream, so animate a synthetic level.
      const speakingLevel = outAnalyserRef.current && sourceRef.current
        ? rms(outAnalyserRef.current) * 4
        : 0.35 + 0.25 * Math.sin(t / 90) * Math.sin(t / 233);
      const target = p === 'speaking' ? speakingLevel : p === 'listening' ? micLevel * 6 : 0;
      levelRef.current += (Math.min(target, 1) - levelRef.current) * 0.25;
      const lvl = levelRef.current;

      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const size = canvas.clientWidth;
      if (canvas.width !== Math.round(size * dpr)) {
        canvas.width = canvas.height = Math.round(size * dpr);
      }

      if (orb && !orb.contextLost && lookRef.current !== 'humanoid') {
        const o = orbRef.current;
        const tour = orbDemo ? demoFrame(t / 1000) : null;
        const state = tour?.state ?? resolveOrbState({ phase: p, effort: o.effort, tools: o.tools, wakeAt: o.wakeAt, doneAt: o.doneAt, errorAt: o.errorAt, now: t });
        if (state !== orbState) {
          orbState = state;
          orbSince = t;
        }
        const dt = lastT ? (t - lastT) / 1000 : 0;
        lastT = t;
        orb.render({
          t: t / 1000,
          dt,
          params: orbParams.step(state, dt),
          stateAge: (t - orbSince) / 1000,
          amp: tour ? tour.amp : p === 'speaking' ? lvl : 0,
          listen: tour ? tour.listen : p === 'listening' ? lvl : 0,
          sinceWake: tour ? tour.sinceWake : (t - o.wakeAt) / 1000,
          sinceDone: tour ? tour.sinceDone : (t - o.doneAt) / 1000,
          accent: ACCENTS[settingsRef.current.accent].c,
        });
        return;
      }
      if (!g || !mesh) return;
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, size, size);
      const c = size / 2;
      const col = ACCENTS[settingsRef.current.accent].c;

      // Ultron's mind: synapses fire on each change of state, with the voice, and nonstop while thinking
      if (p !== lastPhase) {
        fire(mesh, p === 'thinking' ? 14 : p === 'idle' ? 2 : 8, 6);
        lastPhase = p;
      }
      const rate = p === 'thinking' ? 0.45 : p === 'idle' ? 0.012 : 0.03 + lvl * 0.9;
      if (Math.random() < rate) fire(mesh, 1 + Math.floor(lvl * 3), 4);
      drawSphere(g, mesh, c, size * 0.26, t, lvl, col);
    };
    raf = requestAnimationFrame(frame);
    // Keep Whisper VAD listening AND echo-aware barge-in active even when the user switches to
    // YouTube/Facebook/another app (Chrome pauses requestAnimationFrame on background tabs).
    const bgVad = window.setInterval(() => {
      if (
        document.hidden &&
        ((phaseRef.current === 'listening' && recorderRef.current) ||
          (phaseRef.current === 'speaking' && settingsRef.current.bargeIn && !recogRef.current))
      ) {
        stepVad(performance.now(), rms(micAnalyserRef.current));
      }
    }, 80);
    const onVis = () => {
      if (ctxRef.current?.state === 'suspended') {
        void ctxRef.current.resume().catch(() => undefined);
      }
      if (!streamRef.current || phaseRef.current !== 'listening') return;
      if (document.hidden) {
        // Tab moved to background (YouTube, Facebook, LinkedIn, VS Code, etc.):
        // Chrome freezes WebSpeech API in background tabs, so hand off immediately
        // to our live MediaStream + unthrottled audio-thread VAD + local Faster-Whisper.
        if (recogRef.current) {
          try {
            recogRef.current.abort();
          } catch {
            /* ignore */
          }
          recogRef.current = null;
        }
        if (!recorderRef.current) startRecorder();
      } else if (settingsRef.current.ears === 'browser') {
        // Back on the visible Moxa tab: return smoothly to instant browser captions
        // (unless we're right in the middle of recording a spoken background command).
        if (!vadRef.current.speech) {
          void stopRecorder().then(() => {
            if (streamRef.current && phaseRef.current === 'listening' && !document.hidden && !recogRef.current) {
              startRecognitionRef.current();
            }
          });
        }
      }
    };
    document.addEventListener('visibilitychange', onVis);
    return () => {
      cancelAnimationFrame(raf);
      window.clearInterval(bgVad);
      document.removeEventListener('visibilitychange', onVis);
      orb?.dispose();
    };
  }, [finishUtterance, startRecorder, stopRecorder, settings.orb]);

  // ------------------------------------------------------------------- view
  const accent = ACCENTS[settings.accent].c;
  const listening = !!streamRef.current && phase !== 'idle';
  const statusText = {
    idle: 'Standby',
    listening:
      settings.wakeWord && now.getTime() >= awakeUntil
        ? 'Listening for “Moxa”'
        : settings.wakeWord
          ? `Listening · follow-up ${Math.max(0, Math.ceil((awakeUntil - now.getTime()) / 1000))}s`
          : 'Listening',
    thinking: 'Processing',
    speaking: 'Speaking',
  }[phase];

  return (
    <div className={`jv jv-${phase} jv-look-${look}`} style={{ '--acc': accent } as React.CSSProperties}>
      {look === 'humanoid' && (
        <div className="jv-humanoid" aria-hidden>
          <iframe ref={humanoidRef} src={`${humanoidOrigin}/sentinel/index.html`} title="Moxa humanoid" tabIndex={-1}
            sandbox="allow-scripts" />
        </div>
      )}
      <style>{CSS}</style>
      <div className="jv-grid" aria-hidden />
      <div className="jv-splash" aria-hidden>
        <div className="jv-brand">M·O·X·A</div>
        <div className="jv-sub">by Bikash Talukder · Online + Local Offline</div>
        <div className="jv-sub jv-url">{REPO}</div>
      </div>

      <header className="jv-top">
        <div>
          <div className="jv-brand">M·O·X·A</div>
          <div className="jv-sub">
            Voice interface · {brainStatus === 'omniroute' ? 'Online (OmniRoute) + Local Backup' : brainStatus === 'openrouter' ? 'Online (OpenRouter) + Local Backup' : 'Local Offline Ready'}
          </div>
          <a className="jv-credit" href={`https://${REPO}`} target="_blank" rel="noopener noreferrer">
            Moxa · {REPO}
          </a>
        </div>
        <div className="jv-top-right">
          <div className="jv-clock" aria-label="Current time">
            <span>{now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span>
            <small>{now.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' })}</small>
          </div>
          <button className="jv-icon" onClick={openActions} aria-label="Activity log" title="Everything Moxa did">
            <History size={18} />
          </button>
          <button className="jv-icon" onClick={() => setShowSettings(true)} aria-label="Settings">
            <Settings2 size={18} />
          </button>
          <button
            className="jv-icon"
            onClick={() => {
              shutdown();
              navigate('/');
            }}
            aria-label="Exit voice mode (Esc)"
          >
            <X size={18} />
          </button>
        </div>
      </header>

      <main className="jv-stage">
        <aside className={`jv-panel jv-log ${folded.log ? 'jv-folded' : ''}`} aria-label="Transcript">
          <div className="jv-panel-head">
            <button className="jv-fold" onClick={() => fold('log')} aria-expanded={!folded.log}>
              <h2>
                Transcript
                {log.some((l) => l.role !== 'system') && (
                  <span className="jv-ctx-badge" title={`Model keeps the latest ${HISTORY_LIMIT} messages in context`}>
                    {Math.min(log.filter((l) => l.role !== 'system').length, HISTORY_LIMIT)}/{HISTORY_LIMIT}
                  </span>
                )}
              </h2>
              <span aria-hidden>{folded.log ? '▸' : '▾'}</span>
            </button>
            {log.some((l) => l.role !== 'system') && (
              <button
                type="button"
                className="jv-clear-btn"
                onClick={clearHistory}
                aria-label="Clear transcript and model history"
                title="Clear transcript & reset model context"
              >
                <Trash2 size={14} />
              </button>
            )}
          </div>
          <div ref={logRef} className="jv-log-body" aria-live="polite" hidden={folded.log}>
            {!log.some((l) => l.role !== 'system') && <p className="jv-hint">Press Space or tap the core, then speak. You can also type below.</p>}
            {log.map((l, i) => l.role !== 'system' && (
              <p key={i} className={`jv-line jv-${l.role}`}>
                <b>{l.role === 'user' ? 'You' : l.role === 'ultron' ? 'Moxa' : 'System'}</b>
                {l.text || <span className="jv-dots" aria-label="thinking">···</span>}
              </p>
            ))}
          </div>
        </aside>

        <div className="jv-core-wrap">
          <button className="jv-core" onClick={onCore} aria-label={phase === 'idle' ? 'Start listening' : phase === 'listening' ? 'Stop listening' : 'Interrupt'}>
            <svg viewBox="0 0 400 400" className="jv-rings" aria-hidden>
              <g className="r1"><circle cx="200" cy="200" r="192" strokeWidth="9" strokeDasharray="1.4 5.3" opacity=".55" /></g>
              <g className="r1"><circle cx="200" cy="200" r="192" strokeWidth="16" strokeDasharray="2.5 98" /></g>
              <g className="r2"><circle cx="200" cy="200" r="172" strokeWidth="2.5" strokeDasharray="290 70" /></g>
              <g className="r3"><circle cx="200" cy="200" r="156" strokeWidth="7" strokeDasharray="38 13" opacity=".3" /></g>
              <g className="r4"><circle cx="200" cy="200" r="140" strokeWidth="1.5" strokeDasharray="210 230" /></g>
              <g className="r5"><circle cx="200" cy="200" r="124" strokeWidth="3" strokeDasharray="60 120" opacity=".8" /></g>
              <circle cx="200" cy="200" r="112" strokeWidth="1" opacity=".5" />
              <g className="jv-spin"><circle cx="200" cy="200" r="132" strokeWidth="4" strokeDasharray="90 740" /></g>
            </svg>
            {/* remounted when the orb style changes: a canvas keeps its first context type */}
            <canvas key={settings.orb} ref={canvasRef} className="jv-canvas" />
          </button>
          <div className="jv-status" role="status">
            <span className="jv-dot" />
            {statusText}
          </div>
          <p className="jv-live" aria-live="polite">{heardLive && `“${heardLive}”`}</p>
        </div>

        <aside className={`jv-panel jv-sys ${folded.sys ? 'jv-folded' : ''}`} aria-label="System status">
          <button className="jv-fold" onClick={() => fold('sys')} aria-expanded={!folded.sys}>
            <h2>System</h2><span aria-hidden>{folded.sys ? '▸' : '▾'}</span>
          </button>
          <div hidden={folded.sys}>
          <dl>
            <dt>Brain</dt>
            <dd>
              {settings.model === 'ultron-free'
                ? brainStatus === 'omniroute'
                  ? 'OmniRoute · cloud'
                  : brainStatus === 'openrouter'
                    ? `OpenRouter · ${openRouterModel.split('/').pop() || 'cloud'}`
                    : brainStatus === 'local_fallback'
                      ? `Local · ${localModelName || 'Ollama'}`
                      : localModelName
                        ? `Local · ${localModelName}`
                        : 'Connecting…'
                : `Local · ${localModelName || 'Ollama'}`}
            </dd>
            <dt>Ears</dt>
            <dd>{settings.ears === 'browser' ? `Browser · ${settings.lang}` : 'Whisper · local'}</dd>
            <dt>Voice</dt>
            <dd>
              {activeVoiceMeta ||
                (settings.engine === 'moxa-auto'
                  ? elevenLabsReady
                    ? `ElevenLabs · ${settings.elevenLabsVoice}`
                    : `Brian · Natural Male`
                  : settings.engine === 'elevenlabs'
                    ? `ElevenLabs · ${settings.elevenLabsVoice}`
                    : settings.engine === 'edge'
                      ? settings.onlineVoice.replace(/^en-[A-Z]{2}-|Neural$/g, '')
                      : settings.engine === 'moxa-local'
                        ? `MLX · ${settings.localVoice}`
                        : settings.engine === 'browser'
                          ? pickBrowserVoice(settings.browserVoice)?.name.replace(/^Microsoft /, '') || 'Browser Male'
                          : `Kokoro · ${settings.kokoroVoice}`)}
            </dd>
          </dl>
          {bounty.active && (
            <>
              <h2 className="jv-sub-h">Bug bounty · {bounty.active}</h2>
              <div className="jv-sev-row">
                {(['critical', 'high', 'medium', 'low', 'info'] as const)
                  .filter((s) => bounty.counts?.[s])
                  .map((s) => (
                    <span key={s} className={`jv-sev jv-sev-${s}`}>{bounty.counts![s]} {s}</span>
                  ))}
                {!bounty.findings?.length && <span className="jv-hint">No findings yet</span>}
              </div>
              <ul className="jv-finds">
                {(bounty.findings ?? []).slice(0, 8).map((f, i) => (
                  <li key={i} className="jv-find">
                    <span className={`jv-sev-dot jv-sev-${f.severity}`} aria-label={f.severity} />
                    <span className="jv-find-title">{f.title}</span>
                    <span className="jv-find-target">{f.target}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
          </div>
        </aside>
      </main>

      <form className="jv-bar" onSubmit={sendTyped}>
        <button type="button" className={`jv-mic ${listening ? 'on' : ''}`} onClick={onCore} aria-label={listening ? 'Stop listening' : 'Start listening'}>
          {phase === 'speaking' || phase === 'thinking' ? <Square size={18} /> : listening ? <Mic size={20} /> : <MicOff size={20} />}
        </button>
        <label className="sr-only" htmlFor="jv-input">Message Moxa</label>
        <input id="jv-input" value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Type a command for Moxa…" autoComplete="off" />
        <button type="submit" className="jv-icon" aria-label="Send" disabled={!draft.trim()}>
          <Send size={18} />
        </button>
      </form>

      {actions && (
        <div className="jv-scrim" onClick={() => setActions(null)}>
          <aside className="jv-drawer jv-actions" role="dialog" aria-label="Activity log" onClick={(e) => e.stopPropagation()}>
            <div className="jv-drawer-head">
              <h2>Activity</h2>
              <div className="jv-drawer-actions">
                {actions.length > 0 && (
                  <button
                    type="button"
                    className="jv-icon"
                    onClick={clearActivityLog}
                    aria-label="Clear activity history"
                    title="Delete all activity history"
                  >
                    <Trash2 size={16} />
                  </button>
                )}
                <button className="jv-icon" onClick={() => setActions(null)} aria-label="Close activity log">
                  <X size={18} />
                </button>
              </div>
            </div>
            <p className="jv-hint">Every tool Moxa used, newest first. Secrets and codes are hidden.</p>
            {actions.length === 0 && <p className="jv-hint">Nothing yet.</p>}
            <ol>
              {actions.map((a, i) => (
                <li key={i}>
                  <div>
                    <b>{a.tool}</b>
                    <time>
                      {new Date(a.ts * 1000).toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })} · {a.channel}
                    </time>
                  </div>
                  {a.args !== '{}' && <code>{a.args}</code>}
                  <span>{a.result}</span>
                </li>
              ))}
            </ol>
          </aside>
        </div>
      )}

      {tour !== null && <MoxaTour key={tour} start={tour} onClose={closeTour} />}
      {showSettings && (
        <div className="jv-scrim" onClick={() => setShowSettings(false)}>
          <aside className="jv-drawer" role="dialog" aria-label="Moxa settings" onClick={(e) => e.stopPropagation()}>
            <div className="jv-drawer-head">
              <h2>Settings</h2>
              <button className="jv-icon" onClick={() => setShowSettings(false)} aria-label="Close settings">
                <X size={18} />
              </button>
            </div>

            <fieldset>
              <legend>Theme</legend>
              <div className="jv-swatches">
                {(Object.keys(ACCENTS) as Accent[]).map((k) => (
                  <button
                    key={k}
                    className={settings.accent === k ? 'on' : ''}
                    style={{ '--sw': ACCENTS[k].c } as React.CSSProperties}
                    onClick={() => update({ accent: k })}
                    aria-label={ACCENTS[k].label}
                    aria-pressed={settings.accent === k}
                  />
                ))}
              </div>
            </fieldset>

            <label>
              Look
              <select value={look} onChange={(e) => setLook(e.target.value as Look)}>
                <option value="orb">Orb</option>
                <option value="humanoid">Humanoid (Sentinel hologram, full screen)</option>
              </select>
            </label>

            <label>
              Core
              <select value={settings.orb} onChange={(e) => update({ orb: e.target.value as Settings['orb'] })}>
                <option value="neural">Neural orb (warm cocoa & caramel cloud)</option>
                <option value="classic">Classic web (lighter, no WebGL)</option>
              </select>
            </label>

            <label>
              Brain
              <select value={settings.model} onChange={(e) => update({ model: e.target.value as Settings['model'] })}>
                <option value="ultron-free">Online first (OmniRoute / OpenRouter → local {localModelName || 'Ollama'})</option>
                <option value={LOCAL_MODEL_KEY}>Local offline only (Ollama {localModelName || 'local'})</option>
              </select>
            </label>

            <label>
              Speech recognition
              <select value={settings.ears} onChange={(e) => update({ ears: e.target.value as Settings['ears'] })}>
                <option value="browser">Instant (browser live captions)</option>
                <option value="whisper">Private (local Faster-Whisper small.en)</option>
              </select>
            </label>

            <label>
              Language you speak
              <select value={settings.lang} onChange={(e) => update({ lang: e.target.value as Settings['lang'] })}>
                <option value="en-US">English (US)</option>
                <option value="en-GB">English (UK)</option>
                <option value="en-IN">English (India)</option>
                <option value="hi-IN">Hindi (Moxa replies in Hindi)</option>
              </select>
            </label>

            <label>
              Voice engine (Natural Male only)
              <select value={settings.engine} onChange={(e) => update({ engine: e.target.value as Settings['engine'] })}>
                <option value="moxa-auto">Auto Natural Male (Brian / ElevenLabs → Local MLX Ryan)</option>
                <option value="edge">Clean Edge Neural Male (Free, Zero Robotic FX)</option>
                <option value="elevenlabs">ElevenLabs Studio Male {elevenLabsReady ? '(Key Active)' : '(Needs Key)'}</option>
                <option value="moxa-local">Local Apple Silicon MLX Male (100% Offline)</option>
                <option value="kokoro">Local Kokoro CPU Male (100% Offline)</option>
                <option value="browser">Browser Male Voice (Instant)</option>
              </select>
            </label>

            {settings.engine === 'browser' ? (
              <label>
                Male Voice
                <select value={settings.browserVoice} onChange={(e) => update({ browserVoice: e.target.value })}>
                  <option value="">Auto (best male voice)</option>
                  {maleBrowserVoices(voices).map((v) => (
                    <option key={v.name} value={v.name}>
                      {v.name.replace(/^Microsoft /, '')} · {v.lang}
                    </option>
                  ))}
                </select>
              </label>
            ) : settings.engine === 'kokoro' ? (
              <label>
                Kokoro Male Voice
                <select value={settings.kokoroVoice} onChange={(e) => update({ kokoroVoice: e.target.value })}>
                  {KOKORO_VOICES.map(([id, name]) => (
                    <option key={id} value={id}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
            ) : settings.engine === 'moxa-local' ? (
              <label>
                Local MLX Male Voice (Offline)
                <select value={settings.localVoice} onChange={(e) => update({ localVoice: e.target.value })}>
                  {MLX_MALE_VOICES.map(([id, name]) => (
                    <option key={id} value={id}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
            ) : settings.engine === 'elevenlabs' ? (
              <label>
                ElevenLabs Male Voice
                <select value={settings.elevenLabsVoice} onChange={(e) => update({ elevenLabsVoice: e.target.value })}>
                  {ELEVENLABS_MALE_VOICES.map(([id, name]) => (
                    <option key={id} value={id}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
            ) : (
              <label>
                Online Natural Male Voice (Zero FX)
                <select value={settings.onlineVoice} onChange={(e) => update({ onlineVoice: e.target.value })}>
                  {EDGE_MALE_VOICES.map(([id, name]) => (
                    <option key={id} value={id}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
            )}

            <label>
              Speaking speed <output>{settings.rate.toFixed(2)}×</output>
              <input type="range" min="0.7" max="1.5" step="0.05" value={settings.rate} onChange={(e) => update({ rate: Number(e.target.value) })} />
            </label>

            <label>
              Replies
              <select value={settings.replyStyle} onChange={(e) => update({ replyStyle: e.target.value as Settings['replyStyle'] })}>
                <option value="short">Short and snappy</option>
                <option value="detailed">Detailed</option>
              </select>
            </label>

            <label>
              Moxa calls you
              <input value={settings.callMe} onChange={(e) => update({ callMe: e.target.value })} placeholder="Boss / Sir / Name" />
            </label>

            <label>
              Created by (stays on this machine)
              <input value={settings.creator} onChange={(e) => update({ creator: e.target.value })} placeholder="Your name" />
            </label>

            <label>
              Pause before Moxa answers <output>{(settings.pauseMs / 1000).toFixed(1)} s</output>
              <input type="range" min="800" max="3000" step="100" value={settings.pauseMs} onChange={(e) => update({ pauseMs: Number(e.target.value) })} />
            </label>

            <label className="jv-check">
              <input type="checkbox" checked={settings.bargeIn} onChange={(e) => update({ bargeIn: e.target.checked })} />
              Interrupt Moxa by talking over it (best with headphones)
            </label>

            <label>
              Mic sensitivity <output>{['Noisy room', 'Low', 'Normal', 'High', 'Quiet room'][settings.sensitivity - 1]}</output>
              <input type="range" min="1" max="5" step="1" value={settings.sensitivity} onChange={(e) => update({ sensitivity: Number(e.target.value) })} />
            </label>

            <label className="jv-check">
              <input type="checkbox" checked={settings.wakeWord} onChange={(e) => update({ wakeWord: e.target.checked })} />
              Say “Moxa” to start (follow-ups within 30 s don’t need it)
            </label>

            <fieldset>
              <legend>Your voice</legend>
              <button className="jv-reset" onClick={() => (setShowSettings(false), setTour(VOICE))}>
                Record my voice
              </button>
              <button
                className="jv-reset"
                onClick={() => {
                  void fetch('/v1/moxa/voice', { method: 'DELETE', headers: authHeaders() })
                    .catch(() => undefined)
                    .then(() => {
                      setShowSettings(false);
                      say({
                        role: 'system',
                        text: 'Voice ID turned off — Moxa will now answer any voice.',
                      });
                    });
                }}
              >
                Turn off Voice ID (answer any voice)
              </button>
              <button
                className="jv-reset"
                onClick={() => {
                  // start fresh: delete the voiceprint, then record a new one
                  void fetch('/v1/moxa/voice', { method: 'DELETE', headers: authHeaders() })
                    .catch(() => undefined)
                    .then(() => (setShowSettings(false), setTour(VOICE)));
                }}
              >
                Reset my voice and start fresh
              </button>
            </fieldset>
            <button className="jv-reset" onClick={() => (clearHistory(), setShowSettings(false))}>
              Clear conversation history
            </button>
            <button className="jv-reset" onClick={() => (setShowSettings(false), setTour(0))}>
              Replay the setup tour
            </button>
            <button className="jv-reset" onClick={() => update(DEFAULTS)}>
              Reset to defaults
            </button>
          </aside>
        </div>
      )}
    </div>
  );
}

const CSS = `
/* Moxa Dark Chocolate & Warm Cream High-Contrast Theme (WCAG AAA text >= 11:1) */
.jv{--bg:#120906;--panel:rgba(36,20,12,.82);--panel-solid:#1e110a;--line:color-mix(in srgb,var(--acc) 42%,transparent);
  --text:#fff8f0;--muted:#e6cdb5;--heading:#f6c78e;--user-label:#d9bfa6;
  position:fixed;inset:0;display:flex;flex-direction:column;overflow:hidden;color:var(--text);
  background:radial-gradient(ellipse at 50% 44%,color-mix(in srgb,var(--acc) 16%,#2a170e) 0%,var(--bg) 56%,#090402 100%);
  font:450 15.5px/1.6 "Inter","SF Pro Text",-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
.jv *{box-sizing:border-box}
.jv-grid{position:absolute;inset:0;pointer-events:none;
  background-image:linear-gradient(color-mix(in srgb,var(--acc) 7%,transparent) 1px,transparent 1px),linear-gradient(90deg,color-mix(in srgb,var(--acc) 7%,transparent) 1px,transparent 1px);
  background-size:56px 56px;mask-image:radial-gradient(ellipse at center,#000 28%,transparent 76%)}
.jv-credit{display:block;margin-top:7px;font:500 11.5px/1.2 "SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace;letter-spacing:.07em;color:var(--muted);text-decoration:none;opacity:.92}
.jv-credit:hover{color:var(--heading);opacity:1}
.jv-splash{position:fixed;inset:0;z-index:30;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;background:var(--bg);pointer-events:none;animation:jv-splash 2.4s ease forwards}
.jv-splash .jv-brand{font-size:36px}
.jv-splash .jv-url{text-transform:none;letter-spacing:.1em}
@keyframes jv-splash{0%,75%{opacity:1}100%{opacity:0;visibility:hidden}}
@media (prefers-reduced-motion:reduce){.jv-splash{display:none}}
.jv-top{position:relative;display:flex;justify-content:space-between;align-items:center;padding:18px 26px}
.jv-brand{font:700 21px/1 "SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace;letter-spacing:.42em;color:var(--heading);text-shadow:0 0 18px color-mix(in srgb,var(--acc) 45%,transparent)}
.jv-sub{margin-top:6px;font:600 12px/1.2 "SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace;letter-spacing:.18em;text-transform:uppercase;color:var(--muted)}
.jv-top-right{display:flex;align-items:center;gap:10px}
.jv-clock{display:flex;flex-direction:column;align-items:flex-end;margin-right:10px;font-family:"SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace}
.jv-clock span{font-size:22px;font-weight:600;letter-spacing:.06em;color:var(--text)}
.jv-clock small{font-size:12px;font-weight:500;color:var(--muted);text-transform:uppercase;letter-spacing:.14em}
.jv-icon{display:grid;place-items:center;width:44px;height:44px;border:1px solid var(--line);border-radius:12px;background:rgba(36,20,12,.72);color:var(--text);cursor:pointer;transition:background .2s,border-color .2s,transform .15s}
.jv-icon:hover:not(:disabled){background:color-mix(in srgb,var(--acc) 22%,#2d190f);border-color:var(--heading);color:#fff}
.jv-icon:disabled{opacity:.42;cursor:default}
.jv button:focus-visible,.jv input:focus-visible,.jv select:focus-visible{outline:2px solid var(--heading);outline-offset:2px}
.jv-stage{position:relative;flex:1;min-height:0;display:grid;grid-template-columns:minmax(270px,1.08fr) auto minmax(260px,1fr);gap:24px;align-items:center;padding:0 26px}
.jv-panel{align-self:stretch;margin:12px 0;display:flex;flex-direction:column;min-height:0;padding:18px 20px;border:1px solid var(--line);border-radius:16px;background:var(--panel);backdrop-filter:blur(12px);box-shadow:0 14px 38px rgba(0,0,0,.52),inset 0 1px 0 rgba(255,244,230,.06);position:relative}
.jv-panel::before,.jv-panel::after{content:"";position:absolute;width:15px;height:15px;border-color:var(--heading);border-style:solid;opacity:.85}
.jv-panel::before{top:-1px;left:-1px;border-width:2px 0 0 2px;border-top-left-radius:16px}
.jv-panel::after{bottom:-1px;right:-1px;border-width:0 2px 2px 0;border-bottom-right-radius:16px}
.jv-panel h2{margin:0 0 12px;font:700 12px/1 "SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace;letter-spacing:.28em;text-transform:uppercase;color:var(--heading)}
.jv-log{max-height:calc(100vh - 190px)}
.jv-log-body{overflow-y:auto;display:flex;flex-direction:column;gap:14px;padding-right:6px;scrollbar-width:thin;scrollbar-color:var(--line) transparent}
.jv-line{margin:0;font-size:15.5px;line-height:1.62;color:var(--text);font-weight:450}
.jv-line b{display:block;margin-bottom:2px;font:700 11px/1.5 "SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace;letter-spacing:.2em;text-transform:uppercase;color:var(--user-label)}
.jv-ultron{padding-left:12px;border-left:2px solid color-mix(in srgb,var(--acc) 55%,transparent)}
.jv-ultron b{color:var(--heading)}
.jv-system{color:#f8d29c;font-size:13.5px}
.jv-hint{margin:0;color:var(--muted);font-size:14.5px;line-height:1.55}
.jv-dots{animation:jv-blink 1s steps(2) infinite}
.jv-sys{align-self:center;margin:0}
.jv-sub-h{margin-top:18px!important}
.jv-sys .jv-hint{grid-column:1/-1;text-align:left;white-space:normal;font-size:13.5px}
.jv-sys dl{display:grid;grid-template-columns:auto 1fr;gap:12px 16px;margin:0;font-size:14.5px}
.jv-sys dt{color:var(--muted);font:600 12px/1.6 "SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace;letter-spacing:.12em;text-transform:uppercase}
.jv-sys dd{margin:0;text-align:right;font-weight:500;color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jv-sev-row{display:flex;flex-wrap:wrap;gap:6px;margin:2px 0 10px}
.jv-sev{font:600 10.5px/1 "SF Mono","JetBrains Mono",ui-monospace,monospace;letter-spacing:.08em;text-transform:uppercase;padding:4px 7px;border-radius:6px;border:1px solid currentColor;white-space:nowrap}
.jv-finds{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:7px;max-height:200px;overflow-y:auto;scrollbar-width:thin;scrollbar-color:var(--line) transparent}
.jv-find{display:grid;grid-template-columns:10px 1fr auto;align-items:center;gap:8px;font-size:12.5px}
.jv-find-title{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jv-find-target{color:var(--muted);font:11.5px/1.4 "SF Mono","JetBrains Mono",ui-monospace,monospace;max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jv-sev-dot{width:9px;height:9px;border-radius:50%;background:currentColor;box-shadow:0 0 8px currentColor}
.jv-sev-critical{color:#ff6b5b}
.jv-sev-high{color:#ff9457}
.jv-sev-medium{color:#f5c15d}
.jv-sev-low{color:#f2df80}
.jv-sev-info{color:#a8d0e0}
.jv-core-wrap{display:flex;flex-direction:column;align-items:center;gap:14px}
.jv-core{position:relative;width:min(54vh,44vw,500px);aspect-ratio:1;padding:0;border:0;border-radius:50%;background:none;cursor:pointer}
.jv-rings{position:absolute;inset:0;width:100%;height:100%;fill:none;stroke:var(--acc);overflow:visible;filter:drop-shadow(0 0 7px color-mix(in srgb,var(--acc) 50%,transparent))}
.jv-rings g{transform-origin:200px 200px;will-change:transform}
.jv-canvas{position:absolute;inset:0;width:100%;height:100%}
.jv-humanoid{position:absolute;inset:0;z-index:0;pointer-events:none}
.jv-humanoid iframe{width:100%;height:100%;border:0;display:block}
.jv-look-humanoid .jv-grid{display:none}
.jv-look-humanoid .jv-core{display:none}
.jv-look-humanoid .jv-stage{grid-template-columns:minmax(220px,300px) 1fr minmax(220px,300px)}
.jv-look-humanoid .jv-core-wrap{align-self:end;margin-bottom:6px}
.jv-look-humanoid .jv-log{align-self:start}
.jv-look-humanoid{background:#0b0503;--panel:rgba(28,15,9,.62)}
.jv-top,.jv-stage,.jv-bar{z-index:1}
.jv-panel-head{display:flex;align-items:center;gap:8px;width:100%}
.jv-panel-head .jv-fold{flex:1;min-width:0}
.jv-panel .jv-panel-head + *{margin-top:14px}
.jv-ctx-badge{margin-left:8px;padding:2px 6px;border-radius:6px;border:1px solid var(--line);font:600 10px/1 "SF Mono","JetBrains Mono",ui-monospace,monospace;letter-spacing:.06em;color:var(--muted);vertical-align:middle}
.jv-clear-btn{display:grid;place-items:center;width:28px;height:28px;flex-shrink:0;border:1px solid var(--line);border-radius:8px;background:rgba(48,28,18,.65);color:var(--muted);cursor:pointer;transition:background .2s,color .2s,border-color .2s}
.jv-clear-btn:hover{background:rgba(168,56,42,.28);border-color:#ff8a7a;color:#fff}
.jv-drawer-actions{display:flex;align-items:center;gap:8px}
.jv-fold{display:flex;justify-content:space-between;align-items:center;width:100%;padding:0;border:0;background:none;color:var(--heading);cursor:pointer;font:inherit}
.jv-fold h2{margin:0!important}
.jv-panel .jv-fold + *{margin-top:14px}
.jv-folded{align-self:start!important;padding:12px 16px}
.r1{animation:jv-rot 120s linear infinite}
.r2{animation:jv-rot 40s linear infinite reverse}
.r3{animation:jv-rot 70s linear infinite}
.r4{animation:jv-rot 22s linear infinite reverse}
.r5{animation:jv-rot 30s linear infinite}
.jv-spin{opacity:0;transition:opacity .3s}
.jv-thinking .jv-spin{opacity:1;animation:jv-rot 1.1s linear infinite}
.jv-thinking .r2,.jv-thinking .r4{animation-duration:6s}
.jv-idle .jv-rings{opacity:.18}
.jv-rings{transition:opacity .4s;opacity:.32}
.jv-status{display:flex;align-items:center;gap:10px;font:700 13px/1 "SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace;letter-spacing:.32em;text-transform:uppercase;color:var(--heading)}
.jv-live{min-height:1.6em;max-width:min(560px,80vw);margin:0;text-align:center;font-size:17px;font-weight:500;color:var(--text)}
.jv-dot{width:9px;height:9px;border-radius:50%;background:var(--heading);box-shadow:0 0 12px var(--acc)}
.jv-listening .jv-dot,.jv-speaking .jv-dot{animation:jv-blink 1.2s ease-in-out infinite}
.jv-bar{position:relative;display:flex;gap:10px;align-items:center;width:min(760px,calc(100% - 32px));margin:0 auto 22px;padding:8px 10px;border:1.5px solid var(--line);border-radius:16px;background:rgba(34,19,12,.92);backdrop-filter:blur(12px);box-shadow:0 10px 30px rgba(0,0,0,.5)}
.jv-bar input{flex:1;min-width:0;height:44px;padding:0 12px;border:0;background:transparent;color:var(--text);font:500 16px/1.2 inherit}
.jv-bar input::placeholder{color:#d2b69b;opacity:1}
.jv-bar input:focus-visible{outline:none}
.jv-bar:focus-within{border-color:var(--heading);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 22%,transparent),0 10px 30px rgba(0,0,0,.55)}
.jv-mic{display:grid;place-items:center;width:48px;height:48px;border-radius:12px;border:1px solid var(--line);background:rgba(48,28,18,.8);color:var(--text);cursor:pointer;transition:all .2s}
.jv-mic.on{background:var(--acc);color:#140a05;border-color:var(--heading);box-shadow:0 0 18px color-mix(in srgb,var(--acc) 55%,transparent)}
.jv-scrim{position:fixed;inset:0;background:rgba(8,4,2,.68);display:flex;justify-content:flex-end;z-index:10;animation:jv-fade .2s ease-out}
.jv-drawer{width:min(400px,100%);height:100%;overflow-y:auto;display:flex;flex-direction:column;gap:18px;padding:22px 24px;background:#1a0e08;border-left:1px solid var(--line);box-shadow:-12px 0 40px rgba(0,0,0,.65);animation:jv-slide .25s ease-out}
.jv-drawer-head{display:flex;justify-content:space-between;align-items:center}
.jv-actions{width:min(520px,100%)}
.jv-actions ol{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:10px}
.jv-actions li{display:flex;flex-direction:column;gap:4px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:#24140c;font-size:13.5px;line-height:1.5;color:var(--muted);overflow-wrap:anywhere}
.jv-actions li div{display:flex;justify-content:space-between;gap:8px}
.jv-actions b{color:var(--heading);font-weight:600}
.jv-actions time{font-size:12px;color:var(--muted)}
.jv-actions code{font:12.5px/1.45 "SF Mono","JetBrains Mono",ui-monospace,monospace;color:var(--text)}
.jv-drawer h2{margin:0;font:700 13px/1 "SF Mono","JetBrains Mono","Cascadia Mono",ui-monospace,monospace;letter-spacing:.28em;text-transform:uppercase;color:var(--heading)}
.jv-drawer label,.jv-drawer fieldset{display:flex;flex-direction:column;gap:8px;margin:0;padding:0;border:0;font-size:14px;font-weight:500;color:var(--muted)}
.jv-drawer legend{margin-bottom:8px;color:var(--heading);font-weight:600}
.jv-drawer output{float:right;color:var(--text);font-weight:600}
.jv-drawer select,.jv-drawer label>input:not([type]){height:44px;padding:0 12px;border:1px solid var(--line);border-radius:10px;background:#29170e;color:var(--text);font-size:14.5px;font-weight:500}
.jv-drawer input[type=range]{accent-color:var(--acc);height:28px}
.jv-check{flex-direction:row!important;align-items:center;gap:12px!important;min-height:44px;color:var(--text)!important}
.jv-check input{width:20px;height:20px;accent-color:var(--acc)}
.jv-swatches{display:flex;flex-wrap:wrap;gap:10px}
.jv-swatches button{width:40px;height:40px;border-radius:50%;border:2px solid rgba(255,248,240,.22);background:var(--sw);cursor:pointer;box-shadow:0 0 12px color-mix(in srgb,var(--sw) 45%,transparent)}
.jv-swatches button.on{border-color:#fff8f0;transform:scale(1.06)}
.jv-reset{height:44px;border:1px solid var(--line);border-radius:10px;background:#26150d;color:var(--text);font-weight:500;cursor:pointer}
.jv-reset:hover{color:#fff;border-color:var(--heading);background:#331c11}
.jv-tour-scrim{justify-content:center;align-items:center;z-index:20;background:rgba(8,4,2,.76)}
.jv-tour{width:min(560px,calc(100% - 32px));max-height:calc(100% - 48px);overflow-y:auto;gap:12px;padding:24px 28px;font-size:15px;line-height:1.6;color:var(--text);background:#1b0f09}
.jv-tour h2{margin:0;font:700 15px/1.2 "SF Mono","JetBrains Mono",ui-monospace,monospace;letter-spacing:.24em;text-transform:uppercase;color:var(--heading)}
.jv-tour p,.jv-tour ul{margin:0;color:var(--muted)}
.jv-tour ul{padding-left:20px;display:flex;flex-direction:column;gap:6px}
.jv-tour b{color:var(--text)}
.jv-tour kbd{padding:2px 7px;border:1px solid var(--line);border-radius:5px;background:#2a170e;color:var(--text);font:12px "SF Mono","JetBrains Mono",ui-monospace,monospace}
.jv-tour-dots{display:flex;gap:6px}
.jv-tour-dots span{width:24px;height:4px;border-radius:2px;background:var(--line)}
.jv-tour-dots .done{background:color-mix(in srgb,var(--acc) 60%,transparent)}
.jv-tour-dots .on{background:var(--heading)}
.jv-tour-count{color:var(--muted);font-size:12.5px;letter-spacing:.08em}
.jv-tour-foot{display:flex;gap:10px;margin-top:8px}
.jv-tour-foot span{flex:1}
.jv-tour .jv-reset{padding:0 18px}
.jv-go{border-color:var(--heading)!important;color:#140a05!important;background:var(--acc)!important;font-weight:600!important}
.jv-go:disabled{opacity:.4;cursor:default}
.jv-skills{margin:0;display:flex;flex-direction:column;gap:8px}
.jv-skills div{display:grid;grid-template-columns:130px 1fr;gap:12px}
.jv-skills dt{color:var(--heading);font:700 12px/1.6 "SF Mono","JetBrains Mono",ui-monospace,monospace;letter-spacing:.06em;text-transform:uppercase}
.jv-skills dd{margin:0;color:var(--muted);font-size:14px;line-height:1.5}
.jv-skills small{display:block;color:var(--text);font-size:13.5px}
.jv-voice{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
.jv-voice li{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:#24140c}
.jv-voice li.next{border-color:color-mix(in srgb,var(--acc) 70%,transparent)}
.jv-voice li.rec{border-color:var(--heading);box-shadow:0 0 16px color-mix(in srgb,var(--acc) 40%,transparent)}
.jv-voice li.ok .jv-icon{color:#7ee0a0}
.jv-voice-line{flex:1;min-width:0;color:var(--text)}
.jv-voice-rec{width:100%;color:var(--heading);animation:jv-blink 1s infinite}
.jv-voice-actions{display:flex;gap:10px}
.jv-voice-status{min-height:1.5em;color:var(--text)!important}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
@keyframes jv-rot{to{transform:rotate(360deg)}}
@keyframes jv-blink{50%{opacity:.35}}
@keyframes jv-fade{from{opacity:0}}
@keyframes jv-slide{from{transform:translateX(30px);opacity:0}}
@media (max-width:1023px){
  .jv-stage{grid-template-columns:1fr;grid-template-rows:auto 1fr;padding:0 16px;gap:8px}
  .jv-sys{display:none}
  .jv-log{order:2;max-height:28vh;margin:0}
  .jv-core{width:min(70vw,46vh)}
  .jv-clock{display:none}
}
@media (prefers-reduced-motion:reduce){
  .jv-rings g,.jv-dots,.jv-dot{animation:none!important}
  .jv-scrim,.jv-drawer{animation:none}
}
`;
