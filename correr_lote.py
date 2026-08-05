#!/usr/bin/env python3
"""Run every receipt in a folder through the Claude session and tabulate it.

Written to be stopped and restarted: results are appended to the CSV as they
land and already-processed files are skipped, so an interrupted run never pays
for the same receipt twice.

    python3 correr_lote.py [carpeta] [salida.csv]

Defaults: /tmp/comprobantes  ->  /tmp/resultado.csv
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/comprobantes")
CSV_PATH = Path(sys.argv[2] if len(sys.argv) > 2 else "/tmp/resultado.csv")
RAW_DIR = CSV_PATH.with_suffix("") / "raw"

# Looked up next to the script first: /tmp is wiped on reboot on most distros,
# and losing the prompt mid-batch is a silent way to start extracting with
# something that is not the production prompt.
_here = Path(__file__).resolve().parent / "p_base.txt"
BASE_PROMPT = Path(os.getenv("BASE_PROMPT", _here if _here.exists() else "/tmp/p_base.txt"))
TIMEOUT = 240

FIELDS = [
    "emisor_nombre", "emisor_cuil", "emisor_cbu", "banco_emisor",
    "receptor_nombre", "receptor_cuil", "receptor_cbu", "banco_receptor",
    "monto", "fecha_operacion", "referencia", "concepto", "confianza",
]
COLUMNS = ["archivo", "tipo", "ok", "error", *FIELDS,
           "cuil_emisor_valido", "cuil_receptor_valido", "costo_usd", "segundos"]

SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".pdf"}


def cuil_ok(value: str) -> str:
    """Módulo 11 on a CUIL/CUIT.

    A fabricated CUIL usually fails this, so it is the cheapest automatic way to
    catch the failure mode that matters most here: a DNI padded into CUIL shape
    with an invented check digit, which then flows into the customer's
    spreadsheet and gets validated against ARCA as if it were real.
    """
    digits = re.sub(r"\D", "", value or "")
    if len(digits) != 11:
        return "" if not digits else "NO"
    weights = [5, 4, 3, 2, 7, 6, 5, 4, 3, 2]
    total = sum(int(d) * w for d, w in zip(digits[:10], weights))
    rest = 11 - (total % 11)
    check = 0 if rest == 11 else (9 if rest == 10 else rest)
    return "SI" if check == int(digits[10]) else "NO"


def parse_json(text: str) -> dict:
    text = (text or "").strip()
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
        return json.loads(text[start : end + 1])
    raise ValueError(f"sin JSON en la respuesta: {text[:160]}")


# Every receipt is copied here before being read, so the prompt string is
# byte-identical on every call.
#
# This is the whole cost of the thing. The prompt cache is a prefix match: a
# different file path in the prompt changes the prefix, which invalidates the
# tail of the cache and forces ~15k tokens to be re-written at 2x. Measured on
# the real batch, that is $0.17 per receipt against $0.04 when the prompt does
# not move. The image itself is not part of the prefix -- it arrives afterwards
# as a Read tool result -- so holding the path still costs nothing and buys
# back the cache.
FIXED = {"pdf": Path("/tmp/actual.pdf")}
FIXED_IMAGE = Path("/tmp/actual.jpg")


def fixed_path_for(path: Path) -> Path:
    return FIXED["pdf"] if path.suffix.lower() == ".pdf" else FIXED_IMAGE


def run_one(path: Path, base: str) -> tuple[dict, float, float, str]:
    target = fixed_path_for(path)
    shutil.copyfile(path, target)

    prompt = (
        f"{base}\n\n"
        f"The receipt to analyze is the file at this exact path:\n{target}\n\n"
        "Read that file and reply with the JSON object only."
    )
    started = time.time()
    proc = subprocess.run(
        ["claude", "-p", prompt,
         "--allowed-tools", "Read",
         "--permission-mode", "bypassPermissions",
         "--output-format", "json"],
        capture_output=True, text=True, timeout=TIMEOUT,
    )
    elapsed = time.time() - started
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "").strip()[:200])

    envelope = json.loads(proc.stdout)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    (RAW_DIR / f"{path.stem}.json").write_text(proc.stdout)

    cost = float(envelope.get("total_cost_usd") or 0.0)
    if envelope.get("is_error"):
        raise RuntimeError(str(envelope.get("result"))[:200])
    return parse_json(envelope.get("result", "")), cost, elapsed, envelope.get("session_id", "")


def main() -> int:
    if not BASE_PROMPT.exists():
        print(f"falta {BASE_PROMPT}", file=sys.stderr)
        return 1
    base = BASE_PROMPT.read_text().rstrip()

    files = sorted(p for p in SRC.iterdir() if p.is_file() and p.suffix.lower() in SUFFIXES)
    if not files:
        print(f"no hay comprobantes en {SRC}", file=sys.stderr)
        return 1

    done: set[str] = set()
    if CSV_PATH.exists():
        with CSV_PATH.open(newline="") as fh:
            done = {row["archivo"] for row in csv.DictReader(fh)}
        print(f"reanudando: {len(done)} ya procesados")

    pending = [p for p in files if p.name not in done]
    if len(sys.argv) > 3:
        pending = pending[: int(sys.argv[3])]
        print(f"limitado a {len(pending)} para probar")
    print(f"{len(pending)} por procesar de {len(files)} totales\n")

    new_file = not CSV_PATH.exists()
    total_cost, ok, failed = 0.0, 0, 0

    with CSV_PATH.open("a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        if new_file:
            writer.writeheader()

        for i, path in enumerate(pending, 1):
            row = {c: "" for c in COLUMNS}
            row["archivo"] = path.name
            row["tipo"] = path.suffix.lower().lstrip(".")
            try:
                data, cost, elapsed, _ = run_one(path, base)
                for f in FIELDS:
                    row[f] = data.get(f, "")
                row["cuil_emisor_valido"] = cuil_ok(str(data.get("emisor_cuil", "")))
                row["cuil_receptor_valido"] = cuil_ok(str(data.get("receptor_cuil", "")))
                row["ok"] = "SI"
                row["costo_usd"] = f"{cost:.4f}"
                row["segundos"] = f"{elapsed:.1f}"
                total_cost += cost
                ok += 1
                flag = ""
                if row["cuil_emisor_valido"] == "NO" or row["cuil_receptor_valido"] == "NO":
                    flag = "  <-- CUIL NO VALIDA"
                print(f"[{i}/{len(pending)}] {path.name[:42]:42} "
                      f"conf={data.get('confianza','?')} ${cost:.3f} {elapsed:.0f}s{flag}")
            except Exception as exc:  # noqa: BLE001 - one bad receipt must not stop the batch
                row["ok"] = "NO"
                row["error"] = str(exc)[:200]
                failed += 1
                print(f"[{i}/{len(pending)}] {path.name[:42]:42} FALLO: {str(exc)[:60]}")

            writer.writerow(row)
            fh.flush()

    print(f"\n--- listo ---")
    print(f"ok: {ok}   fallaron: {failed}")
    print(f"costo total: ${total_cost:.2f}" + (f"   promedio: ${total_cost/ok:.4f}" if ok else ""))
    print(f"csv:  {CSV_PATH}")
    print(f"json: {RAW_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
