#!/usr/bin/env python3
"""Prueba adversaria de aislamiento entre comprobantes consecutivos.

Leer el código dice que no se comparte nada. Esto lo comprueba: manda dos
comprobantes de clientes distintos, uno detrás del otro, y verifica que la
respuesta del segundo no contenga NINGÚN dato del primero — ni un nombre, ni un
CUIL, ni un monto, ni una referencia.

Se hace en los dos sentidos, porque una contaminación podría ser asimétrica.

Importa más de lo que parece: esto termina en la contabilidad de alguien. Un
nombre del cliente A en la planilla del cliente B no es un bug cosmético.

    python3 probar_aislamiento.py <clave> [url]
"""

from __future__ import annotations

import base64
import glob
import json
import sys
import time
import urllib.error
import urllib.request

CLAVE = sys.argv[1]
URL = (sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8110").rstrip("/")
CORPUS = "/home/leo/comprobantes"

# Dos comprobantes de personas distintas, con montos y bancos distintos.
A = "WhatsAfpp Image 2026-01-22 at 16.21.44.jpeg"
B = "Comprobante.pdf"

# Los campos que, si aparecieran cruzados, serían el problema.
IDENTIFICATORIOS = (
    "emisor_nombre", "emisor_cuil", "emisor_cbu",
    "receptor_nombre", "receptor_cuil", "receptor_cbu",
    "monto", "referencia",
)


def pedir(nombre: str) -> dict:
    rutas = glob.glob(f"{CORPUS}/{nombre}")
    if not rutas:
        sys.exit(f"no encontré {nombre!r} en {CORPUS}")
    mime = "application/pdf" if nombre.lower().endswith(".pdf") else "image/jpeg"
    cuerpo = json.dumps({
        "file_base64": base64.b64encode(open(rutas[0], "rb").read()).decode(),
        "mime_type": mime,
    }).encode()
    req = urllib.request.Request(
        f"{URL}/api/v1/extract", data=cuerpo,
        headers={"Content-Type": "application/json", "X-API-Key": CLAVE})
    return json.load(urllib.request.urlopen(req, timeout=240))["data"]


def valores(d: dict) -> set[str]:
    """Los valores identificatorios, normalizados y sin los vacíos ni los triviales."""
    fuera = set()
    for c in IDENTIFICATORIOS:
        v = str(d.get(c, "")).strip()
        # Los valores muy cortos generan coincidencias por casualidad (un "0",
        # un "1"): no prueban contaminación, solo ensucian el resultado.
        if len(v) >= 5:
            fuera.add(v)
    return fuera


def contaminado(sospechoso: dict, del_otro: set[str]) -> list[str]:
    """Valores del OTRO comprobante que aparecen en este."""
    mios = " | ".join(str(v) for v in sospechoso.values())
    return sorted(v for v in del_otro if v in mios)


def corrida(primero: str, segundo: str, etiqueta: str) -> bool:
    print(f"\n=== {etiqueta} ===")
    t = time.time()
    d1 = pedir(primero)
    d2 = pedir(segundo)
    print(f"  {primero[:38]:38} -> {(d1['emisor_nombre'] or '(sin emisor)')[:26]:26} ${d1['monto']}")
    print(f"  {segundo[:38]:38} -> {(d2['emisor_nombre'] or '(sin emisor)')[:26]:26} ${d2['monto']}")

    fuga = contaminado(d2, valores(d1))
    if fuga:
        print(f"  !! CONTAMINACIÓN: el segundo trae datos del primero -> {fuga}")
        return False
    print(f"  ok: el segundo no contiene ningún dato del primero  ({time.time() - t:.0f}s)")
    return True


def main() -> int:
    print("Prueba de aislamiento entre comprobantes consecutivos")
    print(f"servicio: {URL}")

    bien = corrida(A, B, "A y después B")
    bien = corrida(B, A, "B y después A (por si la fuga fuera asimétrica)") and bien

    print("\n" + "=" * 62)
    if bien:
        print("RESULTADO: aislados. Ningún dato cruzó entre comprobantes.")
    else:
        print("RESULTADO: HAY CONTAMINACIÓN. No poner esto en producción.")
    return 0 if bien else 1


if __name__ == "__main__":
    sys.exit(main())
