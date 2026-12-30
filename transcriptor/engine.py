"""Motor de transcripción: segmentación, proveedores y diarización.

Es el corazón del viejo `super_transcriptor_v2.py`, ahora multiplataforma:
- sin rutas hardcodeadas: todo sale de un `Config` (ver `configure()`);
- sin `fcntl` (los locks entre instancias viven en `cli.py` con filelock);
- temporales con `tempfile` en vez de /tmp;
- ffmpeg resuelto vía `ffmpeg_utils` (PATH o binario descargado);
- salida por `log()` redirigible (la GUI la captura con un callback).
"""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

import requests

from . import config as config_mod
from . import ffmpeg_utils

# tqdm solo tiene sentido en una terminal interactiva (modo CLI)
try:
    from tqdm import tqdm
    HAS_TQDM = True
except ImportError:
    HAS_TQDM = False

# Colores para la terminal
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
RESET = "\033[0m"

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")

_log_cb = None
_log_file = None


def set_log_callback(cb):
    """La GUI registra acá su callback; recibe líneas SIN códigos ANSI."""
    global _log_cb
    _log_cb = cb


def enable_file_log(path):
    """Duplica todo el log a un archivo (diagnóstico). Trunca si pasa 5 MB."""
    global _log_file
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
            path.unlink()
        _log_file = open(path, "a", encoding="utf-8", buffering=1)
    except OSError:
        _log_file = None


def disable_file_log():
    global _log_file
    if _log_file is not None:
        try:
            _log_file.close()
        except OSError:
            pass
        _log_file = None


def log(msg=""):
    plain = _ANSI_RE.sub("", str(msg))
    if _log_file is not None:
        try:
            _log_file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {plain}\n")
        except OSError:
            pass
    if _log_cb is not None:
        _log_cb(plain)
    else:
        print(msg)


def _use_tqdm():
    return (
        HAS_TQDM
        and _log_cb is None
        and sys.stdout is not None
        and sys.stdout.isatty()
    )


_progress_cb = None


def set_progress_callback(cb):
    """La GUI registra acá su callback de progreso.

    Recibe una copia del dict de progreso (archivo, etapa, segmento,
    segmentos_total, ...) en cada actualización. Se invoca desde el hilo
    worker: la GUI debe puentearlo con señales Qt.
    """
    global _progress_cb
    _progress_cb = cb


def _notify_progress(data):
    if _progress_cb is not None:
        try:
            _progress_cb(dict(data))
        except Exception:
            pass


# --- Estado configurable (se setea con configure()) ---------------------------
CFG = None
AUDIOS_DIR = None
TRANSCRIPTIONS_DIR = None
PROCESSED_DIR = None
PROGRESS_DIR = None
LOG_FILE = None

GROQ_API_KEY = None
CLOUDFLARE_API_KEY = None
CLOUDFLARE_ACCOUNT_ID = None
GLADIA_API_KEY = None
DEEPGRAM_API_KEY = None
ASSEMBLYAI_API_KEY = None
ELEVENLABS_API_KEY = None
SPEECHMATICS_API_KEY = None

# Speechmatics does not detect the language: each job needs one. "es+en" uses its
# bilingual Spanish-English model (see _speechmatics_language).
SPEECHMATICS_LANG = "es+en"

FFMPEG = None  # ruta al binario, resuelta en configure()


def configure(cfg):
    """Inyecta la configuración (rutas + keys) y resuelve ffmpeg."""
    global CFG, AUDIOS_DIR, TRANSCRIPTIONS_DIR, PROCESSED_DIR
    global PROGRESS_DIR, LOG_FILE
    global GROQ_API_KEY, CLOUDFLARE_API_KEY, CLOUDFLARE_ACCOUNT_ID, GLADIA_API_KEY, DEEPGRAM_API_KEY, ASSEMBLYAI_API_KEY
    global ELEVENLABS_API_KEY, SPEECHMATICS_API_KEY
    global SPEECHMATICS_LANG, FFMPEG

    CFG = cfg
    AUDIOS_DIR = cfg.audios_dir
    TRANSCRIPTIONS_DIR = cfg.transcriptions_dir
    PROCESSED_DIR = cfg.processed_dir
    PROGRESS_DIR = cfg.progress_dir
    LOG_FILE = cfg.log_file

    GROQ_API_KEY = cfg.get_key("groq")
    CLOUDFLARE_API_KEY = cfg.get_key("cloudflare")
    CLOUDFLARE_ACCOUNT_ID = cfg.get_key(config_mod.CLOUDFLARE_ACCOUNT)
    GLADIA_API_KEY = cfg.get_key("gladia")
    DEEPGRAM_API_KEY = cfg.get_key("deepgram")
    ASSEMBLYAI_API_KEY = cfg.get_key("assemblyai")
    ELEVENLABS_API_KEY = cfg.get_key("elevenlabs")
    SPEECHMATICS_API_KEY = cfg.get_key("speechmatics")

    SPEECHMATICS_LANG = cfg.speechmatics_lang
    FFMPEG = ffmpeg_utils.find_ffmpeg(cfg)


