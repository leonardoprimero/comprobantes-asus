"""Reads receipts by driving the `claude` CLI, using the subscription on this box.

No API key is involved anywhere in this file. Every call shells out to the
`claude` binary, which authenticates with whatever account logged in on this
machine.

Three decisions here were settled by measurement, not by argument, on the full
126-receipt corpus (2026-08-05). They look arbitrary if you only read the code,
so each is explained where it lives:

  * the receipt is always written to the SAME filename            -> see SPOOL_*
  * the model is pinned rather than inherited                     -> see CLAUDE_MODEL

Y una que no es de costo sino de aislamiento, y por eso no se puede configurar:
cada comprobante estrena su propia sesión de Claude, siempre. Este endpoint
atiende a varios clientes; compartir conversación sería dejar que el modelo vea
el comprobante de uno mientras procesa el del otro.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from prompt import EXPECTED_FIELDS, EXTRACTION_PROMPT

logger = logging.getLogger("comprobantes-asus.ocr")

CLAUDE_BIN = os.getenv("CLAUDE_BIN", "/usr/bin/claude")

# Pinned on purpose. The corpus was validated on Opus 5, and the difference
# between models here is not a matter of taste: on the very first receipt we
# tried, Haiku 4.5 turned a DNI printed on the slip into an invented CUIL --
# complete with a fabricated check digit and a *higher* stated confidence than
# Opus, which had correctly left the field empty. That value would have gone
# into a customer's spreadsheet and then been validated against ARCA as if it
# were real. Inheriting "whatever the account default happens to be" means that
# regression can arrive silently on an ordinary Tuesday.
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5").strip()

# AISLAMIENTO ENTRE CLIENTES. Una sesión nueva por comprobante, SIEMPRE, y por
# eso no es configurable.
#
# Este servicio atiende a varios clientes por el mismo endpoint. Si dos
# comprobantes compartieran una conversación de Claude, el modelo vería el
# comprobante del cliente anterior mientras procesa el siguiente: los datos de
# uno podrían aparecer en la extracción del otro. Que eso no pase no puede
# depender de que una variable de entorno siga bien puesta — tiene que ser
# imposible de configurar mal.
#
# La medición además coincide: reanudar mete el comprobante anterior adentro del
# prefijo cacheado, lo cambia, y obliga a reescribir ~20k tokens a 2x.
#   sesión nueva + caché tibia   $0.041      reanudada   $0.240
# O sea que compartir sesión era más caro Y menos seguro. No había ningún
# argumento a favor.

CLAUDE_TIMEOUT = int(os.getenv("CLAUDE_TIMEOUT", "180"))

# Deliberately empty by default. `--setting-sources project` was tried once and
# moved the context by 7% while costing slightly more, and it was NOT part of
# the 126-receipt run. What actually keeps this bot free of personal config is
# the dedicated system user with its own empty HOME (and ProtectHome in the unit
# file). Ship what was measured; leave the untested flag opt-in.
CLAUDE_SETTING_SOURCES = os.getenv("CLAUDE_SETTING_SOURCES", "").strip()

# Claude runs here rather than in a repository, so no CLAUDE.md, hook or project
# setting can reach into an extraction and change what comes back.
WORKDIR = Path(os.getenv("CLAUDE_WORKDIR", "/var/lib/comprobantes-asus/work"))
SPOOL = Path(os.getenv("CLAUDE_SPOOL", "/var/lib/comprobantes-asus/spool"))

# THE COST DECISION. Every receipt is written to one of these two fixed names.
#
# The prompt cache is a prefix match, and the file path is inside the prompt. A
# unique temp filename per receipt therefore changes the prefix on every single
# call, invalidating the ~63k-token tail and forcing it to be re-written at 2x.
# Holding the name still costs nothing and keeps the cache:
#
#   unique path per receipt   $0.17        fixed path   $0.067
#
# Safe because calls are serialised below: only one receipt is ever on disk
# under these names at a time, and it is deleted as soon as the read returns.
SPOOL_IMAGE = "actual.jpg"
SPOOL_PDF = "actual.pdf"

# How many callers may be waiting behind the in-flight one before we stop
# accepting. Claude takes ~17s per receipt and calls are serialised, so an
# unbounded queue turns into HTTP timeouts at the caller -- which is the worst
# outcome, because a timeout tells the caller nothing while a refusal tells it
# to use its fallback immediately. Refusing fast is a feature.
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "3"))

PDF_MIMES = {"application/pdf"}
IMAGE_MIMES = {"image/jpeg", "image/jpg", "image/png", "image/webp"}

# Belt and braces against the CLI's conversational habits. The extraction prompt
# already says "respond ONLY with valid JSON", but the assistant's default
# disposition is to explain itself, and one sentence of preamble breaks a
# downstream json.loads.
SYSTEM_SUFFIX = (
    "You are running as a non-interactive extraction backend. "
    "Every reply must be exactly one JSON object and nothing else: "
    "no prose, no preamble, no markdown code fences, no follow-up questions."
)


class OcrError(RuntimeError):
    """A receipt could not be read. `kind` is what the caller branches on."""

    def __init__(self, message: str, kind: str = "unknown"):
        super().__init__(message)
        self.kind = kind


@dataclass
class State:
    session_id: str | None = None

    total_ok: int = 0
    total_failed: int = 0
    consecutive_failures: int = 0
    rejected_busy: int = 0
    last_ok_at: float | None = None
    last_error: str | None = None
    last_error_kind: str | None = None

    # Usage, not money -- nothing here is invoiced. It is the rate the
    # subscription window drains at, which is what decides how many receipts fit
    # in a day, so it is worth carrying even though no bill ever arrives.
    total_cost_usd: float = 0.0
    last_cost_usd: float = 0.0

    waiting: int = 0
    counter_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    run_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


STATE = State()


# Avisar del vencimiento ANTES de que llegue. El token de refresco dura unas
# semanas, asi que el deslogueo no es un accidente: es una fecha en el
# calendario. Sin esto, el dia que vence todo sigue "andando" —la maquina
# prendida, el servicio activo, respondiendo— pero cada comprobante se va al
# camino pago y nadie se entera hasta la factura.
#
# Se lee el archivo de credenciales solo para sacarle la fecha. Los tokens no se
# leen, no se loguean y no salen por /health.
AUTH_AVISAR_DIAS = int(os.getenv("AUTH_AVISAR_DIAS", "5"))
_CREDENCIALES = Path(os.getenv("HOME", "/var/lib/comprobantes-asus")) / ".claude/.credentials.json"


def _dias_hasta_vencimiento() -> float | None:
    """Dias que le quedan al login del bot. None si no se puede saber."""
    try:
        with open(_CREDENCIALES, encoding="utf-8") as fh:
            oauth = json.load(fh).get("claudeAiOauth") or {}
        vence_ms = oauth.get("refreshTokenExpiresAt")
        if not isinstance(vence_ms, (int, float)):
            return None
        return (vence_ms / 1000.0 - time.time()) / 86400.0
    except Exception:
        # Que no se pueda leer no es motivo para romper /health. Se informa
        # como desconocido y el resto del diagnostico sigue sirviendo.
        return None


def _ensure_dirs() -> None:
    WORKDIR.mkdir(parents=True, exist_ok=True)
    SPOOL.mkdir(parents=True, exist_ok=True)
    os.chmod(SPOOL, 0o700)  # receipts in transit are customer payment records


def spool_path_for(mime_type: str) -> Path:
    return SPOOL / (SPOOL_PDF if (mime_type or "").lower() in PDF_MIMES else SPOOL_IMAGE)


def _write_receipt(path: Path, data: bytes) -> None:
    """Land the bytes atomically, so a read never sees a half-written file."""
    tmp = path.with_suffix(path.suffix + ".part")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _sesion_nueva() -> str:
    """Un identificador de conversación nuevo, para este comprobante y nada más.

    No hay forma de reusar una sesión: es lo que garantiza que el comprobante de
    un cliente no pueda aparecer en el contexto del siguiente.
    """
    STATE.session_id = str(uuid.uuid4())
    return STATE.session_id


def _classify(blob: str) -> str:
    """Name the failure. `auth` is the one that matters most.

    An expired login is the failure that looks like nothing is wrong: the
    service answers, the caller falls back to the paid path, and the bill
    quietly returns with nobody noticing for a week.
    """
    text = (blob or "").lower()
    if any(s in text for s in ("not logged in", "/login", "authentication", "unauthorized", "401")):
        return "auth"
    if any(s in text for s in ("rate limit", "usage limit", "429", "quota", "exceeded your")):
        return "rate_limit"
    if "overloaded" in text or "529" in text:
        return "overloaded"
    return "unknown"


def _extract_json_object(text: str) -> dict:
    """Pull one JSON object out of whatever was actually said.

    Cheapest first: clean parse, fenced block, outermost braces. The last one
    exists because a single stray sentence should cost a regex, not a receipt.
    """
    text = (text or "").strip()
    if not text:
        raise OcrError("respuesta vacía de claude", kind="empty")

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except json.JSONDecodeError:
            pass

    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass

    raise OcrError(f"sin JSON en la respuesta: {text[:200]}", kind="unparseable")


def _normalize(data: dict) -> dict:
    """Return the shape the caller already consumes, with no surprises.

    Missing keys become empty strings rather than absent keys: the spreadsheet
    writer downstream indexes them positionally, and a KeyError there reaches
    the customer as a crashed import instead of a blank cell.

    Blank fields are normal and expected. On the 126-receipt corpus 30 receipts
    had no sender name at all -- they are screenshots from the sender's own
    banking app, which has no reason to print the account holder's own name.
    Leaving those empty is correct behaviour, not a failure to extract.
    """
    out = {k: data.get(k, "") for k in EXPECTED_FIELDS}

    # `confianza` is the one value that is coerced, because a caller branches on
    # it numerically (`requiere_revision = confianza < MIN_CONFIDENCE`) and a
    # string there would compare wrong rather than fail loudly.
    try:
        out["confianza"] = float(out["confianza"])
    except (TypeError, ValueError):
        out["confianza"] = 0.0

    # Everything else is passed through EXACTLY as the model produced it.
    #
    # `monto` in particular is deliberately NOT converted to a number. The paid
    # proxy this replaces returns whatever the model emitted -- a string, per the
    # prompt's own template -- and the client has been parsing that string since
    # 1.6.0. Turning "41500" into 41500.0 here would be a silent type change in
    # the middle of a pipeline that compares amounts to detect duplicate
    # receipts. Being a drop-in means changing nothing that is not broken.
    for key, value in out.items():
        if value is None:
            out[key] = ""
    return out


def _build_command(session_id: str, prompt: str) -> list[str]:
    cmd = [
        CLAUDE_BIN,
        "-p",
        prompt,
        "--output-format",
        "json",
        # Reading one image file is the entire job. Without this the session can
        # decide to look around the filesystem to "check" something.
        "--allowed-tools",
        "Read",
        # Nobody is at the keyboard. A permission prompt here is a hung request.
        "--permission-mode",
        "bypassPermissions",
        "--append-system-prompt",
        SYSTEM_SUFFIX,
    ]
    # Siempre --session-id, nunca --resume: cada comprobante estrena conversación.
    cmd += ["--session-id", session_id]
    if CLAUDE_SETTING_SOURCES:
        cmd += ["--setting-sources", CLAUDE_SETTING_SOURCES]
    if CLAUDE_MODEL:
        cmd += ["--model", CLAUDE_MODEL]
    return cmd


def _run_claude(cmd: list[str]) -> tuple[str, float]:
    """Run one extraction. Returns (assistant text, usage cost for this call)."""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=CLAUDE_TIMEOUT, cwd=str(WORKDIR)
        )
    except subprocess.TimeoutExpired as exc:
        raise OcrError(f"claude no respondió en {CLAUDE_TIMEOUT}s", kind="timeout") from exc
    except FileNotFoundError as exc:
        raise OcrError(f"no existe el binario {CLAUDE_BIN!r}", kind="missing_binary") from exc

    if proc.returncode != 0:
        raise OcrError(
            f"claude terminó con {proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '').strip()[:300]}",
            kind=_classify(f"{proc.stderr}\n{proc.stdout}"),
        )

    # --output-format json wraps the answer in a result envelope. Falling back to
    # raw stdout keeps this working if that envelope ever changes shape.
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return proc.stdout, 0.0

    if not isinstance(envelope, dict):
        return proc.stdout, 0.0

    cost = 0.0
    try:
        cost = float(envelope.get("total_cost_usd") or 0.0)
    except (TypeError, ValueError):
        pass

    if envelope.get("is_error"):
        raise OcrError(
            f"claude reportó un error: {str(envelope.get('result'))[:300]}",
            kind=_classify(f"{proc.stderr}\n{proc.stdout}"),
        )

    result = envelope.get("result", "")
    if not isinstance(result, str):
        result = json.dumps(result)
    return result, cost


def extract(receipt_bytes: bytes, mime_type: str) -> dict:
    """Read one receipt and return its fields.

    Calls are serialised. Two reasons, and both are load-bearing: a single named
    session cannot safely be resumed twice at once, and the receipt on disk lives
    under a fixed filename that a concurrent request would overwrite mid-read.
    """
    _ensure_dirs()

    # Refuse rather than queue past the caller's patience. A 503 sends it to its
    # fallback in milliseconds; a silent wait sends it to a timeout in a minute.
    with STATE.counter_lock:
        if STATE.waiting >= MAX_QUEUE:
            STATE.rejected_busy += 1
            raise OcrError(f"cola llena ({STATE.waiting} esperando)", kind="busy")
        STATE.waiting += 1

    try:
        with STATE.run_lock:
            target = spool_path_for(mime_type)
            try:
                _write_receipt(target, receipt_bytes)

                session_id = _sesion_nueva()
                prompt = (
                    f"{EXTRACTION_PROMPT}\n\n"
                    f"The receipt to analyze is the file at this exact path:\n{target}\n\n"
                    "Read that file and reply with the JSON object only."
                )

                started = time.time()
                try:
                    raw, cost = _run_claude(_build_command(session_id, prompt))
                    data = _normalize(_extract_json_object(raw))
                except OcrError as exc:
                    STATE.total_failed += 1
                    STATE.consecutive_failures += 1
                    STATE.last_error = str(exc)
                    STATE.last_error_kind = exc.kind
                    logger.error("comprobante FALLÓ (%s): %s", exc.kind, exc)
                    raise

                STATE.total_ok += 1
                STATE.consecutive_failures = 0
                STATE.last_ok_at = time.time()
                STATE.last_error = None
                STATE.last_error_kind = None
                STATE.last_cost_usd = cost
                STATE.total_cost_usd += cost

                logger.info(
                    "comprobante ok en %.1fs  confianza=%s  cuota=$%.4f  acumulado=$%.2f",
                    time.time() - started,
                    data.get("confianza"),
                    cost,
                    STATE.total_cost_usd,
                )
                return data
            finally:
                # The receipt leaves the disk whether or not the read succeeded.
                target.unlink(missing_ok=True)
                target.with_suffix(target.suffix + ".part").unlink(missing_ok=True)
    finally:
        with STATE.counter_lock:
            STATE.waiting -= 1


def status() -> dict:
    """A snapshot for /health. Never calls Claude, on purpose.

    Actively probing to prove the session works would spend usage every time
    something scrapes this endpoint. What is reported instead is the record of
    real receipts, which is better evidence anyway: it says whether actual
    customer traffic is being served, not whether a synthetic request would be.
    """
    dias = _dias_hasta_vencimiento()
    return {
        "ultima_sesion": STATE.session_id,
        "auth_dias_restantes": round(dias, 1) if dias is not None else None,
        "auth_avisar_bajo_dias": AUTH_AVISAR_DIAS,
        "model": CLAUDE_MODEL or "default",
        "total_ok": STATE.total_ok,
        "total_failed": STATE.total_failed,
        "consecutive_failures": STATE.consecutive_failures,
        "rejected_busy": STATE.rejected_busy,
        "waiting": STATE.waiting,
        "last_ok_at": STATE.last_ok_at,
        # El texto del último error NO sale por acá, y es a propósito: /health es
        # público (UptimeRobot lo necesita sin clave) y ese texto son los
        # primeros 300 caracteres de lo que escupió el CLI al fallar, que si
        # falló a mitad de una extracción puede traer pedazos del comprobante de
        # un cliente. Afuera va solo la clasificación —auth, timeout, busy—, que
        # es lo único que hace falta para diagnosticar. El detalle completo queda
        # en el journal de systemd, que es local y solo lo lee root.
        "last_error_kind": STATE.last_error_kind,
        "last_cost_usd": round(STATE.last_cost_usd, 4),
        "total_cost_usd": round(STATE.total_cost_usd, 4),
    }
