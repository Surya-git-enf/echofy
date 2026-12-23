"""
Offline end-to-end test. Runs the REAL pipeline (ffmpeg, separation fallback, casting, timing fit,
ducking mix, merge) and the REAL quality gate on test/input/input.mp4, with only the network
services replaced by stand-ins:
  - Gemini returns a fixed 5-character Telugu script
  - TTS is a tone generator whose pitch follows the character's voice
  - Supabase and stemsplit are unavailable, so the FFmpeg background fallback is exercised

Run:  python tests/test_offline_e2e.py        (or: pytest tests)
It proves the plumbing and the gate logic. It cannot prove the real voices or translations sound
good; that needs scripts/run_local_dub.py with real API keys.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

# --- stand-ins for packages/services that need network or credentials -------------------------
for name in ("google", "google.genai", "google.genai.types"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["google"].genai = sys.modules["google.genai"]
sys.modules["google.genai"].types = sys.modules["google.genai.types"]
sys.modules["google.genai"].Client = object
fake_supabase = types.ModuleType("supabase_service")
fake_supabase.DUBBING_OUTPUTS_BUCKET = "dubbing_outputs"
fake_supabase.VIDEO_UPLOADS_BUCKET = "video_uploads"
sys.modules["supabase_service"] = fake_supabase
os.environ.pop("STEMSPLIT_API_KEY", None)  # forces the fallback path

import eval_dubbing  # noqa: E402
import gemini_service  # noqa: E402
import pipeline  # noqa: E402
import stt_service  # noqa: E402
import tts_service  # noqa: E402
import video_service  # noqa: E402
import voice_casting  # noqa: E402

REAL_GENERATE_SPEECH = tts_service.generate_speech  # before any test swaps in the fake
REAL_TRANSCRIBE = gemini_service.transcribe_and_translate
REAL_TRANSCRIBE_AUDIO = stt_service.transcribe_audio
REAL_ADAPT = gemini_service.adapt_dialogue
REAL_SHORTEN = gemini_service.shorten_lines
INPUT = os.path.join(ROOT, "test", "input", "input.mp4")
TELUGU = ["ఏంటి ఇది?", "నేను చెప్తున్నా కదా, వినరా!", "అబ్బా, ఇంకెంత సేపు రా బాబు", "సరే సరే, పద వెళ్దాం",
          "ఇక్కడ ఎవరో ఉన్నారు, జాగ్రత్త", "హహ్హా, నేను చూసుకుంటా లే", "ఏమైనా సరే, ఆగను నేను", "చాలు చాలు, అర్థమైంది"]
CHARACTERS = [
    {"id": "speaker_1", "gender": "male", "age_group": "young", "archetype": "cool_hero", "voice_description": "bold"},
    {"id": "speaker_2", "gender": "female", "age_group": "young", "archetype": "default", "voice_description": "bright"},
    {"id": "speaker_3", "gender": "male", "age_group": "elder", "archetype": "default", "voice_description": "gruff"},
    {"id": "speaker_4", "gender": "female", "age_group": "child", "archetype": "default", "voice_description": "squeaky"},
    {"id": "speaker_5", "gender": "male", "age_group": "adult", "archetype": "anime_villain", "voice_description": "deep"},
]


def fake_script(duration, n_speakers=5):
    segments = []
    for i in range(8):
        start = 0.4 + i * 1.15
        segments.append({"start": start, "end": start + 1.0, "speaker": CHARACTERS[i % n_speakers]["id"],
                         "character_profile": "default", "emotion": "neutral",
                         "original_text": f"original line {i}", "translated_text": TELUGU[i]})
    return {"detected_source_language": "English", "scene_summary": "test scene",
            "characters": CHARACTERS[:n_speakers], "segments": segments}


def fake_tts(text, language_key, out_path, engine="echofy", character_profile="default", emotion="neutral", voice=None):
    """Tone whose frequency follows the voice, 0.2s padding each side, length follows the text."""
    freq = 180 + (abs(hash(voice["voice_id"])) % 300)
    length = 0.3 + 0.03 * len(text)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f={freq}:d={length}",
                    "-af", "volume=0.4,adelay=200,apad=pad_dur=0.2", "-c:a", "libmp3lame", out_path], check=True)


def run_case(engine, work, n_speakers=5):
    os.environ["TRANSCRIBE_ENGINE"] = "gemini"
    gemini_service.transcribe_and_translate = lambda path, label, total=0.0: fake_script(total, n_speakers)
    tts_service.generate_speech = fake_tts
    voice_casting.edge_voice_pool = lambda lang: {"male": ["te-IN-MohanNeural"], "female": ["te-IN-ShrutiNeural"]}
    result = pipeline.process_video(INPUT, "telugu", engine, work)
    result["input_path"] = INPUT
    result["expected_speakers"] = n_speakers
    with open(os.path.join(work, "run.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    return result


def test_five_characters_pass_the_gate():
    for engine in ("edge", "gtts"):
        work = tempfile.mkdtemp()
        try:
            result = run_case(engine, work)
            voices = {s["speaker"]: s["voice_id"] for s in result["segments"]}
            assert len(voices) == 5 and len(set(voices.values())) == 5, voices
            assert result["separation_method"].startswith("ffmpeg"), result["separation_method"]
            outcome = eval_dubbing.evaluate_run(work, use_judge=False)
            eval_dubbing.print_result(outcome)
            failed = [c["name"] for c in outcome["checks"] if not c["passed"]]
            # Offline there is no stemsplit, so the fallback runs and the gate must say so, and nothing else.
            assert failed == ["vocals_separated"], (engine, failed)
        finally:
            shutil.rmtree(work, ignore_errors=True)


def test_gate_catches_lost_background():
    work = tempfile.mkdtemp()
    try:
        run_case("gtts", work)
        silent = os.path.join(work, "silent.wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "10.1", silent], check=True)
        shutil.move(silent, os.path.join(work, "background_applied.wav"))
        outcome = eval_dubbing.evaluate_run(work, use_judge=False)
        failed = {c["name"] for c in outcome["checks"] if not c["passed"]}
        assert outcome["verdict"] == "FAIL" and "background_present" in failed, failed
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_gate_catches_shared_voice_and_missing_characters():
    work = tempfile.mkdtemp()
    try:
        run_case("gtts", work, n_speakers=2)
        run = json.load(open(os.path.join(work, "run.json"), encoding="utf-8"))
        run["expected_speakers"] = 4  # the scene should have had 4 characters
        json.dump(run, open(os.path.join(work, "run.json"), "w", encoding="utf-8"), ensure_ascii=False)
        outcome = eval_dubbing.evaluate_run(work, use_judge=False)
        failed = {c["name"] for c in outcome["checks"] if not c["passed"]}
        assert "distinct_voice_per_character" in failed, failed
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_language_resolution_and_engine_checks():
    from languages import engine_can_speak, get_language
    assert get_language("es-MX")["label"] == "Spanish"
    assert get_language("Klingon")["label"] == "Klingon"
    assert engine_can_speak("fish", "klingon")[0] and not engine_can_speak("sarvam", "french")[0]


def test_normaliser_cleans_gemini_output():
    raw = {"segments": [{"start": "1", "end": 0.5, "speaker": "A", "translated_text": "hi", "emotion": "??"},
                        {"start": 0, "end": 3, "speaker": "B", "translated_text": "  "}],
           "characters": [{"id": "A", "gender": "Female", "age_group": "elder", "archetype": "nope"}]}
    out = gemini_service.normalise_script(raw, 10.0)
    assert len(out["segments"]) == 1 and out["segments"][0]["end"] > out["segments"][0]["start"]
    assert out["characters"][0]["gender"] == "female" and out["characters"][0]["archetype"] == "default"


class FakeResponse:
    def __init__(self, status=200, content=b"", content_type="audio/mpeg", text=""):
        self.status_code, self.content, self.text = status, content, text
        self.headers = {"Content-Type": content_type}


def _tone_mp3(path):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=300:d=0.7,volume=0.4",
                    "-c:a", "libmp3lame", path], check=True)
    return open(path, "rb").read()


def test_gnani_request_shape_retry_and_errors():
    work = tempfile.mkdtemp()
    try:
        audio = _tone_mp3(os.path.join(work, "t.mp3"))
        calls = []
        replies = [FakeResponse(429, text="busy"), FakeResponse(200, audio)]

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append((url, headers, json))
            return replies.pop(0)

        os.environ["GNANI_API_KEY"] = "test-key"
        tts_service.requests.post, tts_service.time.sleep = fake_post, lambda s: None
        out = os.path.join(work, "out.mp3")
        REAL_GENERATE_SPEECH("[angry] ఇక్కడ నుంచి వెళ్ళు!", "telugu", out, engine="gnani", emotion="angry",
                             voice={"gnani_voice": "Harshad"})
        url, headers, payload = calls[-1]
        assert url == "https://api.vachana.ai/api/v1/tts/inference" and len(calls) == 2  # 429 then success
        assert headers["X-API-Key-ID"] == "test-key"
        assert payload["model"] == "timbre-v3.0" and payload["voice"] == "Harshad" and payload["language"] == "te-IN"
        assert payload["text"] == "<shouting> ఇక్కడ నుంచి వెళ్ళు!" and payload["speed"] == 1.1
        assert payload["audio_config"]["container"] == "mp3" and os.path.getsize(out) == len(audio)

        # a Telugu line that holds English words (names, "dad", "cancer") is sent with language "auto"
        replies.append(FakeResponse(200, audio))
        REAL_GENERATE_SPEECH("<exhales> నీ dad కి <pauses> నిజంగానే cancer ఉందా?", "telugu", out, engine="gnani",
                             voice={"gnani_voice": "Harshad"})
        assert calls[-1][2]["language"] == "auto" and calls[-1][2]["text"].startswith("<exhales> నీ dad")

        tts_service.requests.post = lambda *a, **k: FakeResponse(403, text="no credits")
        try:
            REAL_GENERATE_SPEECH("hello", "telugu", out, engine="gnani", voice={"gnani_voice": "Harshad"})
            raise AssertionError("403 should raise")
        except RuntimeError as exc:
            assert "GNANI_API_KEY" in str(exc)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_gnani_five_characters_through_the_real_engine_code():
    """Real pipeline + real gnani code; only the HTTP call is replaced. Checks what Vachana would receive."""
    work, audio_dir = tempfile.mkdtemp(), tempfile.mkdtemp()
    try:
        audio = _tone_mp3(os.path.join(audio_dir, "t.mp3"))
        sent = []

        def fake_post(url, headers=None, json=None, timeout=None):
            sent.append(json)
            return FakeResponse(200, audio)

        os.environ["GNANI_API_KEY"] = "test-key"
        tts_service.requests.post = fake_post
        tts_service.generate_speech = REAL_GENERATE_SPEECH
        script = fake_script(10.12)
        script["segments"][1]["emotion"] = "angry"
        script["segments"][3]["emotion"] = "excited"
        os.environ["TRANSCRIBE_ENGINE"] = "gemini"
        gemini_service.transcribe_and_translate = lambda path, label, total=0.0: script
        result = pipeline.process_video(INPUT, "telugu", "gnani", work)

        voices_by_speaker = {}
        for seg, payload in zip(result["segments"], sent):
            voices_by_speaker.setdefault(seg["speaker"], set()).add(payload["voice"])
        assert len(voices_by_speaker) == 5 and all(len(v) == 1 for v in voices_by_speaker.values()), voices_by_speaker
        assert len({next(iter(v)) for v in voices_by_speaker.values()}) == 5  # five different Gnani voices
        assert all(p["language"] == "te-IN" and p["model"] == "timbre-v3.0" for p in sent)
        assert sent[1]["text"].startswith("<shouting>") and sent[3]["text"].startswith("<excited>")
        assert all(os.path.exists(result[k]) for k in ("output_path", "voice_track_path", "background_applied_path"))
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(audio_dir, ignore_errors=True)


def test_gnani_language_limits():
    from languages import engine_can_speak
    assert engine_can_speak("gnani", "telugu")[0] and engine_can_speak("gnani", "hinglish")[0]
    ok, reason = engine_can_speak("gnani", "french")
    assert not ok and "fish" in reason


def test_gemini_client_uses_v1beta_for_system_instruction():
    """The default v1 API rejects system_instruction with 400 INVALID_ARGUMENT; the client must ask for v1beta."""
    seen = {}

    class FakeFiles:
        def upload(self, file):
            return "uploaded"

    class FakeModels:
        def generate_content(self, model, contents, config):
            seen["config"] = config
            return types.SimpleNamespace(text=json.dumps({"segments": [
                {"start": 0, "end": 1, "speaker": "speaker_1", "translated_text": "hi"}]}))

    class FakeClient:
        def __init__(self, api_key=None, http_options=None):
            seen["http_options"] = http_options
            self.files, self.models = FakeFiles(), FakeModels()

    genai, gtypes = sys.modules["google.genai"], sys.modules["google.genai.types"]
    saved = (genai.Client, getattr(gtypes, "HttpOptions", None), getattr(gtypes, "GenerateContentConfig", None))
    genai.Client = FakeClient
    gtypes.HttpOptions = lambda **kw: kw
    gtypes.GenerateContentConfig = lambda **kw: kw
    os.environ["GEMINI_API_KEY"] = "test-key"
    try:
        out = REAL_TRANSCRIBE("a.wav", "Hindi", 5.0)
    finally:
        genai.Client, gtypes.HttpOptions, gtypes.GenerateContentConfig = saved
    assert seen["http_options"] == {"api_version": "v1beta"}
    assert "system_instruction" in seen["config"]
    assert out["segments"][0]["translated_text"] == "hi"


# ---------------------------------------------------------------------------------------------
# Gnani speech-to-text and the Gemini dialogue writer
# ---------------------------------------------------------------------------------------------
def _gated_audio(path, bursts, total):
    """A 300 Hz tone that is audible only inside the given (start, end) bursts."""
    gate = "+".join(f"between(t,{a},{b})" for a, b in bursts)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f=300:d={total}",
                    "-af", f"volume='if({gate},0.5,0)':eval=frame", "-ar", "16000", "-ac", "1", path], check=True)
    return path


class FakeSTTResponse:
    def __init__(self, status=200, transcript="", text=""):
        self.status_code, self._transcript, self.text = status, transcript, text

    def json(self):
        return {"success": True, "transcript": self._transcript, "model": "prisma-v3.0"}


def test_stt_finds_spoken_stretches_and_splits_long_ones():
    work = tempfile.mkdtemp()
    try:
        # two short lines, then 14 s of speech with a clear pause at 12 s that must be used to split it
        bursts = [(0.5, 2.5), (3.5, 5.0), (6.0, 12.0), (12.5, 20.0)]
        audio = _gated_audio(os.path.join(work, "a.wav"), bursts, 22)
        found = stt_service.find_speech_intervals(audio, 22.0)
        assert len(found) == 4, found
        for (a, b), (ea, eb) in zip(found, bursts):
            assert abs(a - ea) < 0.2 and abs(b - eb) < 0.2, (found, bursts)
        # unbroken speech longer than the API limit is hard-split under the 25 s cap
        long_audio = _gated_audio(os.path.join(work, "b.wav"), [(0.5, 39.5)], 40)
        pieces = stt_service.find_speech_intervals(long_audio, 40.0)
        assert len(pieces) == 2 and all(b - a <= stt_service.MAX_CHUNK_SECONDS for a, b in pieces), pieces
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_stt_request_shape_lines_and_timing():
    work = tempfile.mkdtemp()
    try:
        audio = _gated_audio(os.path.join(work, "a.wav"), [(0.5, 2.0), (3.0, 4.5), (5.5, 7.0)], 8)
        sent, answers = [], iter(["hello there", "", "see you later"])  # the middle stretch is music, not speech

        def fake_post(url, headers=None, data=None, files=None, timeout=None):
            sent.append({"url": url, "headers": headers, "data": data, "file": files["audio_file"].read(64)})
            return FakeSTTResponse(200, next(answers))

        os.environ["GNANI_API_KEY"] = "test-key"
        os.environ.pop("GNANI_STT_LANGUAGE", None)
        stt_service.requests.post = fake_post
        stt_service.transcribe_audio = REAL_TRANSCRIBE_AUDIO
        lines = stt_service.transcribe_audio(audio, 8.0, work)

        assert [l["text"] for l in lines] == ["hello there", "see you later"]
        assert [l["id"] for l in lines] == [0, 1]  # ids are re-numbered after silent chunks are dropped
        assert abs(lines[0]["start"] - 0.5) < 0.2 and abs(lines[1]["end"] - 7.0) < 0.2
        assert all(r["url"] == "https://api.vachana.ai/stt/v3" for r in sent)
        assert all(r["headers"] == {"X-API-Key-ID": "test-key"} for r in sent)
        assert all(r["data"] == {"language_code": "en-IN,hi-IN,te-IN,ta-IN", "model": "prisma-v3.0"} for r in sent)
        assert all(r["file"][:4] == b"RIFF" for r in sent)  # a WAV was uploaded
        os.environ["GNANI_STT_LANGUAGE"] = "te-IN"
        sent.clear(); answers = iter(["a", "b", "c"])
        stt_service.transcribe_audio(audio, 8.0, work)
        assert sent[0]["data"]["language_code"] == "te-IN"
    finally:
        os.environ.pop("GNANI_STT_LANGUAGE", None)
        shutil.rmtree(work, ignore_errors=True)


def test_stt_retries_and_errors():
    work = tempfile.mkdtemp()
    try:
        wav = _gated_audio(os.path.join(work, "a.wav"), [(0.2, 1.5)], 2)
        stt_service.time.sleep = lambda s: None
        os.environ["GNANI_API_KEY"] = "test-key"
        replies = iter([FakeSTTResponse(500, text="boom"), FakeSTTResponse(429, text="slow down"), FakeSTTResponse(200, "ok")])
        stt_service.requests.post = lambda *a, **k: next(replies)
        assert stt_service.transcribe_chunk(wav, "en-IN") == "ok"

        stt_service.requests.post = lambda *a, **k: FakeSTTResponse(401, text="bad key")
        try:
            stt_service.transcribe_chunk(wav, "en-IN")
            raise AssertionError("401 should raise")
        except RuntimeError as exc:
            assert "GNANI_API_KEY" in str(exc)

        stt_service.requests.post = lambda *a, **k: FakeSTTResponse(400, text="UNSUPPORTED_LANGUAGE")
        try:
            stt_service.transcribe_chunk(wav, "xx-XX")
            raise AssertionError("400 should raise without retrying")
        except RuntimeError as exc:
            assert "400" in str(exc)

        os.environ.pop("GNANI_API_KEY")
        try:
            stt_service.transcribe_chunk(wav, "en-IN")
            raise AssertionError("missing key should raise")
        except RuntimeError as exc:
            assert "GNANI_API_KEY is not set" in str(exc)
    finally:
        shutil.rmtree(work, ignore_errors=True)


SOURCE_LINES = [
    {"id": 0, "start": 0.5, "end": 2.0, "text": "Hi, is this seat taken?"},
    {"id": 1, "start": 2.4, "end": 4.0, "text": "No, please, sit."},
    {"id": 2, "start": 4.5, "end": 6.0, "text": "Thanks. I'm Maya."},
]


def test_dialogue_is_joined_to_the_transcript_by_id():
    data = {"detected_source_language": "English", "scene_summary": "meeting",
            "characters": [{"id": "speaker_1", "gender": "female"}, {"id": "speaker_2", "gender": "male"}],
            "lines": [  # out of order, one corrected, one with an unknown speaker id
                {"id": 2, "speaker": "speaker_1", "emotion": "calm", "text": "థ్యాంక్స్, నేను మాయ"},
                {"id": 0, "speaker": "speaker_1", "emotion": "excited", "source_text": "Hi, is this seat free?", "text": "హాయ్, ఈ సీట్ ఖాళీయేనా?"},
                {"id": 1, "speaker": "speaker_9", "emotion": "bogus", "text": "లేదు లేదు, కూర్చో"},
            ]}
    script = gemini_service.build_script_from_lines(SOURCE_LINES, data, 7.0)
    segs = script["segments"]
    assert [s["start"] for s in segs] == [0.5, 2.4, 4.5]  # timing is Gnani's, never Gemini's
    assert segs[0]["original_text"] == "Hi, is this seat free?" and segs[1]["original_text"] == "No, please, sit."
    assert segs[1]["emotion"] == "neutral" and {c["id"] for c in script["characters"]} >= {"speaker_1", "speaker_2", "speaker_9"}

    half = {"lines": [{"id": 0, "speaker": "speaker_1", "text": "ఒకటి"}]}
    try:
        gemini_service.build_script_from_lines(SOURCE_LINES, half, 7.0)
        raise AssertionError("too many missing lines should raise")
    except RuntimeError as exc:
        assert "1 of 3" in str(exc)


def test_adapt_dialogue_sends_the_transcript_and_audio_to_gemini():
    seen = {}

    class FakeFiles:
        def upload(self, file):
            seen["audio"] = file
            return "uploaded"

    class FakeModels:
        def generate_content(self, model, contents, config):
            seen["contents"], seen["config"] = contents, config
            return types.SimpleNamespace(text=json.dumps({"lines": [
                {"id": i, "speaker": "speaker_1", "emotion": "neutral", "text": f"line {i}"} for i in range(3)]}))

    class FakeClient:
        def __init__(self, api_key=None, http_options=None):
            self.files, self.models = FakeFiles(), FakeModels()

    genai, gtypes = sys.modules["google.genai"], sys.modules["google.genai.types"]
    saved = (genai.Client, getattr(gtypes, "HttpOptions", None), getattr(gtypes, "GenerateContentConfig", None))
    genai.Client = FakeClient
    gtypes.HttpOptions = lambda **kw: kw
    gtypes.GenerateContentConfig = lambda **kw: kw
    os.environ["GEMINI_API_KEY"] = "test-key"
    try:
        out = REAL_ADAPT(SOURCE_LINES, "a.wav", "Telugu", 7.0)
    finally:
        genai.Client, gtypes.HttpOptions, gtypes.GenerateContentConfig = saved
    prompt = seen["contents"][0]
    assert 'id=0  1.5s  max 4 words  (span 0.5 to 2.0)  "Hi, is this seat taken?"' in prompt
    assert "Telugu" in prompt and not re.search(r"\{[a-z_]+\}", prompt)  # no unfilled template fields
    assert "NAMES NEVER CHANGE" in prompt and "<whispers>" in prompt and "<angry>" not in prompt
    assert "timbre-v3.0" in prompt and "in the middle of a sentence" in prompt
    assert seen["contents"][1] == "uploaded" and seen["audio"] == "a.wav"
    assert seen["config"]["system_instruction"] == gemini_service.DIALOGUE_SYSTEM_INSTRUCTION
    assert [s["translated_text"] for s in out["segments"]] == ["line 0", "line 1", "line 2"]


def test_pipeline_uses_gnani_transcription_by_default():
    work = tempfile.mkdtemp()
    try:
        os.environ.pop("TRANSCRIBE_ENGINE", None)
        lines = [{"id": i, "start": 0.4 + i * 1.15, "end": 1.4 + i * 1.15, "text": f"source {i}"} for i in range(8)]
        calls = {}

        def fake_stt(path, total, work_dir, **kw):
            calls["stt"] = total
            return lines

        def fake_adapt(source_lines, path, label, total):
            calls["adapt"] = (len(source_lines), label)
            return gemini_service.build_script_from_lines(source_lines, {
                "characters": CHARACTERS,
                "lines": [{"id": l["id"], "speaker": CHARACTERS[l["id"] % 5]["id"], "emotion": "neutral", "text": TELUGU[l["id"]]}
                          for l in source_lines]}, total)

        stt_service.transcribe_audio = fake_stt
        gemini_service.adapt_dialogue = fake_adapt
        gemini_service.transcribe_and_translate = lambda *a, **k: (_ for _ in ()).throw(AssertionError("Gemini must not transcribe"))
        tts_service.generate_speech = fake_tts
        voice_casting.edge_voice_pool = lambda lang: {"male": ["te-IN-MohanNeural"], "female": ["te-IN-ShrutiNeural"]}
        result = pipeline.process_video(INPUT, "telugu", "edge", work)
        assert calls["adapt"] == (8, "Telugu") and calls["stt"] > 0
        assert [round(s["original_start"], 2) for s in result["segments"]] == [round(l["start"], 2) for l in lines]
        assert all(s["start"] >= s["original_start"] - pipeline.LEAD_IN_SECONDS - 1e-9 for s in result["segments"])  # never earlier than the lip lead-in
        assert len({s["speaker"] for s in result["segments"]}) == 5

        # a video with no recognised speech stops with a clear message instead of dubbing silence
        stt_service.transcribe_audio = lambda *a, **k: []
        try:
            pipeline.process_video(INPUT, "telugu", "edge", tempfile.mkdtemp())
            raise AssertionError("no speech should raise")
        except RuntimeError as exc:
            assert "no spoken dialogue" in str(exc)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
# Names, tags, split parts, repair and the video upload wait
# ---------------------------------------------------------------------------------------------
def _fake_gemini(replies, upload_result="uploaded"):
    """Install a fake Gemini client that answers with the given JSON replies in order. Returns (calls, restore)."""
    calls, answers = [], iter(replies)

    class FakeFiles:
        def upload(self, file):
            return upload_result

    class FakeModels:
        def generate_content(self, model, contents, config):
            calls.append(contents)
            return types.SimpleNamespace(text=json.dumps(next(answers)))

    class FakeClient:
        def __init__(self, api_key=None, http_options=None):
            self.files, self.models = FakeFiles(), FakeModels()

    genai, gtypes = sys.modules["google.genai"], sys.modules["google.genai.types"]
    saved = (genai.Client, getattr(gtypes, "HttpOptions", None), getattr(gtypes, "GenerateContentConfig", None))
    genai.Client, gtypes.HttpOptions, gtypes.GenerateContentConfig = FakeClient, (lambda **kw: kw), (lambda **kw: kw)
    os.environ["GEMINI_API_KEY"] = "test-key"

    def restore():
        genai.Client, gtypes.HttpOptions, gtypes.GenerateContentConfig = saved
    return calls, restore


NAME_LINES = [
    {"id": 0, "start": 1.0, "end": 3.0, "text": "Tiger, you promised."},
    {"id": 1, "start": 4.0, "end": 5.5, "text": "Sorry, the traffic was terrible."},
]
CHAR = [{"id": "speaker_1", "name_guess": "Mira", "gender": "female"}, {"id": "speaker_2", "name_guess": "Tiger", "gender": "male"}]


def test_a_translated_name_is_repaired_once():
    first = {"keep_terms": ["Tiger"], "characters": CHAR, "lines": [
        {"id": 0, "speaker": "speaker_1", "emotion": "serious", "text": "బెబ్బులి, నువ్వు మాటిచ్చావ్ కదా."},  # the name became a word
        {"id": 1, "speaker": "speaker_2", "emotion": "calm", "text": "Sorry, traffic దారుణంగా ఉంది."}]}
    repaired = {"lines": [{"id": 0, "text": "Tiger, నువ్వు మాటిచ్చావ్ కదా."}]}
    calls, restore = _fake_gemini([first, repaired])
    try:
        script = REAL_ADAPT(NAME_LINES, "v.mp4", "Telugu", 6.0)
    finally:
        restore()
    assert len(calls) == 2 and "must contain: Tiger" in calls[1][0]
    assert script["segments"][0]["translated_text"].startswith("Tiger,") and script["warnings"] == []
    assert script["keep_terms"] == ["Tiger", "Mira"]

    stubborn = {"lines": [{"id": 0, "text": "బెబ్బులి, మాటిచ్చావ్ కదా."}]}
    calls, restore = _fake_gemini([first, stubborn])
    try:
        script = REAL_ADAPT(NAME_LINES, "v.mp4", "Telugu", 6.0)
    finally:
        restore()
    assert any("Tiger" in w and "missing" in w for w in script["warnings"])  # reported, never hidden


def test_tags_are_limited_and_tag_only_parts_are_dropped():
    assert tts_service.clean_audio_tags("<Whispers> hi <angry> there <clear throat> x") == "<whispers> hi there <clears throat> x"
    assert tts_service.strip_audio_tags("<sigh> hello <pauses> world") == "hello world"
    assert gemini_service.has_spoken_words("<sigh> Hmm") and not gemini_service.has_spoken_words("<sigh> <pauses> ...")
    data = {"characters": CHAR, "lines": [
        {"id": 0, "speaker": "speaker_1", "text": "<sigh>"},                       # tag only
        {"id": 1, "speaker": "speaker_2", "text": "<angry> Sorry, <pauses> okay."}]}  # <angry> is not a Gnani tag
    script = gemini_service.build_script_from_lines(NAME_LINES, data, 6.0)
    assert [s["translated_text"] for s in script["segments"]] == ["Sorry, <pauses> okay."]
    assert any("no spoken words" in w for w in script["warnings"])


def test_split_parts_stay_inside_their_source_span():
    src = {"id": 5, "start": 40.0, "end": 44.0, "text": "Okay, okay, sorry! It's fine. Come here."}
    parts = [{"start": 42.0, "end": 47.0}, {"start": 38.0, "end": 41.0}]  # out of order, outside the span
    times = gemini_service._clamp_parts(parts, src)
    assert all(40.0 <= a < b <= 44.0 for a, b in times), times
    assert times[0][1] <= times[1][0] + 1e-9  # in order, not overlapping
    assert gemini_service._clamp_parts([{}], src) == [(40.0, 44.0)]  # no times: the whole span
    data = {"characters": CHAR, "lines": [
        {"id": 5, "speaker": "speaker_2", "start": 40.0, "end": 41.8, "text": "Okay, okay, sorry!"},
        {"id": 5, "speaker": "speaker_1", "start": 42.0, "end": 44.0, "text": "<laugh> పర్లేదు, ఇలా రా."}]}
    script = gemini_service.build_script_from_lines([src], data, 50.0)
    assert [(s["start"], s["speaker"]) for s in script["segments"]] == [(40.0, "speaker_2"), (42.0, "speaker_1")]


def test_video_upload_is_awaited_until_active():
    states = iter(["PROCESSING", "PROCESSING", "ACTIVE"])

    def file(state):
        return types.SimpleNamespace(name="files/abc", state=types.SimpleNamespace(name=state))

    class Client:
        class files:
            @staticmethod
            def get(name):
                return file(next(states))

    gemini_service.time.sleep = lambda s: None
    assert gemini_service._wait_until_active(Client, file("PROCESSING")).state.name == "ACTIVE"
    try:
        gemini_service._wait_until_active(Client, file("FAILED"))
        raise AssertionError("a failed upload should raise")
    except RuntimeError as exc:
        assert "could not process" in str(exc)


def test_gemini_gets_a_video_and_long_gnani_lines_are_re_recorded_faster():
    work, audio_dir = tempfile.mkdtemp(), tempfile.mkdtemp()
    try:
        long_mp3 = os.path.join(audio_dir, "long.mp3")  # 2.2 s of speech for a line whose slot is 1.5 s
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=300:d=2.2,volume=0.4",
                        "-c:a", "libmp3lame", long_mp3], check=True)
        audio = open(long_mp3, "rb").read()
        sent, seen = [], {}
        os.environ["GNANI_API_KEY"] = "test-key"
        os.environ.pop("TRANSCRIBE_ENGINE", None)
        tts_service.requests.post = lambda url, headers=None, json=None, timeout=None: (sent.append(json), FakeResponse(200, audio))[1]
        tts_service.generate_speech = REAL_GENERATE_SPEECH
        lines = [{"id": i, "start": 0.4 + i * 2.0, "end": 1.4 + i * 2.0, "text": f"source {i}"} for i in range(3)]
        stt_service.transcribe_audio = lambda *a, **k: lines

        def fake_adapt(source_lines, media, label, total):
            seen["media"] = media
            return gemini_service.build_script_from_lines(source_lines, {"characters": CHARACTERS, "lines": [
                {"id": l["id"], "speaker": CHARACTERS[l["id"]]["id"], "emotion": "neutral", "text": TELUGU[l["id"]]}
                for l in source_lines]}, total)

        gemini_service.adapt_dialogue = fake_adapt
        result = pipeline.process_video(INPUT, "telugu", "gnani", work)

        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,height", "-of", "csv=p=0", seen["media"]],
                               capture_output=True, text=True).stdout
        assert "video" in probe and "audio" in probe and "360" in probe, probe  # a 360p video with the voice track
        assert len(sent) == 6  # every line was recorded twice, once at normal speed and once faster
        assert [p["speed"] for p in sent[0::2]] == [1.0, 1.0, 1.0] and [p["speed"] for p in sent[1::2]] == [1.15, 1.15, 1.15]
        assert all(s["tts_speed"] == 1.15 and s["speedup"] <= video_service.MAX_SPEEDUP + 1e-6 for s in result["segments"])

        os.environ["GEMINI_VISION"] = "0"  # audio-only switch
        pipeline.process_video(INPUT, "telugu", "gnani", tempfile.mkdtemp())
        assert seen["media"].endswith("transcribe_input.wav")
    finally:
        os.environ.pop("GEMINI_VISION", None)
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(audio_dir, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
# Timing on long videos: scheduler, shortening, no overlap, no drift
# ---------------------------------------------------------------------------------------------
def test_scheduler_never_overlaps_and_recovers_from_drift():
    # five lines, each 3.0 s long, wanted every 2.0 s: they cannot all fit and must not pile up
    clips = [{"start": i * 2.0, "duration": 3.0} for i in range(5)]
    placed = video_service.schedule_clips(clips, total_duration=30.0)
    for c, p in zip(clips, placed):
        assert p["start"] >= c["start"] - 1e-9, "a line never starts before the original did"
        assert p["shift"] <= video_service.MAX_DRIFT + 1e-9, "drift is capped"
    for a, b in zip(placed, placed[1:]):
        assert a["start"] + a["play"] <= b["start"] + 1e-9, "no two lines overlap"
    assert any(p["cut"] > 0 for p in placed), "with the drift cap hit, the surplus is cut instead of overlapping"

    # a pause in the original lets the dub catch up: the line after a long gap is back on time
    clips = [{"start": 0.0, "duration": 3.0}, {"start": 2.0, "duration": 1.0}, {"start": 20.0, "duration": 1.0}]
    placed = video_service.schedule_clips(clips, total_duration=30.0)
    assert round(placed[1]["start"], 2) == round(min(3.0 + video_service.CLIP_GAP, 2.0 + video_service.MAX_DRIFT), 2)
    assert placed[2]["start"] == 20.0 and placed[2]["shift"] == 0.0

    # nothing plays past the end of the video, and an empty or single-line video is fine
    placed = video_service.schedule_clips([{"start": 9.0, "duration": 4.0}], total_duration=10.0)
    assert round(placed[0]["play"], 2) == 1.0 and round(placed[0]["cut"], 2) == 3.0
    assert video_service.schedule_clips([], 10.0) == []


def test_shorten_lines_keeps_only_usable_shorter_text():
    calls, restore = _fake_gemini([{"lines": [
        {"id": 3, "text": "<sigh> చాలు, వెళ్దాం"},                          # shorter: kept
        {"id": 4, "text": "<sigh>"},                                          # tag only: rejected
        {"id": 5, "text": "ఇది చాలా చాలా చాలా చాలా పెద్ద వాక్యం అసలు"},      # not shorter: rejected
    ]}])
    try:
        items = [
            {"id": 3, "text": "అయ్యో చాలు ఇంక మనం ఇక్కడ నుంచి వెళ్దాం పద", "seconds": 1.5, "needed": 3.0},
            {"id": 4, "text": "నువ్వు ఎక్కడికి వెళ్తున్నావు", "seconds": 1.5, "needed": 2.5},
            {"id": 5, "text": "ఇది పెద్ద వాక్యం", "seconds": 1.0, "needed": 2.0},
        ]
        out = gemini_service.shorten_lines(items, "Telugu", ["Tiger"])
        assert out == {3: "<sigh> చాలు, వెళ్దాం"}, out
        assert "Tiger" in calls[0][0] and "at most" in calls[0][0] and "Telugu" in calls[0][0]
        assert gemini_service.shorten_lines([], "Telugu") == {}
    finally:
        restore()


def test_long_lines_are_rewritten_shorter_and_the_timeline_has_no_overlap():
    work = tempfile.mkdtemp()
    try:
        os.environ.pop("TRANSCRIBE_ENGINE", None)
        os.environ.pop("GEMINI_VISION", None)
        # six lines with slots of about 1.5 s; the text is long, so the fake voice needs well over 2 s even at the fastest allowed speech
        lines = [{"id": i, "start": 0.3 + i * 1.5, "end": 1.5 + i * 1.5, "text": f"source {i}"} for i in range(6)]
        long_text = "అయ్యో నువ్వు ఇలా చేస్తావని నేను అసలు అనుకోలేదు రా బాబు, ఇంత పెద్ద తప్పు చేస్తావని కలలో కూడా ఊహించలేదు"
        asked = {}
        stt_service.transcribe_audio = lambda *a, **k: lines
        gemini_service.adapt_dialogue = lambda src, media, label, total: gemini_service.build_script_from_lines(src, {
            "characters": CHARACTERS,
            "lines": [{"id": l["id"], "speaker": CHARACTERS[l["id"] % 5]["id"], "emotion": "neutral", "text": long_text} for l in src]}, total)

        def fake_shorten(items, label, keep_terms=None):
            asked["items"] = items
            return {it["id"]: "సరే సరే" for it in items if it["id"] % 2 == 0}  # only the even lines get a shorter version

        gemini_service.shorten_lines = fake_shorten
        tts_service.generate_speech = fake_tts
        voice_casting.edge_voice_pool = lambda lang: {"male": ["te-IN-MohanNeural"], "female": ["te-IN-ShrutiNeural"]}
        result = pipeline.process_video(INPUT, "telugu", "edge", work)

        segs = result["segments"]
        assert len(asked["items"]) == 6 and all(it["seconds"] < it["needed"] for it in asked["items"])
        assert [s["rewritten"] for s in segs] == [True, False, True, False, True, False]
        assert all(s["translated_text"] == "సరే సరే" for s in segs if s["rewritten"])
        # the played timeline never overlaps and no line starts before its source did
        for a, b in zip(segs, segs[1:]):
            assert a["start"] + a["dubbed_duration"] <= b["start"] + 1e-6, (a["index"], a["start"], a["dubbed_duration"], b["start"])
        assert all(s["start"] >= s["original_start"] - pipeline.LEAD_IN_SECONDS - 1e-9 and s["start"] - s["original_start"] <= video_service.MAX_DRIFT + 1e-9 for s in segs)
        t = result["timing"]
        assert t["lines"] == 6 and t["rewritten_lines"] == 3 and t["max_shift_seconds"] <= video_service.MAX_DRIFT + 1e-9

        # if the shortening call fails, the dub still completes and the scheduler keeps it tidy
        def broken(*a, **k):
            raise RuntimeError("Gemini is down")
        gemini_service.shorten_lines = broken
        again = pipeline.process_video(INPUT, "telugu", "edge", tempfile.mkdtemp())
        assert again["timing"]["rewritten_lines"] == 0
        for a, b in zip(again["segments"], again["segments"][1:]):
            assert a["start"] + a["dubbed_duration"] <= b["start"] + 1e-6
    finally:
        gemini_service.shorten_lines = REAL_SHORTEN
        shutil.rmtree(work, ignore_errors=True)


def test_colab_engine_is_tried_first_and_falls_back_to_the_next_engine():
    work = tempfile.mkdtemp()
    audio = os.path.join(work, "a.wav")
    open(audio, "wb").write(b"x")
    real_colab, real_stem = video_service.separate_vocals_colab, video_service.separate_vocals_stemsplit
    calls = []

    def fake(name, fail):
        def run(path, wd):
            calls.append(name)
            if fail:
                raise RuntimeError("down")
            v, b = os.path.join(wd, f"{name}_v.wav"), os.path.join(wd, f"{name}_b.wav")
            open(v, "wb").write(b"v")
            open(b, "wb").write(b"b")
            return v, b
        return run

    old_url, old_cache = os.environ.get("COLAB_STEM_URL"), os.environ.pop("STEM_CACHE_DIR", None)
    try:
        os.environ["COLAB_STEM_URL"] = "http://colab.invalid"
        video_service.separate_vocals_colab = fake("colab", False)
        video_service.separate_vocals_stemsplit = fake("stem", False)
        assert video_service.separate_vocals(audio, work)[2] == "colab-demucs" and calls == ["colab"]

        calls.clear()
        video_service.separate_vocals_colab = fake("colab", True)
        assert video_service.separate_vocals(audio, work)[2] == "stemsplit" and calls == ["colab", "stem"]

        calls.clear()
        del os.environ["COLAB_STEM_URL"]
        assert video_service.separate_vocals(audio, work)[2] == "stemsplit" and calls == ["stem"]
    finally:
        video_service.separate_vocals_colab, video_service.separate_vocals_stemsplit = real_colab, real_stem
        if old_url is not None:
            os.environ["COLAB_STEM_URL"] = old_url
        else:
            os.environ.pop("COLAB_STEM_URL", None)
        if old_cache is not None:
            os.environ["STEM_CACHE_DIR"] = old_cache
        shutil.rmtree(work, ignore_errors=True)


def test_split_parts_snap_to_the_real_pause_between_speakers():
    src = {"id": 0, "start": 10.0, "end": 14.0, "text": "x", "pauses": [[11.1, 11.3], [12.9, 13.1]]}
    times = gemini_service._clamp_parts([{"start": 10.0, "end": 12.6}, {"start": 12.6, "end": 14.0}], src)
    assert times == [(10.0, 12.9), (13.1, 14.0)], times
    far = {"id": 0, "start": 10.0, "end": 14.0, "text": "x", "pauses": [[10.45, 10.55]]}
    assert gemini_service._clamp_parts([{"start": 10.0, "end": 12.6}, {"start": 12.6, "end": 14.0}], far) == [(10.0, 12.6), (12.6, 14.0)]


def test_a_line_without_a_speaker_keeps_the_previous_speaker():
    data = {"characters": [{"id": "speaker_1", "gender": "male"}, {"id": "speaker_2", "gender": "male"}],
            "segments": [{"start": 0, "end": 1, "speaker": "speaker_2", "translated_text": "a"},
                         {"start": 1.5, "end": 2.5, "translated_text": "b"}]}
    out = gemini_service.normalise_script(data, 10.0)
    assert [s["speaker"] for s in out["segments"]] == ["speaker_2", "speaker_2"]


def test_boys_of_one_gender_get_different_pitch_from_their_persona():
    chars = [{"id": "a", "gender": "male", "age_group": "young", "archetype": "cool_hero", "voice_description": "deep, gruff"},
             {"id": "b", "gender": "male", "age_group": "young", "archetype": "young_boy", "voice_description": "bright, boyish"},
             {"id": "c", "gender": "male", "age_group": "young", "archetype": "default", "voice_description": ""}]
    cast = voice_casting.build_cast(chars, "gnani", "hindi")
    shifts = {k: v["pitch_semitones"] for k, v in cast.items()}
    assert shifts["a"] < shifts["c"] < shifts["b"], shifts
    assert len({v["voice_id"] for v in cast.values()}) == 3


def test_debug_summary_warns_when_vocals_were_not_separated():
    seg = {"index": 0, "speaker": "a", "start": 1.0, "end": 2.0, "original_start": 1.0, "shift_seconds": 0.0}
    result = {"segments": [seg], "cast": {"a": {"voice_id": "v", "gender": "male"}}, "timing": {},
              "separation_method": "ffmpeg-attenuated-original"}
    info = pipeline.debug_summary(result)
    assert info["warnings"] and info["cast"]["a"]["lines"] == 1


def test_dialogue_is_written_window_by_window_with_characters_carried_forward():
    lines = [{"id": 0, "start": 1.0, "end": 3.0, "text": "a"}, {"id": 1, "start": 4.0, "end": 6.0, "text": "b"},
             {"id": 2, "start": 12.0, "end": 14.0, "text": "c"}, {"id": 3, "start": 31.0, "end": 33.0, "text": "d"}]
    windows = gemini_service.split_into_windows(lines)
    assert [[l["id"] for l in w] for w in windows] == [[0, 1], [2], [3]]  # an empty 20-30 s window is skipped

    prompts = []

    class FakeFiles:
        def upload(self, file):
            return types.SimpleNamespace(name=None, uri="u", mime_type="video/mp4", state=None)

    class FakeModels:
        def generate_content(self, model, contents, config):
            prompts.append(contents[0])
            ids = [int(x) for x in re.findall(r"id=(\d+)", contents[0].split("TIMED TRANSCRIPT")[1].split("WORK IN")[0])]
            return types.SimpleNamespace(text=json.dumps({
                "detected_source_language": "English", "scene_summary": "s", "keep_terms": [],
                "characters": [{"id": "speaker_1", "gender": "male", "age_group": "young", "archetype": "default", "voice_description": "v"}],
                "lines": [{"id": i, "speaker": "speaker_1", "emotion": "neutral", "text": f"line {i}"} for i in ids]}))

    class FakeClient:
        def __init__(self, api_key=None, http_options=None):
            self.files, self.models = FakeFiles(), FakeModels()

    genai, gtypes = sys.modules["google.genai"], sys.modules["google.genai.types"]
    saved = (genai.Client, getattr(gtypes, "HttpOptions", None), getattr(gtypes, "GenerateContentConfig", None))
    genai.Client = FakeClient
    gtypes.HttpOptions = lambda **kw: kw
    gtypes.GenerateContentConfig = lambda **kw: kw
    os.environ["GEMINI_API_KEY"] = "test-key"
    try:
        script = REAL_ADAPT(lines, "video.mp4", "Hindi", 40.0)
    finally:
        genai.Client, gtypes.HttpOptions, gtypes.GenerateContentConfig = saved
    assert len(prompts) == 3
    assert "part 2 of 3" in prompts[1] and "speaker_1" in prompts[1].split("TASK")[0]  # earlier characters are handed on
    assert "Characters already identified" not in prompts[0]
    assert [s["translated_text"] for s in script["segments"]] == ["line 0", "line 1", "line 2", "line 3"]
    assert len(script["characters"]) == 1


def test_colab_client_checks_the_server_before_uploading_audio():
    import http.server, threading, io as _io, zipfile as _zip
    seen = []
    buf = _io.BytesIO()
    with _zip.ZipFile(buf, "w") as z:
        z.writestr("vocals.wav", b"v")
        z.writestr("background.wav", b"b")

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append(("GET", self.path, self.headers.get("ngrok-skip-browser-warning")))
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")

        def do_POST(self):
            seen.append(("POST", self.path, self.headers.get("X-API-Key")))
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200); self.end_headers(); self.wfile.write(buf.getvalue())

    server = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    work = tempfile.mkdtemp()
    audio = os.path.join(work, "a.wav")
    open(audio, "wb").write(b"x" * 2048)
    old = (os.environ.get("COLAB_STEM_URL"), os.environ.get("COLAB_STEM_KEY"))
    try:
        os.environ["COLAB_STEM_URL"], os.environ["COLAB_STEM_KEY"] = f"http://127.0.0.1:{server.server_port}/", "k"
        video_service.separate_vocals_colab(audio, work)
        assert [s[:2] for s in seen] == [("GET", "/"), ("POST", "/separate")] and seen[0][2] == "true" and seen[1][2] == "k", seen
        server.shutdown(); server.server_close()
        try:
            video_service.separate_vocals_colab(audio, work)
            raise AssertionError("an unreachable server must raise before any upload")
        except RuntimeError as e:
            assert "not reachable" in str(e)
    finally:
        for k, v in zip(("COLAB_STEM_URL", "COLAB_STEM_KEY"), old):
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"OK  {t.__name__}")
    print(f"\nall {len(tests)} offline tests passed")