# --- Progreso por instancia ---------------------------------------------------
class Progress:
    """Registra el avance de esta instancia en un JSON dentro de progress/.

    El archivo se crea recién cuando la instancia toma un audio, se actualiza
    en cada etapa, y se borra al terminar sin errores. Si algo falla, queda en
    disco con el detalle del error para diagnóstico.
    """

    def __init__(self):
        self.path = None
        self.data = {}

    def start(self, file_name):
        PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
        self.path = PROGRESS_DIR / f"instancia_{os.getpid()}.json"
        self.data = {
            "pid": os.getpid(),
            "archivo": file_name,
            "inicio": time.strftime("%Y-%m-%d %H:%M:%S"),
            "actualizado": None,
            "etapa": "inicio",
            "segmento": None,
            "segmentos_total": None,
            "avisos": [],
            "error": None,
        }
        self._write()

    def update(self, etapa=None, segmento=None, segmentos_total=None):
        if self.path is None:
            return
        if etapa is not None:
            self.data["etapa"] = etapa
        if segmento is not None:
            self.data["segmento"] = segmento
        if segmentos_total is not None:
            self.data["segmentos_total"] = segmentos_total
        self._write()

    def warn(self, msg):
        """Anota un problema no fatal (p.ej. un proveedor que falló)."""
        if self.path is None:
            return
        self.data["avisos"].append(f"{time.strftime('%H:%M:%S')} {msg}")
        self._write()

    def fail(self, msg):
        """Registra el error y DEJA el archivo en disco para diagnóstico."""
        if self.path is None:
            return
        self.data["etapa"] = "error"
        self.data["error"] = msg
        self._write()
        self.path = None

    def finish(self):
        """Terminó sin errores: borrar el archivo de progreso."""
        if self.path is None:
            return
        try:
            self.path.unlink()
        except OSError:
            pass
        self.path = None

    def _write(self):
        self.data["actualizado"] = time.strftime("%Y-%m-%d %H:%M:%S")
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.path)
        _notify_progress(self.data)


PROGRESS = Progress()


_LAST_SPLIT_STDERR = ""


def split_audio(file_path):
    """Divide el audio en segmentos de 10 min para evitar límites de tamaño de las APIs."""
    global _LAST_SPLIT_STDERR
    _LAST_SPLIT_STDERR = ""
    temp_dir = Path(tempfile.mkdtemp(prefix=f"seg_{os.getpid()}_"))
    if not FFMPEG:
        log(f"{RED}❌ ffmpeg no está disponible. Instalalo o descargalo desde la configuración.{RESET}")
        return [], temp_dir
    cmd = [
        FFMPEG, "-i", str(file_path), "-vn", "-f", "segment",
        "-segment_time", "600", "-acodec", "libmp3lame", "-q:a", "2",
        str(temp_dir / "seg_%03d.mp3"), "-y"
    ]
    proc = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        env=ffmpeg_utils.subprocess_env(),
        **ffmpeg_utils.SUBPROCESS_FLAGS,
    )
    segments = sorted(list(temp_dir.glob("*.mp3")))
    if proc.returncode != 0 or not segments:
        err = proc.stderr.decode("utf-8", errors="replace")[-500:] if proc.stderr else ""
        _LAST_SPLIT_STDERR = err
        if _is_no_audio_error(err):
            # Video sin pista de audio: no es un fallo de ffmpeg, lo maneja
            # process_file. No ensuciar el log con el stderr completo.
            return segments, temp_dir
        log(f"{RED}❌ ffmpeg falló (rc={proc.returncode}). stderr:{RESET}\n{err}")
    return segments, temp_dir


