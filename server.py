"""HTTP front for the Claude OCR session.

Deliberately small. It authenticates the caller, decodes the receipt, hands it
to the session and returns the same dict the paid OCR call returns today. It
knows nothing about licences, accounts or updates -- those never leave the
existing server, which is what keeps the product working on the day this box is
unplugged. (It was unplugged once during development, which is how we know.)
"""

from __future__ import annotations

import base64
import binascii
import hmac
import logging
import os

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import claude_ocr
from claude_ocr import IMAGE_MIMES, PDF_MIMES, OcrError

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("comprobantes-asus")

# Without this the tunnel is an open endpoint spending someone else's
# subscription. Refusing to start is the correct behaviour: a service that ran
# unauthenticated would be discovered by its usage, not by its logs.
API_KEY = os.getenv("ASUS_OCR_API_KEY", "")
if not API_KEY:
    raise SystemExit("ASUS_OCR_API_KEY sin definir; no arranco sin autenticación")

MAX_BYTES = int(os.getenv("MAX_IMAGE_BYTES", str(12 * 1024 * 1024)))
UNHEALTHY_AFTER = int(os.getenv("UNHEALTHY_AFTER", "3"))

# PDFs are accepted because the model reads them directly -- all 6 in the
# 126-receipt corpus came back complete, with names, CUIL, bank and amount, with
# no poppler in the path. The caller may still convert first; both work.
ALLOWED_MIME = IMAGE_MIMES | PDF_MIMES

app = FastAPI(title="Comprobantes OCR — sesión de Claude en la ASUS", version="1.0.0")


class ExtractRequest(BaseModel):
    file_base64: str = Field(..., description="Comprobante en base64")
    mime_type: str = Field("image/jpeg", description="image/jpeg | image/png | image/webp | application/pdf")


def _authorize(provided: str | None) -> None:
    # compare_digest so a wrong key cannot be recovered by timing the rejection.
    if not provided or not hmac.compare_digest(provided, API_KEY):
        raise HTTPException(status_code=401, detail="No autorizado")


# HEAD además de GET, y no es un detalle: los monitores de uptime mandan HEAD
# por defecto. Una ruta que solo acepta GET les contesta 405, y el monitor
# reporta "caído" para siempre con el servicio andando perfecto. Eso ya pasó
# acá: el monitor del server de producción estuvo 18 días en rojo por esto,
# hasta que dejó de significar nada.
@app.api_route("/health", methods=["GET", "HEAD"])
def health() -> JSONResponse:
    """Report the session's real record, and say plainly when it is broken.

    503 after a run of failures is what makes this worth polling. The
    interesting state is never "the process is alive" -- it almost always is --
    but "the process is alive and every receipt is failing", which is exactly
    what a login that expired overnight looks like from the outside.
    """
    snapshot = claude_ocr.status()

    motivos = []
    if snapshot["consecutive_failures"] >= UNHEALTHY_AFTER:
        motivos.append(f"{snapshot['consecutive_failures']} comprobantes fallidos seguidos")

    # El vencimiento del login se avisa ANTES, no cuando ya pasó. Los fallos
    # seguidos solo se cuentan si hubo tráfico: un vencimiento un domingo a la
    # madrugada no dispararía nada hasta el lunes, y para entonces ya se
    # estarían pagando comprobantes. Esto lo ve venir con días de anticipación.
    dias = snapshot.get("auth_dias_restantes")
    if dias is not None and dias <= claude_ocr.AUTH_AVISAR_DIAS:
        motivos.append(
            "el login del bot vence en %.1f días — hay que rehacerlo" % dias
            if dias > 0
            else "el login del bot VENCIÓ: todo se está yendo al camino pago"
        )

    body = {"status": "degradado" if motivos else "ok", "motivos": motivos, **snapshot}
    return JSONResponse(body, status_code=503 if motivos else 200)


@app.post("/api/v1/extract")
def extract(payload: ExtractRequest, x_api_key: str | None = Header(default=None)) -> dict:
    _authorize(x_api_key)

    mime = (payload.mime_type or "image/jpeg").lower()
    if mime not in ALLOWED_MIME:
        raise HTTPException(status_code=400, detail=f"mime_type no soportado: {mime}")

    try:
        receipt = base64.b64decode(payload.file_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="file_base64 no es base64 válido")

    if not receipt:
        raise HTTPException(status_code=400, detail="Comprobante vacío")
    if len(receipt) > MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"Supera {MAX_BYTES} bytes")

    try:
        data = claude_ocr.extract(receipt, mime)
    except OcrError as exc:
        # 503 across the board, never 500: every one of these means "ask someone
        # else for this one". The caller's fallback should treat it as a
        # redirect, not as a malformed request it should stop sending.
        headers = {"Retry-After": "5"} if exc.kind == "busy" else {}
        logger.error("extracción fallida (%s): %s", exc.kind, exc)
        raise HTTPException(
            status_code=503,
            detail={"error": "ocr_no_disponible", "kind": exc.kind, "message": str(exc)},
            headers=headers,
        )

    return {"success": True, "data": data, "source": "claude-asus"}
