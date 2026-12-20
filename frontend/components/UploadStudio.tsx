"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { absoluteUrl, getJob, MAX_UPLOAD_BYTES, readDuration, startDub, warmUp } from "@/lib/api";
import { costFor, refund, spend, toMinutes, useCredits } from "@/lib/credits";
import { scrollToTarget } from "@/lib/smoothScroll";
import EqualizerLoader from "./EqualizerLoader";
import LanguageSelect from "./LanguageSelect";

// One phrase per 10% of the dub, in order.
const PHRASES = [
  "Warming up the studio. This may take a while, grab a coffee ☕",
  "Listening closely to every word you said 🎧",
  "Working out who is who, so everyone gets their own voice 🎭",
  "Writing the lines the way people really talk ✍️",
  "Keeping names and English words exactly as they are 🔤",
  "Halfway there. Stretch your legs, we are still cooking 🔥",
  "Recording the new voices, one line at a time 🎙️",
  "Fitting every line to your video's timing ⏱️",
  "Mixing the new voices over your original music 🎶",
  "Final polish, almost ready 🎬",
];

/**
 * Progress that never looks frozen. It follows the server's number, but between updates
 * (a long stage can sit at one value for minutes) it creeps forward slowly, never past
 * the next few percent and never backwards. Resets when `key` changes.
 */
function useSmoothProgress(real: number, active: boolean, key: string) {
  const [shown, setShown] = useState(real);
  const realRef = useRef(real);
  realRef.current = real;

  useEffect(() => { setShown(real); /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [key]);
  useEffect(() => {
    if (!active) return;
    const t = window.setInterval(() => {
      setShown((s) => {
        const r = realRef.current;
        if (s < r) return Math.min(r, s + Math.max(0.5, (r - s) * 0.35));
        const cap = Math.min(97, r + 8);
        return s + Math.max(0, (cap - s) * 0.025);
      });
    }, 500);
    return () => window.clearInterval(t);
  }, [active]);
  return shown;
}

// The dub runs in these steps, in order. The server's progress number says which one is current.
const STEPS = [
  "Upload your video",
  "Extract the audio and split the voices from the music",
  "Listen and transcribe, in short pieces",
  "Write the dub in your language",
  "Record each voice, line by line",
  "Mix with your original music",
  "Merge into your video",
];
const STEP_STARTS = [30, 38, 45, 71, 88]; // server progress where steps 2..6 begin (step 1 is everything before 30)
const currentStep = (progress: number) => 1 + STEP_STARTS.filter((n) => progress >= n).length;

type Phase =
  | { kind: "idle"; error?: string }
  | { kind: "ready"; file: File; seconds: number }
  | { kind: "uploading"; file: File; fraction: number; waking?: boolean }
  | { kind: "processing"; name: string; stage: string; progress: number }
  | { kind: "done"; name: string; url: string }
  | { kind: "failed"; message: string };

const JOB_KEY = "echofy.job.v1";
interface SavedJob { id: string; cost: number; name: string }
const saveJob = (j: SavedJob | null) => {
  try { j ? localStorage.setItem(JOB_KEY, JSON.stringify(j)) : localStorage.removeItem(JOB_KEY); } catch { /* ignore */ }
};
const loadJob = (): SavedJob | null => {
  try { const r = localStorage.getItem(JOB_KEY); return r ? JSON.parse(r) : null; } catch { return null; }
};
const fmtTime = (s: number) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

/** Saves the dub to the device. Falls back to opening the file when the browser blocks the fetch. */
async function saveVideo(url: string, source: string) {
  const name = `${source.replace(/\.[^.]+$/, "") || "video"}-dubbed.mp4`;
  try {
    const blob = await (await fetch(url)).blob();
    const href = URL.createObjectURL(blob);
    const a = Object.assign(document.createElement("a"), { href, download: name });
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(href), 10000);
  } catch {
    window.open(url, "_blank", "noopener");
  }
}