def _is_no_audio_error(stderr_text):
    """El archivo no tiene NINGUNA pista de audio (p.ej. video de pantalla
    grabado sin micrófono ni loopback): ffmpeg falla con este mensaje al
    intentar extraer audio."""
    return "does not contain any stream" in (stderr_text or "")


# Providers with an account problem (out of credit / key rejected) since the last
# pop_account_issues(). The GUI reports them: another provider ends up doing the
# job, so otherwise nobody would notice.
_ACCOUNT_ISSUES = {}
_LAST_ERROR = ""


def pop_account_issues():
    """Returns {provider: "credit" | "auth"} and clears the list."""
    issues = dict(_ACCOUNT_ISSUES)
    _ACCOUNT_ISSUES.clear()
    return issues


def _http_fail(provider, res):
    """Records why a request failed. Returns None (= the provider failed)."""
    global _LAST_ERROR
    body = " ".join((res.text or "").split())[:200]
    _LAST_ERROR = f"HTTP {res.status_code} {body}"
    low = body.lower()
    if res.status_code == 402 or any(
        w in low for w in ("credit", "balance", "quota", "top up", "payment")
    ):
        _ACCOUNT_ISSUES[provider] = "credit"
    elif res.status_code in (401, 403):
        _ACCOUNT_ISSUES[provider] = "auth"
    return None


def _error_suffix():
    return f" {_LAST_ERROR}" if _LAST_ERROR else ""


def _speechmatics_language():
    if SPEECHMATICS_LANG == "es+en":
        return {"language": "es", "domain": "bilingual-en"}
    return {"language": SPEECHMATICS_LANG}


