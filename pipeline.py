# -> pipeline.py
import json
import os
import shutil
import traceback
import uuid

import gemini_service
import stt_service
import supabase_service
import tts_service
import video_service
import voice_casting
from languages import engine_can_speak, get_language

TMP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage", "tmp")


def _noop_progress(stage: str, progress: int):
    pass


SLOT_STRETCH = 1.2  # a dubbed line may run this much longer than the original speech, if the gap allows
LEAD_IN_SECONDS = 0.08  # lips open just before the sound, so a line is placed this much earlier


def _time_slot(segments: list, index: int, total_duration: float) -> float:
    """Seconds a line may occupy: its own span, stretched into the following gap (never into the next line)."""
    seg = segments[index]
    own = seg["end"] - seg["start"]
    later_starts = [s["start"] for s in segments[index + 1:] if s["start"] > seg["start"]]
    room = (min(later_starts) if later_starts else total_duration) - seg["start"] - 0.05
    return max(own, min(room, own * SLOT_STRETCH))


# A Gnani line that needs more than this speed-up is spoken faster (up to the engine's 1.15) and
# re-recorded, instead of squeezing the finished audio. A squeezed clip loses naturalness first.
REFIT_THRESHOLD = 1.12
# A line that is still this much longer than its slot after the fastest allowed speech is rewritten shorter.
OVERRUN_TOLERANCE = 0.15


def debug_summary(result: dict) -> dict:
    """What a person needs to diagnose a dub: engine used, cast, and per-line timing. Pure function."""
    counts = {}
    for seg in result["segments"]:
        counts[seg["speaker"]] = counts.get(seg["speaker"], 0) + 1
    warnings = []
    if not str(result.get("separation_method", "")).startswith(("stemsplit", "colab")):
        warnings.append("vocals were not separated cleanly; line timing may be off")
    if len(result["cast"]) < 2 and len(result["segments"]) > 3:
        warnings.append("only one character was found for a scene with several lines")
    return {
        "separation_method": result.get("separation_method"),
        "cast": {k: {"voice": v.get("voice_id"), "gender": v.get("gender"), "lines": counts.get(k, 0)}
                 for k, v in result["cast"].items()},
        "timing": result["timing"],
        "lines": [{"i": s["index"], "speaker": s["speaker"], "src": [round(s.get("original_start", s["start"]), 2), round(s["end"], 2)],
                   "play": round(s["start"], 2), "shift": round(s.get("shift_seconds", 0.0), 2)} for s in result["segments"]],
        "warnings": warnings,
    }


def _vision_input(local_video_path: str, audio_path: str, work_dir: str) -> str:
    """What Gemini watches: a small video with the clean voice track. Falls back to audio only."""
    if os.getenv("GEMINI_VISION", "1").lower() in ("0", "false", "off", "no"):
        return audio_path
    try:
        proxy = os.path.join(work_dir, "vision_proxy.mp4")
        video_service.make_vision_proxy(local_video_path, audio_path, proxy)
        return proxy
    except video_service.FFmpegError as exc:
        print(f"[pipeline] could not build the video preview for Gemini ({str(exc)[-200:]}); using audio only.")
        return audio_path