export default function UploadStudio() {
  const credits = useCredits();
  const [phase, setPhase] = useState<Phase>({ kind: "idle" });
  const [language, setLanguage] = useState("hindi");
  const [dragging, setDragging] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const pollRef = useRef<number | null>(null);
  const outputRef = useRef<HTMLDivElement>(null);

  const stopPoll = () => { if (pollRef.current) { window.clearInterval(pollRef.current); pollRef.current = null; } };

  const poll = useCallback((job: SavedJob) => {
    stopPoll();
    let misses = 0;
    const tick = async () => {
      try {
        const s = await getJob(job.id);
        misses = 0;
        if (s.status === "completed" && s.download_url) {
          stopPoll(); saveJob(null);
          setPhase({ kind: "done", name: job.name, url: absoluteUrl(s.download_url) });
        } else if (s.status === "failed") {
          stopPoll(); saveJob(null); refund(job.cost);
          setPhase({ kind: "failed", message: s.error || "The dub failed on the server. Your credits were returned." });
        } else {
          setPhase({ kind: "processing", name: job.name, stage: s.stage || "Queued", progress: s.progress ?? 0 });
        }
      } catch {
        if (++misses >= 6) {
          stopPoll();
          setPhase({ kind: "failed", message: "Lost contact with the server. Reload the page to check this job again." });
        }
      }
    };
    tick();
    pollRef.current = window.setInterval(tick, 2500);
  }, []);

  useEffect(() => { warmUp(); }, []);

  useEffect(() => {
    const saved = loadJob();
    if (saved) { setPhase({ kind: "processing", name: saved.name, stage: "Reconnecting", progress: 0 }); poll(saved); }
    return stopPoll;
  }, [poll]);

  const pick = async (file: File | undefined | null) => {
    if (!file) return;
    if (!file.type.startsWith("video/")) return setPhase({ kind: "idle", error: "Choose an MP4 video." });
    if (file.size > MAX_UPLOAD_BYTES) return setPhase({ kind: "idle", error: "That file is over 800 MB. Trim it and try again." });
    try { setPhase({ kind: "ready", file, seconds: await readDuration(file) }); }
    catch (e) { setPhase({ kind: "idle", error: (e as Error).message }); }
  };

  const cost = phase.kind === "ready" ? costFor(phase.seconds) : 0;
  const short = phase.kind === "ready" && cost > credits;

  const start = async () => {
    if (phase.kind !== "ready" || short) return;
    const { file } = phase;
    setPhase({ kind: "uploading", file, fraction: 0 });
    try {
      const id = await startDub(
        file,
        language,
        (fraction) => setPhase((p) => ({ kind: "uploading", file, fraction, waking: p.kind === "uploading" ? p.waking : false })),
        (waking) => setPhase((p) => ({ kind: "uploading", file, fraction: p.kind === "uploading" ? p.fraction : 0, waking })),
      );
      if (!spend(cost)) throw new Error("Not enough credits.");
      const job = { id, cost, name: file.name };
      saveJob(job);
      poll(job);
    } catch (e) {
      setPhase({ kind: "failed", message: (e as Error).message });
    }
  };

  const reset = () => { stopPoll(); saveJob(null); setPhase({ kind: "idle" }); if (inputRef.current) inputRef.current.value = ""; };

  const busy = phase.kind === "uploading" || phase.kind === "processing";
  const realPct = phase.kind === "uploading" ? phase.fraction * 100 : phase.kind === "processing" ? phase.progress : 0;
  const shownPct = useSmoothProgress(realPct, phase.kind === "processing", phase.kind === "processing" ? phase.name : phase.kind);
  const pct = Math.round(phase.kind === "processing" ? shownPct : realPct);
  const stageText =
    phase.kind === "uploading"
      ? phase.waking ? "Waking the studio. This can take up to a minute."
        : phase.fraction >= 1 ? "Upload complete. Starting your dub." : `Uploading ${pct}%`
      : phase.kind === "processing" ? phase.stage : "";

  // Bring the finished video into view once it appears below the upload card.
  const finished = phase.kind === "done";
  useEffect(() => {
    if (finished) window.setTimeout(() => scrollToTarget("#result"), 250);
  }, [finished]);

  return (
    <section className="upload" id="dub">
      <div className="smoke" aria-hidden="true" />
      <h2 className="grad-title">Ready to Go Global</h2>

      <div className="up-card">
        {phase.kind === "idle" && (
          <div
            className={`drop${dragging ? " is-drag" : ""}`}
            onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
            onDragLeave={() => setDragging(false)}
            onDrop={(e) => { e.preventDefault(); setDragging(false); pick(e.dataTransfer.files?.[0]); }}
          >
            <i className="vf vf-tl" /><i className="vf vf-tr" /><i className="vf vf-bl" /><i className="vf vf-br" />
            <p className="drop-title">Drop your MP4 here</p>
            <button type="button" className="btn-ghost" onClick={() => inputRef.current?.click()}>Choose a video</button>
            <p className="note">{phase.error ?? "MP4 up to 800 MB"}</p>
          </div>
        )}

        {phase.kind === "ready" && (
          <div className="ready">
            <p className="file" title={phase.file.name}>{phase.file.name}</p>
            <p className="note">{fmtTime(phase.seconds)} long · {(phase.file.size / 1048576).toFixed(1)} MB</p>
            {phase.seconds > 60 && (
              <p className="note">
                Long video: it is dubbed step by step, in short pieces of about 10 seconds of speech. You can follow each step once it starts.
              </p>
            )}
            <LanguageSelect value={language} onChange={setLanguage} disabled={short} />
            <p className="note">Speakers are detected automatically, and each gets their own voice.</p>
            <button type="button" className="btn-grad" onClick={start} disabled={short}>let&rsquo;s dub it</button>
            <p className="note">
              {short
                ? `You have ${toMinutes(credits)} min and this video needs ${toMinutes(cost)} min.`
                : `This video uses ${toMinutes(cost)} min (${cost} credits, 1 per second). You have ${toMinutes(credits)} min.`}
            </p>
            <button type="button" className="link" onClick={reset}>Choose another video</button>
          </div>
        )}

        {busy && (
          <div className="busy">
            {phase.kind === "processing"
              ? <EqualizerLoader phrases={PHRASES} progress={pct / 100} showPercent />
              : <EqualizerLoader caption={phase.kind === "uploading" && phase.waking ? "Waking the studio..." : "Uploading your video..."} progress={pct / 100} showPercent />}
            <p className="note" role="status">{stageText}</p>
            <ol className="steps">
              {STEPS.map((label, i) => {
                const now = phase.kind === "uploading" ? 0 : currentStep(phase.progress);
                return (
                  <li key={label} className={i < now ? "done" : i === now ? "now" : ""}>
                    {label}
                    {i === now && phase.kind === "processing" && <small>{phase.stage}</small>}
                  </li>
                );
              })}
            </ol>
          </div>
        )}

        {phase.kind === "failed" && (
          <div className="ready">
            <p className="drop-title">That didn&rsquo;t finish</p>
            <p className="note" role="alert">{phase.message}</p>
            <button type="button" className="btn-ghost" onClick={reset}>Try again</button>
          </div>
        )}

        {phase.kind === "done" && (
          <div className="ready">
            <p className="drop-title">Your dub is ready</p>
            <button type="button" className="btn-ghost" onClick={reset}>Dub another video</button>
          </div>
        )}
        <input ref={inputRef} type="file" accept="video/mp4,video/quicktime" hidden onChange={(e) => pick(e.target.files?.[0])} />
      </div>

      {phase.kind === "done" && (
        <div className="output" id="result" ref={outputRef}>
          <h2 className="grad-title">Here it is</h2>
          <video src={phase.url} controls playsInline className="output-video" />
          <button type="button" className="btn-grad" onClick={() => saveVideo(phase.url, phase.name)}>Download video</button>
        </div>
      )}
    </section>
  );
}