def transcribe_with_provider(file_path, provider, diarize=False, offset_sec=0):
    """Intenta transcribir un segmento con un proveedor específico.

    Si diarize=True y el proveedor lo soporta, devuelve una lista de dicts:
        [{"speaker": int, "start": float, "end": float, "text": str}, ...]
    En caso contrario (o si falla la diarización) devuelve el texto plano (str)
    o None si hubo un error total.
    """
    global _LAST_ERROR
    _LAST_ERROR = ""
    try:
        if provider == "groq":
            url = "https://api.groq.com/openai/v1/audio/transcriptions"
            headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
            with open(file_path, "rb") as f:
                res = requests.post(
                    url,
                    headers=headers,
                    files={"file": f, "model": (None, "whisper-large-v3")},
                    timeout=60,
                )
                if res.status_code == 429:
                    return "RATE_LIMIT"
                if res.status_code != 200:
                    return _http_fail(provider, res)
                return res.json().get("text")

        elif provider == "cloudflare":
            return _transcribe_cloudflare(file_path)

        elif provider == "gladia":
            headers = {"x-gladia-key": GLADIA_API_KEY}

            # Paso 1: subir el audio a /v2/upload
            with open(file_path, "rb") as f:
                up = requests.post(
                    "https://api.gladia.io/v2/upload",
                    headers=headers,
                    # Explicit content type: without it Gladia answers 400
                    # "Missing audio file".
                    files={"audio": (Path(file_path).name, f, "audio/mpeg")},
                    timeout=120,
                )
            if up.status_code != 200:
                return _http_fail(provider, up)
            audio_url = up.json().get("audio_url")
            if not audio_url:
                return None

            # Paso 2: lanzar el job /v2/pre-recorded
            body = {
                "audio_url": audio_url,
                "language_config": {
                    "languages": ["es", "en"],
                    "code_switching": True,
                },
            }
            if diarize:
                body["diarization"] = True

            res = requests.post(
                "https://api.gladia.io/v2/pre-recorded",
                headers={**headers, "Content-Type": "application/json"},
                json=body,
                timeout=60,
            )
            if res.status_code not in (200, 201):
                return _http_fail(provider, res)
            res_url = res.json().get("result_url")
            if not res_url:
                return None

            # Paso 3: poll del resultado (hasta ~6 min para segmentos de 10 min)
            for _ in range(180):
                poll = requests.get(res_url, headers=headers, timeout=30).json()
                status = poll.get("status")
                if status == "done":
                    transcription = poll.get("result", {}).get("transcription", {})
                    if diarize:
                        utterances = transcription.get("utterances", [])
                        if not utterances:
                            return None
                        return [
                            {
                                "speaker": u.get("speaker", 0),
                                "start": round(u["start"] + offset_sec, 3),
                                "end": round(u["end"] + offset_sec, 3),
                                "text": u.get("text", "").strip(),
                            }
                            for u in utterances
                            if u.get("text", "").strip()
                        ]
                    return transcription.get("full_transcript")
                if status == "error":
                    return None
                time.sleep(2)
            return None

        elif provider == "deepgram":
            # language=multi habilita code-switching en nova-3 (ES/EN/PT/etc.),
            # clave para hablantes con acento o que mezclan idiomas.
            if diarize:
                url = (
                    "https://api.deepgram.com/v1/listen"
                    "?smart_format=true&language=multi"
                    "&diarize=true&utterances=true&model=nova-3"
                )
            else:
                url = (
                    "https://api.deepgram.com/v1/listen"
                    "?smart_format=true&language=multi&model=nova-3"
                )
            headers = {
                "Authorization": f"Token {DEEPGRAM_API_KEY}",
                "Content-Type": "audio/mpeg",
            }
            with open(file_path, "rb") as f:
                res = requests.post(url, headers=headers, data=f, timeout=60)

            if res.status_code != 200:
                return _http_fail(provider, res)

            data = res.json()
            alternatives = data.get("results", {}).get("channels", [{}])[0].get("alternatives", [{}])[0]

            if diarize:
                utterances = data.get("results", {}).get("utterances", [])
                if utterances:
                    return [
                        {
                            "speaker": u["speaker"],
                            "start": round(u["start"] + offset_sec, 3),
                            "end": round(u["end"] + offset_sec, 3),
                            "text": u["transcript"].strip(),
                        }
                        for u in utterances
                        if u.get("transcript", "").strip()
                    ]
                # Si no hay utterances, devolvemos None para que haga fallback
                return None

            return alternatives.get("transcript")

        elif provider == "assemblyai":
            headers = {"authorization": ASSEMBLYAI_API_KEY}

            # Paso 1: subir el audio a /v2/upload
            with open(file_path, "rb") as f:
                up = requests.post(
                    "https://api.assemblyai.com/v2/upload",
                    headers=headers,
                    data=f,
                    timeout=120,
                )
            if up.status_code != 200:
                return _http_fail(provider, up)
            audio_url = up.json().get("upload_url")
            if not audio_url:
                return None

            # Paso 2: lanzar el job de transcripción
            body = {
                "audio_url": audio_url,
                "language_detection": True,  # ES/EN/etc. automático
            }
            if diarize:
                body["speaker_labels"] = True
            res = requests.post(
                "https://api.assemblyai.com/v2/transcript",
                headers={**headers, "content-type": "application/json"},
                json=body,
                timeout=60,
            )
            if res.status_code not in (200, 201):
                return _http_fail(provider, res)
            tid = res.json().get("id")
            if not tid:
                return None

            # Paso 3: poll del resultado (start/end vienen en milisegundos)
            poll_url = f"https://api.assemblyai.com/v2/transcript/{tid}"
            for _ in range(180):
                poll = requests.get(poll_url, headers=headers, timeout=30).json()
                status = poll.get("status")
                if status == "completed":
                    if diarize:
                        utterances = poll.get("utterances") or []
                        if not utterances:
                            return None
                        return [
                            {
                                "speaker": u.get("speaker", 0),
                                "start": round(u["start"] / 1000 + offset_sec, 3),
                                "end": round(u["end"] / 1000 + offset_sec, 3),
                                "text": u.get("text", "").strip(),
                            }
                            for u in utterances
                            if u.get("text", "").strip()
                        ]
                    return poll.get("text")
                if status == "error":
                    return None
                time.sleep(2)
            return None

        elif provider == "elevenlabs":
            # Scribe es síncrono (sin polling) y devuelve resultados a nivel de
            # palabra con speaker_id; agrupamos palabras en utterances.
            headers = {"xi-api-key": ELEVENLABS_API_KEY}
            data = {"model_id": "scribe_v1"}
            if diarize:
                data["diarize"] = "true"
            with open(file_path, "rb") as f:
                res = requests.post(
                    "https://api.elevenlabs.io/v1/speech-to-text",
                    headers=headers,
                    data=data,
                    files={"file": f},
                    timeout=300,
                )
            if res.status_code == 429:
                return "RATE_LIMIT"
            if res.status_code != 200:
                return _http_fail(provider, res)
            payload = res.json()

            if diarize:
                words = payload.get("words") or []
                utterances = []
                cur = None
                for w in words:
                    if w.get("type") == "audio_event":
                        continue
                    # "speaker_0" -> "0" para que quede "Speaker 0" como Deepgram
                    spk = str(w.get("speaker_id", "speaker_0")).replace("speaker_", "")
                    if cur is None or spk != cur["speaker"]:
                        if cur and cur["text"].strip():
                            utterances.append(cur)
                        cur = {
                            "speaker": spk,
                            "start": w.get("start", 0.0),
                            "end": w.get("end", 0.0),
                            "text": w.get("text", ""),
                        }
                    else:
                        cur["text"] += w.get("text", "")
                        cur["end"] = w.get("end", cur["end"])
                if cur and cur["text"].strip():
                    utterances.append(cur)
                if not utterances:
                    return None
                # start/end ya vienen en segundos
                return [
                    {
                        "speaker": u["speaker"],
                        "start": round(u["start"] + offset_sec, 3),
                        "end": round(u["end"] + offset_sec, 3),
                        "text": u["text"].strip(),
                    }
                    for u in utterances
                    if u["text"].strip()
                ]
            return payload.get("text")

        elif provider == "speechmatics":
            headers = {"Authorization": f"Bearer {SPEECHMATICS_API_KEY}"}
            config = {
                "type": "transcription",
                "transcription_config": {
                    **_speechmatics_language(),
                    "operating_point": "enhanced",
                },
            }
            if diarize:
                config["transcription_config"]["diarization"] = "speaker"

            # Paso 1: enviar el job
            with open(file_path, "rb") as f:
                sub = requests.post(
                    "https://asr.api.speechmatics.com/v2/jobs",
                    headers=headers,
                    data={"config": json.dumps(config)},
                    files={"data_file": f},
                    timeout=120,
                )
            if sub.status_code == 429:
                return "RATE_LIMIT"
            if sub.status_code not in (200, 201):
                return _http_fail(provider, sub)
            job_id = sub.json().get("id")
            if not job_id:
                return None

            # Paso 2: poll del estado del job
            status_url = f"https://asr.api.speechmatics.com/v2/jobs/{job_id}"
            done = False
            for _ in range(180):
                jr = requests.get(status_url, headers=headers, timeout=30).json()
                st = jr.get("job", {}).get("status")
                if st == "done":
                    done = True
                    break
                if st in ("rejected", "expired", "deleted"):
                    return None
                time.sleep(2)
            if not done:
                return None

            # Paso 3: bajar la transcripción
            if not diarize:
                tr = requests.get(
                    f"{status_url}/transcript",
                    headers=headers, params={"format": "txt"}, timeout=60,
                )
                tr.encoding = "utf-8"  # sent without charset; requests assumes latin-1
                return tr.text if tr.status_code == 200 else _http_fail(provider, tr)

            tr = requests.get(
                f"{status_url}/transcript",
                headers=headers, params={"format": "json-v2"}, timeout=60,
            )
            if tr.status_code != 200:
                return _http_fail(provider, tr)
            results = tr.json().get("results", [])

            # json-v2 da items por palabra/puntuación con speaker "S1","S2";
            # los agrupamos en utterances por hablante.
            utterances = []
            cur = None
            for item in results:
                alt = (item.get("alternatives") or [{}])[0]
                spk = alt.get("speaker", "UU")
                content = alt.get("content", "")
                is_punct = item.get("type") == "punctuation"
                start = item.get("start_time", 0.0)
                end = item.get("end_time", start)
                if cur is None or (spk != cur["speaker"] and not is_punct):
                    if cur and cur["text"].strip():
                        utterances.append(cur)
                    cur = {"speaker": spk, "start": start, "end": end, "text": content}
                else:
                    cur["text"] += ("" if is_punct else " ") + content
                    cur["end"] = end
            if cur and cur["text"].strip():
                utterances.append(cur)
            if not utterances:
                return None
            return [
                {
                    "speaker": str(u["speaker"]).replace("S", ""),
                    "start": round(u["start"] + offset_sec, 3),
                    "end": round(u["end"] + offset_sec, 3),
                    "text": u["text"].strip(),
                }
                for u in utterances
                if u["text"].strip()
            ]

    except Exception as exc:
        _LAST_ERROR = f"{type(exc).__name__}: {exc}"[:200]
        return None
    return None