def process_video(local_video_path: str, target_language: str, voice_engine: str, work_dir: str,
                  on_progress=None, stem_cache_dir: str = None) -> dict:
    """
    The whole dubbing job on local files only (no Supabase job table or uploads except the
    temporary file the stem separator needs). Original background music/effects are ALWAYS kept:
    vocals are separated out, the dubbed dialogue is mixed over the original background.

    Returns everything the caller and the quality gate need (paths, script, cast, timings).
    """
    progress = on_progress or _noop_progress
    os.makedirs(work_dir, exist_ok=True)

    ok, reason = engine_can_speak(voice_engine, target_language)
    if not ok:
        raise ValueError(reason)

    video_service.validate_video(local_video_path)
    total_duration = video_service.get_duration_seconds(local_video_path)

    progress("Extracting audio", 12)
    source_audio = os.path.join(work_dir, "source_audio.wav")
    video_service.extract_audio(local_video_path, source_audio, sample_rate=44100, channels=2)

    progress("Separating vocals from music", 22)
    vocals_path, background_path, separation_method = video_service.separate_vocals(
        source_audio, work_dir, cache_dir=stem_cache_dir
    )

    # Gemini hears the clean vocals when we have them, at a size it can take quickly.
    transcribe_input = os.path.join(work_dir, "transcribe_input.wav")
    video_service.extract_audio(vocals_path or source_audio, transcribe_input)

    lang = get_language(target_language)
    if os.getenv("TRANSCRIBE_ENGINE", "gnani").lower() == "gemini":
        # Escape hatch: Gemini listens and transcribes by itself.
        progress("Transcribing & adapting dialogue", 35)
        script = gemini_service.transcribe_and_translate(transcribe_input, lang["label"], total_duration)
    else:
        progress("Transcribing with Gnani", 30)
        source_lines = stt_service.transcribe_audio(transcribe_input, total_duration, work_dir)
        if not source_lines:
            raise RuntimeError("Gnani found no spoken dialogue in this video, so there is nothing to dub.")
        progress("Writing the dub", 38)
        media = _vision_input(local_video_path, transcribe_input, work_dir)
        script = gemini_service.adapt_dialogue(source_lines, media, lang["label"], total_duration)
    segments = script["segments"]
    if not segments:
        raise RuntimeError("No spoken dialogue was found in this video, so there is nothing to dub.")

    cast = voice_casting.build_cast(script["characters"], voice_engine, target_language)

    progress("Generating dubbed speech", 45)

    def speak_and_fit(i: int, text: str, tag: str = "") -> dict:
        """Record one line, fit it to its slot (re-recording faster if Gnani can), return the clip facts."""
        seg = segments[i]
        voice = voice_casting.ensure_speaker(cast, seg["speaker"], voice_engine, target_language)
        raw_path = os.path.join(work_dir, f"segment_{i}{tag}_raw.mp3")
        fit_path = os.path.join(work_dir, f"segment_{i}{tag}.wav")
        slot = seg["slot_seconds"]
        tts_service.generate_speech(
            text, target_language, raw_path,
            engine=voice_engine, character_profile=seg["character_profile"],
            emotion=seg["emotion"], voice=voice,
        )
        fit = video_service.prepare_segment(raw_path, fit_path, max_duration=slot, pitch_semitones=voice["pitch_semitones"])
        tts_speed = None
        if voice_engine == "gnani" and fit["speedup"] > REFIT_THRESHOLD:
            base_speed = tts_service.gnani_prepare(text, seg["emotion"])[1]
            tts_speed = min(tts_service.GNANI_MAX_SPEED, round(base_speed * fit["raw_duration"] / slot, 3))
            if tts_speed > base_speed + 0.02:
                tts_service.generate_speech(
                    text, target_language, raw_path,
                    engine=voice_engine, character_profile=seg["character_profile"],
                    emotion=seg["emotion"], voice=voice, speed=tts_speed,
                )
                fit = video_service.prepare_segment(raw_path, fit_path, max_duration=slot, pitch_semitones=voice["pitch_semitones"])
        return {"tts_speed": tts_speed, "voice_id": voice["voice_id"], "tts_path": raw_path, "fit_path": fit_path,
                "raw_duration": fit["raw_duration"], "speedup": fit["speedup"], "dubbed_duration": fit["duration"],
                "translated_text": text}

    for i, seg in enumerate(segments):
        seg["slot_seconds"] = _time_slot(segments, i, total_duration)
        seg.update(index=i, rewritten=False, **speak_and_fit(i, seg["translated_text"]))
        progress(f"Recording voices: line {i + 1} of {len(segments)}", min(62, int(45 + 17 * (i + 1) / len(segments))))

    # Lines that still do not fit after the fastest allowed speech are rewritten shorter, the way a
    # studio dubber would, and recorded again. The new take is kept only if it really is shorter.
    too_long = [s for s in segments if s["dubbed_duration"] > s["slot_seconds"] + OVERRUN_TOLERANCE]
    if too_long:
        progress("Tightening long lines", 63)
        try:
            shorter = gemini_service.shorten_lines(
                [{"id": s["index"], "text": s["translated_text"], "seconds": s["slot_seconds"] * 0.95,
                  "needed": s["raw_duration"]} for s in too_long],
                lang["label"], script.get("keep_terms"),
            )
        except Exception as exc:  # the dub still works without this pass; the scheduler handles the rest
            print(f"[pipeline] could not shorten long lines ({str(exc)[:200]}); keeping them as they are.")
            shorter = {}
        for i, text in shorter.items():
            take = speak_and_fit(i, text, tag="_s")
            if take["dubbed_duration"] < segments[i]["dubbed_duration"]:
                segments[i].update(take, rewritten=True)
                segments[i]["translated_text"] = text
        progress(f"Recording voices: line {len(segments)} of {len(segments)}", 70)

    # Place every clip on the timeline: never early, never overlapping, never drifting far from the original.
    placed = video_service.schedule_clips(
        [{"start": max(0.0, s["start"] - LEAD_IN_SECONDS), "duration": s["dubbed_duration"]} for s in segments], total_duration)
    segment_files = []
    for seg, spot in zip(segments, placed):
        path = seg["fit_path"]
        if spot["cut"] > 0.03:
            cut_path = os.path.join(work_dir, f"segment_{seg['index']}_cut.wav")
            video_service.trim_with_fade(path, cut_path, spot["play"])
            path = cut_path
        # From here on "start" is where the line really plays (what the quality gate measures);
        # "original_start" is where the speech was in the source video.
        seg.update(original_start=seg["start"], start=spot["start"], shift_seconds=spot["shift"], cut_seconds=spot["cut"])
        if spot["cut"] > 0.03:
            seg["dubbed_duration"] = spot["play"]
        segment_files.append({"start": spot["start"], "end": spot["start"] + spot["play"], "path": path})

    progress("Mixing dubbed audio track", 75)
    voice_track_path = os.path.join(work_dir, "dubbed_track.wav")
    video_service.build_dubbed_track(segment_files, total_duration, voice_track_path)

    progress("Remixing with original background music", 82)
    final_audio_path = os.path.join(work_dir, "final_audio.wav")
    bg_applied_path = os.path.join(work_dir, "background_applied.wav")
    voice_gain_db = video_service.mix_with_background_music(
        voice_track_path, background_path, final_audio_path, bg_applied_path=bg_applied_path
    )

    progress("Merging with video", 88)
    output_path = os.path.join(work_dir, "output.mp4")
    video_service.merge_audio_into_video(local_video_path, final_audio_path, output_path)

    return {
        "output_path": output_path,
        "voice_track_path": voice_track_path,
        "background_applied_path": bg_applied_path,
        "total_duration": total_duration,
        "target_language": target_language,
        "language_label": lang["label"],
        "voice_engine": voice_engine,
        "detected_source_language": script.get("detected_source_language"),
        "scene_summary": script.get("scene_summary"),
        "characters": script["characters"],
        "cast": cast,
        "segments": segments,
        "separation_method": separation_method,
        "voice_gain_db": voice_gain_db,
        "timing": {
            "lines": len(segments),
            "rewritten_lines": sum(1 for s in segments if s.get("rewritten")),
            "shifted_lines": sum(1 for s in segments if s.get("shift_seconds", 0) > 0.05),
            "max_shift_seconds": round(max([s.get("shift_seconds", 0.0) for s in segments] or [0.0]), 2),
            "cut_lines": sum(1 for s in segments if s.get("cut_seconds", 0) > 0.03),
        },
    }


