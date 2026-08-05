#!/usr/bin/env python3
"""Compara las dos rutas de OCR sobre los mismos comprobantes.

Responde tres preguntas concretas:
  1. ¿Devuelven lo mismo?  -> diff campo por campo
  2. ¿Cuánto tarda cada una?
  3. ¿Llenarían el Excel igual?  -> se arma la fila como la arma el cliente

Corre las dos rutas DESPUÉS del post-proceso del server (parseo + validación +
enriquecido), que es lo que realmente ve el cliente. Comparar la respuesta cruda
no serviría: la columna del monto sale de `monto_numerico`, que lo produce el
validador, no el modelo.

    cd ~/comprobantes-server
    OPENAI_API_KEY=sk-... \
    ASUS_OCR_API_KEY=<clave> \
    PYTHONPATH=. .venv/bin/python ~/comprobantes-asus/comparar_rutas.py
"""

from __future__ import annotations

import base64
import glob
import json
import os
import sys
import time

os.environ.setdefault("ASUS_OCR_URL", "https://asus.tailad63b2.ts.net")
os.environ["ASUS_OCR_ENABLED"] = "1"
os.environ.setdefault("ASUS_OCR_TIMEOUT", "90")

if not os.environ.get("ASUS_OCR_API_KEY"):
    sys.exit("Falta ASUS_OCR_API_KEY (está en /etc/comprobantes-asus.env de la ASUS).")

# Sin key de OpenAI igual sirve: muestra qué escribiría la ASUS en cada celda.
# Con key, además compara las dos rutas. La key vive en Render a propósito, así
# que el modo sin ella es el normal, no el degradado.
HAY_OPENAI = bool(os.environ.get("OPENAI_API_KEY"))
os.environ.setdefault("OPENAI_API_KEY", "no-se-usa-sin-comparacion")

from app import extractor  # noqa: E402

CORPUS = "/Users/leguillo/Downloads/comprobantes"

# Cuatro casos elegidos para que no sean todos fáciles: uno limpio, uno de los
# peores del corpus (foto de pantalla en diagonal), un PDF, y uno sin nombre de
# emisor. Si las dos rutas coinciden en estos, coinciden en los cómodos.
ELEGIDOS = [
    "WhatsAfpp Image 2026-01-22 at 16.21.44.jpeg",
    "WhatsApp Image 2026-04-01 at 22.00.28 (1).jpeg",
    "Comprobante.pdf",
    "WhatsApp Imae 2026-01-15 at 00.04.25.jpeg",
]

# Tope duro. Cada comprobante gasta cuota de la suscripción y (si hay key)
# plata de OpenAI. Que la lista se pueda editar sin querer no debe poder
# transformarse en una corrida de 126.
MAXIMO = 4
ELEGIDOS = ELEGIDOS[:MAXIMO]

# Los campos que salen del OCR y terminan en una celda.
CAMPOS = [
    "emisor_nombre", "emisor_cuil", "emisor_cbu", "banco_emisor",
    "receptor_nombre", "receptor_cuil", "receptor_cbu", "banco_receptor",
    "monto", "monto_numerico", "fecha_operacion", "referencia", "concepto",
    "confianza", "requiere_revision",
]

# Columna del Excel -> clave del dict, tal como lo arma storage/excel_storage.py
COLUMNAS = [
    ("C  Fecha Operación", "fecha_operacion"),
    ("D  Monto", "monto_numerico"),
    ("E  Emisor Nombre", "emisor_nombre"),
    ("F  CUIT Emisor", "emisor_cuil"),
    ("G  CBU/CVU Emisor", "emisor_cbu"),
    ("H  Banco Emisor", "banco_emisor"),
    ("I  Receptor Nombre", "receptor_nombre"),
    ("J  CUIT Receptor", "receptor_cuil"),
    ("K  CBU/CVU Receptor", "receptor_cbu"),
    ("L  Banco Receptor", "banco_receptor"),
    ("M  Referencia", "referencia"),
    ("N  Concepto", "concepto"),
    ("O  Confianza", "confianza"),
    ("P  Errores", "errores"),
]


def post_proceso(crudo: str) -> dict:
    """El mismo camino que corre el server con cualquiera de las dos rutas."""
    datos = extractor._validar_y_enriquecer(extractor._parsear_respuesta_json(crudo))
    datos["requiere_revision"] = datos.get("confianza", 0) < extractor.MIN_CONFIDENCE
    return datos