def _transcribe_cloudflare(file_path):
    """Whisper large v3 turbo en Cloudflare Workers AI (sin diarización).

    Plan gratis: 10.000 neurons por día (~214 min de audio, se renuevan a las
    00:00 UTC). Pasado eso responde el error 4006 y no cobra: se toma como
    límite y se sigue con el próximo proveedor. El segmento se pasa a mono
    16 kHz / 48 kbps (Whisper no necesita más) para que el pedido, que va en
    base64 dentro de un JSON, pese ~5 MB en vez de ~20.
    """
    with tempfile.TemporaryDirectory(prefix="cf_") as tmp:
        liviano = Path(tmp) / "audio.mp3"
        proc = subprocess.run(
            [FFMPEG, "-i", str(file_path), "-vn", "-ac", "1", "-ar", "16000",
             "-c:a", "libmp3lame", "-b:a", "48k", str(liviano), "-y"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=ffmpeg_utils.subprocess_env(),
            **ffmpeg_utils.SUBPROCESS_FLAGS,
        )
        if proc.returncode != 0:
            return None
        audio = base64.b64encode(liviano.read_bytes()).decode()
    res = requests.post(
        f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}"
        "/ai/run/@cf/openai/whisper-large-v3-turbo",
        headers={"Authorization": f"Bearer {CLOUDFLARE_API_KEY}"},
        json={"audio": audio},
        timeout=300,
    )
    if res.status_code == 429 or "4006" in res.text or "free allocation" in res.text.lower():
        return "RATE_LIMIT"
    if res.status_code != 200:
        return _http_fail("cloudflare", res)
    return ((res.json().get("result") or {}).get("text") or "").strip() or None


