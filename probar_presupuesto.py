#!/usr/bin/env python3
"""Comprueba que un comprobante lento no arrastre a los que vienen atrás.

Reproduce el 07-ago-2026 sin gastar un centavo de cuota: reemplaza la llamada al
CLI por una función que duerme lo que se le pida. Lo que se prueba no es Claude
—eso ya está medido— sino las dos guardas nuevas:

  1. si el turno llega cuando ya no queda presupuesto, NO se arranca;
  2. si se arranca, la extracción se corta con el presupuesto que quede y no con
     CLAUDE_TIMEOUT, que es 180s y garantiza trabajo que nadie va a recibir.

Aquel día faltaban las dos: un comprobante tardó 132,4s, el proxy lo abandonó a
los 45s, y esta caja igual lo terminó y gastó $0,1172 en una respuesta huérfana.
El de atrás esperó todo eso y se fue por el mismo camino. Dos comprobantes
pagados dos veces.

Corre en cualquier máquina, no necesita la ASUS ni el binario `claude`:

    python3 probar_presupuesto.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

# El servidor se niega a arrancar sin clave; acá no se levanta el servidor, pero
# claude_ocr se importa igual y hay que dejarlo contento antes del import.
os.environ.setdefault("ASUS_OCR_API_KEY", "no-se-usa-en-esta-prueba")

import claude_ocr  # noqa: E402

SPOOL = Path(tempfile.mkdtemp(prefix="presupuesto-"))

# Nada de /var/lib ni de sesiones reales: esta prueba es sobre relojes y turnos.
claude_ocr._ensure_dirs = lambda: None
claude_ocr.spool_path_for = lambda mime: SPOOL / "actual.jpg"

DATOS = {campo: "" for campo in claude_ocr.EXPECTED_FIELDS}
DATOS["confianza"] = 0.9

llamadas: list[float] = []  # el timeout que recibió cada extracción
lock_llamadas = threading.Lock()


def claude_falso(duracion: float):
    """Un `claude` que tarda `duracion` y respeta el timeout que le pasan."""
    def correr(cmd, timeout):
        with lock_llamadas:
            llamadas.append(timeout)
        # Fidelidad que importa: subprocess.run BLOQUEA hasta el timeout y
        # recién ahí levanta. Levantar de una haría que el comprobante lento no
        # retenga el turno, que es justo el efecto que esta prueba mide.
        time.sleep(min(duracion, timeout))
        if duracion > timeout:
            raise claude_ocr.OcrError(f"claude no respondió en {timeout:.0f}s", kind="timeout")
        import json
        return json.dumps(DATOS), 0.05
    return correr


def extraer(resultado: dict, clave: str) -> None:
    inicio = time.time()
    try:
        claude_ocr.extract(b"no-importa", "image/jpeg")
        resultado[clave] = ("ok", time.time() - inicio)
    except claude_ocr.OcrError as exc:
        resultado[clave] = (exc.kind, time.time() - inicio)


def escenario(titulo: str, presupuesto: float, minimo: float,
              duracion_del_lento: float, espera_antes_del_segundo: float) -> dict:
    print(f"\n=== {titulo} ===")
    claude_ocr.PRESUPUESTO_LLAMADOR = presupuesto
    claude_ocr.MINIMO_PARA_EMPEZAR = minimo
    claude_ocr._run_claude = claude_falso(duracion_del_lento)
    claude_ocr.STATE.rejected_no_time = 0
    llamadas.clear()

    salida: dict = {}
    lento = threading.Thread(target=extraer, args=(salida, "lento"))
    lento.start()
    time.sleep(espera_antes_del_segundo)  # el segundo llega con el turno tomado
    detras = threading.Thread(target=extraer, args=(salida, "detras"))
    detras.start()
    lento.join()
    detras.join()

    for quien, (estado, tardo) in sorted(salida.items()):
        print(f"  {quien:8} -> {estado:8} en {tardo:5.1f}s")
    print(f"  extracciones arrancadas: {len(llamadas)}   rechazos sin tiempo: "
          f"{claude_ocr.STATE.rejected_no_time}")
    return salida


def main() -> int:
    fallas = []

    # --- 1. El de atrás no espera más que su presupuesto -------------------
    #
    # El lento dura más que todo el presupuesto del segundo. Antes, el segundo
    # esperaba el turno sin límite y terminaba en un timeout del lado del proxy.
    s = escenario("un comprobante eterno adelante", presupuesto=6, minimo=2,
                  duracion_del_lento=20, espera_antes_del_segundo=0.3)
    if s["detras"][0] != "busy":
        fallas.append(f"el de atrás debía ser rechazado con 'busy', dio {s['detras'][0]!r}")
    if s["detras"][1] > 8:
        fallas.append(f"el de atrás tardó {s['detras'][1]:.1f}s en enterarse; debía ser ~6s")
    if len(llamadas) != 1:
        fallas.append(f"arrancaron {len(llamadas)} extracciones; debía arrancar solo la del lento")

    # --- 2. El lento se corta con el presupuesto, no con CLAUDE_TIMEOUT ----
    #
    # Esta es la mitad que impide el doble pago: seguir trabajando después de
    # que el llamador se fue gasta cuota en una respuesta huérfana.
    if not llamadas or llamadas[0] > 7:
        fallas.append(f"al lento se le dio timeout={llamadas[0] if llamadas else '?'}; "
                      f"debía ser ~6s (el presupuesto), nunca 180")
    if s["lento"][0] != "timeout":
        fallas.append(f"el lento debía cortarse por timeout, dio {s['lento'][0]!r}")

    # --- 3. Llegar tarde al turno tampoco arranca --------------------------
    #
    # El turno se libera a tiempo, pero quedan migajas de presupuesto. Arrancar
    # ahí es el peor de los mundos: se gasta la cuota Y se llega tarde.
    s = escenario("el turno se libera, pero tarde", presupuesto=6, minimo=3,
                  duracion_del_lento=4.5, espera_antes_del_segundo=0.3)
    if s["detras"][0] != "busy":
        fallas.append(f"el de atrás debía rechazarse por presupuesto, dio {s['detras'][0]!r}")
    if len(llamadas) != 1:
        fallas.append(f"arrancaron {len(llamadas)} extracciones; el de atrás no debía arrancar")
    if claude_ocr.STATE.rejected_no_time != 1:
        fallas.append(f"rejected_no_time quedó en {claude_ocr.STATE.rejected_no_time}, debía ser 1")

    # --- 4. El turno se suelta después de un rechazo -----------------------
    #
    # Al pasar de `with` a acquire(timeout=...) hay que soltar a mano. Una rama
    # que se escape deja el servicio mudo para siempre, y en producción eso se
    # ve como "anda pero todo se va a OpenAI".
    claude_ocr.PRESUPUESTO_LLAMADOR = 30
    claude_ocr.MINIMO_PARA_EMPEZAR = 2
    claude_ocr._run_claude = claude_falso(0.1)
    despues: dict = {}
    extraer(despues, "despues")
    print(f"\n=== después de los rechazos, ¿sigue atendiendo? ===\n  {despues['despues'][0]}")
    if despues["despues"][0] != "ok":
        fallas.append("el lock quedó tomado: después de un rechazo el servicio no atiende más")

    print("\n" + "=" * 64)
    if fallas:
        print("RESULTADO: MAL")
        for f in fallas:
            print(f"  - {f}")
        return 1
    print("RESULTADO: bien. Un comprobante lento ya no arrastra al que viene atrás,")
    print("y la extracción se corta cuando al llamador deja de servirle.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