def por_asus(img_b64: str, mime: str) -> tuple[dict | None, float]:
    t = time.time()
    crudo = extractor._ocr_via_asus(img_b64, mime)
    seg = time.time() - t
    return (post_proceso(crudo) if crudo else None), seg


def por_openai(img_b64: str, mime: str) -> tuple[dict | None, float]:
    if not HAY_OPENAI:
        return None, 0.0
    t = time.time()
    try:
        crudo = extractor._ocr_via_openai(img_b64, mime)
    except Exception as e:
        print("      OpenAI falló:", str(e)[:120])
        return None, time.time() - t
    return post_proceso(crudo), time.time() - t


def mostrar(valor) -> str:
    if valor is None or valor == "":
        return "(vacío)"
    if isinstance(valor, list):
        return "; ".join(str(x) for x in valor) or "(vacío)"
    return str(valor)


def main() -> int:
    tiempos = {"asus": [], "openai": []}
    total_campos = iguales = 0

    for nombre in ELEGIDOS:
        rutas = glob.glob(os.path.join(CORPUS, nombre))
        if not rutas:
            print("!! no encontré {!r}, lo salteo".format(nombre))
            continue
        ruta = rutas[0]
        mime = "application/pdf" if ruta.lower().endswith(".pdf") else "image/jpeg"
        img = base64.b64encode(open(ruta, "rb").read()).decode()

        print("\n" + "=" * 78)
        print(nombre[:70])
        print("=" * 78)

        # Se llama primero a la ASUS y después a OpenAI sobre el MISMO archivo.
        # El PDF lo convierte el server antes en el flujo real; acá se manda tal
        # cual porque las dos rutas lo aceptan y así se comparan en igualdad.
        d_asus, t_asus = por_asus(img, mime)
        d_oai, t_oai = por_openai(img, mime)
        tiempos["asus"].append(t_asus)
        tiempos["openai"].append(t_oai)

        print("  tiempo:    ASUS {:.1f}s".format(t_asus)
              + ("     OpenAI {:.1f}s".format(t_oai) if d_oai else "     (OpenAI no comparado)"))
        if not d_asus:
            print("  !! la ASUS no devolvió datos")
            continue

        print("\n  {:<20} {:<30} {:<30} {}".format("campo", "ASUS", "OpenAI", ""))
        print("  " + "-" * 74)
        for c in CAMPOS:
            a = d_asus.get(c, "")
            o = d_oai.get(c, "") if d_oai else "-"
            if d_oai:
                coincide = str(a).strip() == str(o).strip()
                total_campos += 1
                iguales += coincide
                marca = "" if coincide else "  <-- DISTINTO"
            else:
                marca = ""
            print("  {:<20} {:<30} {:<30}{}".format(
                c[:20], mostrar(a)[:30], mostrar(o)[:30] if d_oai else "-", marca))

        print("\n  --- la fila del Excel quedaría así ---")
        print("  {:<22} {:<28} {:<28}".format("columna", "con ASUS", "con OpenAI"))
        print("  " + "-" * 76)
        for etiqueta, clave in COLUMNAS:
            a = d_asus.get(clave, "")
            o = d_oai.get(clave, "") if d_oai else None
            dif = "" if (o is None or str(a).strip() == str(o).strip()) else "  <--"
            print("  {:<22} {:<28} {:<28}{}".format(
                etiqueta, mostrar(a)[:28], mostrar(o)[:28] if d_oai else "-", dif))

    print("\n" + "=" * 78)
    print("RESUMEN")
    print("=" * 78)
    if tiempos["asus"]:
        print("  tiempo promedio   ASUS {:.1f}s     OpenAI {:.1f}s".format(
            sum(tiempos["asus"]) / len(tiempos["asus"]),
            sum(tiempos["openai"]) / len(tiempos["openai"])))
    if total_campos:
        print("  campos comparados {}   coincidentes {} ({:.0f}%)".format(
            total_campos, iguales, 100 * iguales / total_campos))
    print("\n  Lo que importa no es que coincidan al 100%: dos lecturas de una foto")
    print("  mala pueden diferir. Lo que importa es que no haya diferencias en el")
    print("  MONTO ni en la FECHA, y que ninguna de las dos invente un CUIL.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