def fmt_vtt_time(seconds):
    """Convierte segundos a formato WebVTT: hh:mm:ss.mmm"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def fmt_txt_time(seconds):
    """Convierte segundos a formato legible: hh:mm:ss"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def build_diarization_outputs(utterances):
    """Genera contenido VTT, TXT y JSON a partir de una lista de utterances."""
    # --- VTT ---
    vtt_lines = ["WEBVTT", ""]
    for u in utterances:
        start = fmt_vtt_time(u["start"])
        end = fmt_vtt_time(u["end"])
        vtt_lines.append(f"{start} --> {end}")
        vtt_lines.append(f"<v Speaker {u['speaker']}>{u['text']}")
        vtt_lines.append("")

    # --- TXT legible ---
    txt_lines = []
    for u in utterances:
        t = fmt_txt_time(u["start"])
        txt_lines.append(f"[{t}] Speaker {u['speaker']}: {u['text']}")

    # --- JSON estructurado ---
    json_content = json.dumps({"diarized": True, "utterances": utterances}, ensure_ascii=False, indent=2)

    return "\n".join(vtt_lines), "\n".join(txt_lines), json_content


def build_fallback_outputs(segment_texts, segment_duration=600):
    """Genera VTT, TXT y JSON a partir de textos planos de segmentos (sin diarización).
    Usa el índice del segmento para estimar timestamps aproximados."""
    # --- VTT ---
    vtt_lines = ["WEBVTT", ""]
    for idx, text in enumerate(segment_texts):
        start = idx * segment_duration
        end = start + segment_duration
        vtt_lines.append(f"{fmt_vtt_time(start)} --> {fmt_vtt_time(end)}")
        vtt_lines.append(text)
        vtt_lines.append("")

    # --- TXT ---
    txt_lines = []
    for idx, text in enumerate(segment_texts):
        t = fmt_txt_time(idx * segment_duration)
        txt_lines.append(f"[{t}] {text}")

    # --- JSON ---
    segments = [
        {"start": idx * segment_duration, "end": (idx + 1) * segment_duration, "text": text}
        for idx, text in enumerate(segment_texts)
    ]
    json_content = json.dumps({"diarized": False, "segments": segments}, ensure_ascii=False, indent=2)

    return "\n".join(vtt_lines), "\n".join(txt_lines), json_content