def run_pipeline(job_id: str, video_bucket_path: str, target_language: str, voice_engine: str, preserve_background_music: bool = True):
    # preserve_background_music is accepted only so older callers keep working.
    # Background music is always preserved; it is not optional.
    job_tmp = None
    try:
        # Mark the job as actually started RIGHT AWAY — if anything below
        # fails before the first real update, this line still ran, so the
        # job never gets stuck silently at its initial "Queued" state.
        supabase_service.update_dubbing_job(job_id, stage="Starting job", progress=1)

        job_tmp = os.path.join(TMP_DIR, job_id)
        os.makedirs(job_tmp, exist_ok=True)

        supabase_service.update_dubbing_job(job_id, stage="Downloading video", progress=5)
        local_video_path = os.path.join(job_tmp, "source" + os.path.splitext(video_bucket_path)[1])
        supabase_service.download_to_file(supabase_service.VIDEO_UPLOADS_BUCKET, video_bucket_path, local_video_path)

        def on_progress(stage: str, progress: int):
            supabase_service.update_dubbing_job(job_id, stage=stage, progress=progress)

        result = process_video(local_video_path, target_language, voice_engine, job_tmp, on_progress=on_progress)
        print(f"[pipeline] job {job_id} debug: {json.dumps(debug_summary(result), ensure_ascii=False)}")
        supabase_service.update_dubbing_job(job_id, from_language=result.get("detected_source_language"))

        segment_rows = []
        for seg in result["segments"]:
            seg_bucket_path = f"jobs/{job_id}/segments/{seg['index']}_{uuid.uuid4().hex[:8]}.mp3"
            supabase_service.upload_file(
                supabase_service.DUBBING_OUTPUTS_BUCKET, seg_bucket_path, seg["tts_path"], "audio/mpeg"
            )
            segment_rows.append({
                "segment_index": seg["index"],
                "speaker": seg["speaker"],
                "character_profile": seg["character_profile"],
                "emotion": seg["emotion"],
                "start_seconds": seg["start"],
                "end_seconds": seg["end"],
                "original_text": seg["original_text"],
                "translated_text": seg["translated_text"],
                "tts_audio_url": seg_bucket_path,
            })
        supabase_service.insert_segments(job_id, segment_rows)

        supabase_service.update_dubbing_job(job_id, stage="Uploading final video", progress=95)
        output_bucket_path = f"jobs/{job_id}/output.mp4"
        supabase_service.upload_file(
            supabase_service.DUBBING_OUTPUTS_BUCKET, output_bucket_path, result["output_path"], "video/mp4"
        )

        supabase_service.update_dubbing_job(
            job_id,
            status="completed", stage="Done", progress=100,
            output_video_url=output_bucket_path, error_message=None,
        )

    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        supabase_service.update_dubbing_job(job_id, status="failed", stage="Failed", error_message=str(exc))

    finally:
        if job_tmp and os.path.isdir(job_tmp):
            shutil.rmtree(job_tmp, ignore_errors=True)