def process_file(file_path):
    """Procesa un audio.

    Devuelve (todos truthy salvo el fallo):
      "ok"           → transcripción generada
      "no_audio"     → el archivo no tiene pista de audio (se archiva sin más)
      False          → falló (el archivo NO se mueve a procesados)
    """
    log(f"\n{YELLOW}📂 Procesando:{RESET} {file_path.name}")
    PROGRESS.update(etapa="segmentando audio")

    segments, temp_dir = split_audio(file_path)
    if not segments:
        try:
            temp_dir.rmdir()
        except OSError:
            pass
        if _is_no_audio_error(_LAST_SPLIT_STDERR):
            # Sin pista de audio no hay nada que transcribir. Archivar y
            # registrar para no reintentarlo en cada barrido.
            log(
                f"{YELLOW}⚠️  {file_path.name}: no tiene pista de audio; "
                f"nada para transcribir. Lo muevo a procesados.{RESET}"
            )
            os.rename(file_path, PROCESSED_DIR / file_path.name)
            with open(LOG_FILE, "a") as log_f:
                ts = time.strftime("%Y-%m-%d %H:%M:%S")
                log_f.write(f"{file_path.name} | {ts} | SIN AUDIO\n")
            return "no_audio"
        log(
            f"{RED}🚫 No se generaron segmentos. Abortando este archivo "
            f"(NO se mueve a procesados).{RESET}"
        )
        PROGRESS.fail("ffmpeg no generó segmentos (¿archivo corrupto o ffmpeg ausente?)")
        return False

    providers = [
        ("groq", GROQ_API_KEY),
        ("cloudflare", CLOUDFLARE_API_KEY and CLOUDFLARE_ACCOUNT_ID),
        ("gladia", GLADIA_API_KEY),
        ("deepgram", DEEPGRAM_API_KEY),
        ("assemblyai", ASSEMBLYAI_API_KEY),
        ("elevenlabs", ELEVENLABS_API_KEY),
        ("speechmatics", SPEECHMATICS_API_KEY),
    ]

    pbar = tqdm(total=len(segments), desc="Progreso", unit="seg") if _use_tqdm() else None

    # ------------------------------------------------------------------
    # 1) Intentar diarización para TODOS los segmentos, probando proveedores en orden
    # ------------------------------------------------------------------
    diarization_providers = []
    if DEEPGRAM_API_KEY:
        diarization_providers.append("deepgram")
    if GLADIA_API_KEY:
        diarization_providers.append("gladia")
    if ASSEMBLYAI_API_KEY:
        diarization_providers.append("assemblyai")
    if ELEVENLABS_API_KEY:
        diarization_providers.append("elevenlabs")
    if SPEECHMATICS_API_KEY:
        diarization_providers.append("speechmatics")

    all_utterances = []
    diarization_ok = bool(diarization_providers)

    if diarization_ok:
        PROGRESS.update(etapa="diarizando", segmentos_total=len(segments))
        for idx, seg in enumerate(segments):
            offset = idx * 600
            PROGRESS.update(segmento=idx + 1)
            segment_utterances = None
            for p_name in diarization_providers:
                result = transcribe_with_provider(seg, p_name, diarize=True, offset_sec=offset)
                if isinstance(result, list) and result:
                    segment_utterances = result
                    break
                log(
                    f"\n{YELLOW}⚠️ Diarización con {p_name.upper()} falló en "
                    f"segmento {idx + 1}/{len(segments)}.{_error_suffix()}{RESET}"
                )
                PROGRESS.warn(
                    f"diarización con {p_name} falló en segmento {idx + 1}/{len(segments)}{_error_suffix()}"
                )

            if segment_utterances is not None:
                all_utterances.extend(segment_utterances)
                if pbar:
                    pbar.update(1)
            else:
                diarization_ok = False
                if pbar:
                    pbar.n = 0  # reset barra para re-procesar
                break

    # ------------------------------------------------------------------
    # 2) Si la diarización falló en algún segmento, caemos a texto plano
    # ------------------------------------------------------------------
    if not diarization_ok:
        PROGRESS.update(
            etapa="transcribiendo sin diarización",
            segmento=0,
            segmentos_total=len(segments),
        )
        all_utterances = []
        full_transcript = []
        overall_success = True

        for idx, seg in enumerate(segments):
            PROGRESS.update(segmento=idx + 1)
            segment_text = None
            for p_name, p_key in providers:
                if not p_key:
                    continue

                result = transcribe_with_provider(seg, p_name)

                if result == "RATE_LIMIT":
                    log(
                        f"\n{RED}⚠️ {p_name.upper()} alcanzó el límite.{RESET} "
                        f"Probando siguiente..."
                    )
                    PROGRESS.warn(f"{p_name} con rate limit en segmento {idx + 1}")
                    continue
                elif result:
                    segment_text = result
                    break
                else:
                    log(f"\n{RED}❌ {p_name.upper()} falló.{_error_suffix()}{RESET}")
                    PROGRESS.warn(f"{p_name} falló en segmento {idx + 1}")

            if segment_text:
                full_transcript.append(segment_text)
                if pbar:
                    pbar.update(1)
            else:
                overall_success = False
                break

        if pbar:
            pbar.close()

        if overall_success:
            PROGRESS.update(etapa="guardando transcripción")
            vtt_content, txt_content, json_content = build_fallback_outputs(full_transcript)
            out_vtt = TRANSCRIPTIONS_DIR / f"{file_path.stem}.vtt"
            out_txt = TRANSCRIPTIONS_DIR / f"{file_path.stem}.txt"
            out_json = TRANSCRIPTIONS_DIR / f"{file_path.stem}.json"
            out_vtt.write_text(vtt_content, encoding="utf-8")
            out_txt.write_text(txt_content, encoding="utf-8")
            out_json.write_text(json_content, encoding="utf-8")
            os.rename(file_path, PROCESSED_DIR / file_path.name)
            with open(LOG_FILE, "a") as log_f:
                ts = time.strftime("%Y-%m-%d %H:%M:%S")
                log_f.write(f"{file_path.name} | {ts}\n")
            log(
                f"{GREEN}✅ Transcripción completada (sin diarización).{RESET}\n"
                f"   VTT  → {out_vtt.name}\n"
                f"   TXT  → {out_txt.name}\n"
                f"   JSON → {out_json.name}"
            )
        else:
            log(
                f"{RED}🚫 No se pudo procesar el archivo con ninguna IA disponible.{RESET}"
            )
            PROGRESS.fail("ningún proveedor pudo transcribir el archivo")

        # Limpieza
        for f in segments:
            f.unlink()
        temp_dir.rmdir()
        if overall_success:
            return "ok"
        return False

    # ------------------------------------------------------------------
    # 3) Diarización exitosa: generar VTT + TXT
    # ------------------------------------------------------------------
    if pbar:
        pbar.close()

    PROGRESS.update(etapa="guardando transcripción")
    vtt_content, txt_content, json_content = build_diarization_outputs(all_utterances)

    out_vtt = TRANSCRIPTIONS_DIR / f"{file_path.stem}.vtt"
    out_txt = TRANSCRIPTIONS_DIR / f"{file_path.stem}.txt"
    out_json = TRANSCRIPTIONS_DIR / f"{file_path.stem}.json"
    out_vtt.write_text(vtt_content, encoding="utf-8")
    out_txt.write_text(txt_content, encoding="utf-8")
    out_json.write_text(json_content, encoding="utf-8")

    os.rename(file_path, PROCESSED_DIR / file_path.name)
    with open(LOG_FILE, "a") as log_f:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        log_f.write(f"{file_path.name} | {ts}\n")

    log(
        f"{GREEN}✅ Transcripción con diarización completada.{RESET}\n"
        f"   VTT  → {out_vtt.name}\n"
        f"   TXT  → {out_txt.name}\n"
        f"   JSON → {out_json.name}"
    )

    # Limpieza
    for f in segments:
        f.unlink()
    temp_dir.rmdir()
    return "ok"


# --- Helpers compartidos por el modo cron (cli) y el watcher (GUI) ------------

def load_processed_set():
    """Nombres de archivos ya procesados según done_transcriptions.txt."""
    if not LOG_FILE.exists():
        return set()
    processed = set()
    for line in LOG_FILE.read_text().splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # Formato nuevo: "nombre_archivo | YYYY-MM-DD HH:MM:SS"
        # Formato viejo: "nombre_archivo"
        processed.add(stripped.split("|")[0].strip())
    return processed


def pending_files():
    """Audios en AUDIOS_DIR que todavía no fueron procesados."""
    processed = load_processed_set()
    return [
        f
        for f in sorted(AUDIOS_DIR.glob("*"))
        if f.is_file()
        and f.suffix.lower() in config_mod.VALID_EXTENSIONS
        and f.name not in processed
    ]


def run_one(file_path):
    """Procesa un archivo manejando el registro de progreso.

    Devuelve lo mismo que process_file: "ok", "no_audio" o False.
    """
    PROGRESS.start(file_path.name)
    try:
        status = process_file(file_path)
        if status:
            PROGRESS.finish()
        # Si process_file devolvió False, ya registró el error y el archivo
        # de progreso queda en disco para diagnóstico.
        return status
    except Exception:
        PROGRESS.fail(traceback.format_exc())
        log(f"{RED}❌ Excepción procesando {file_path.name}:{RESET}\n{traceback.format_exc()}")
        return False
