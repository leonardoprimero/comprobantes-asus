#!/usr/bin/env python3
"""A/B de las dos rutas de OCR contra corridas de OpenAI ya pagas.

Hermano de `comparar_rutas.py`, con una diferencia importante: aquél corre las
dos rutas EN VIVO sobre 4 comprobantes y le paga a OpenAI cada vez. Éste no le
pide un centavo a nadie — compara el `resultado.csv` de una corrida de lote de
la ASUS contra un JSON de corridas de OpenAI que ya están hechas y pagas, sobre
los 126 comprobantes enteros.

Hace DOS cosas, y las dos juntas o ninguna:

  1. Diff campo por campo contra el PISO DE RUIDO. El JSON trae dos corridas de
     OpenAI con el mismo prompt (`viejo` y `viejo2`), así que sabemos cuánto se
     contradice OpenAI a sí mismo. Un desacuerdo por debajo de ese piso no
     significa nada.

  2. ADJUDICACIÓN de los desacuerdos. El diff dice que difieren; no dice quién
     tiene razón. Pero CBU y CUIL llevan dígito verificador: un CBU de 15
     dígitos está mal y no hace falta mirar el comprobante para saberlo.

El paso 2 no es un adorno. La primera vez que se corrió esto (6-ago-2026), el
diff solo daba ROJO en los cuatro campos críticos y la conclusión hubiera sido
abortar el corte. Con el árbitro puesto, de 78 desacuerdos adjudicables la ASUS
ganaba 75 y OpenAI 3: el baseline estaba peor que el candidato. Un A/B contra un
baseline que nadie verificó mide PARECIDO, no calidad.

    python3 comparar_contra_corridas.py <resultado.csv> [corridas_openai.json]

El CSV sale de `correr_lote.py`. El JSON tiene forma:
    [{"archivo": ..., "viejo": {"datos": {...}}, "viejo2": {...}, "nuevo": {...}}]

Ninguno de los dos se versiona: llevan datos de comprobantes de clientes.
"""

from __future__ import annotations

import csv
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

CSV_ASUS = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("resultado.csv")
JSON_OPENAI = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(
    "/Users/leguillo/Documents/comprobantesvm/ab_prompt_resultados.json"
)

# Los campos que terminan en el Excel del cliente. `confianza` queda afuera a
# propósito: es una opinión del modelo sobre sí mismo, no un dato del comprobante.
CAMPOS = [
    "emisor_nombre", "emisor_cuil", "emisor_cbu", "banco_emisor",
    "receptor_nombre", "receptor_cuil", "receptor_cbu", "banco_receptor",
    "monto", "fecha_operacion", "referencia", "concepto",
]

# Plata o identidad. Un desacuerdo acá es un problema del negocio; uno en
# `concepto` es cosmético.
CRITICOS = {"monto", "emisor_cuil", "receptor_cuil", "emisor_cbu", "receptor_cbu",
            "fecha_operacion"}

# --- dígitos verificadores: el único árbitro que no discute -------------------

PESOS_CBU_1 = [7, 1, 3, 9, 7, 1, 3]
PESOS_CBU_2 = [3, 9, 7, 1, 3, 9, 7, 1, 3, 9, 7, 1, 3]
PESOS_CUIT = [5, 4, 3, 2, 7, 6, 5, 4, 3, 2]


def solo_digitos(valor) -> str:
    return re.sub(r"\D", "", str(valor or ""))


def cbu_valido(valor) -> bool:
    """CBU argentino: 22 dígitos, un verificador por bloque."""
    d = solo_digitos(valor)
    if len(d) != 22:
        return False
    bloque1, bloque2 = d[:8], d[8:]
    suma = sum(int(c) * p for c, p in zip(bloque1[:7], PESOS_CBU_1))
    if (10 - suma % 10) % 10 != int(bloque1[7]):
        return False
    suma = sum(int(c) * p for c, p in zip(bloque2[:13], PESOS_CBU_2))
    return (10 - suma % 10) % 10 == int(bloque2[13])


def cuil_valido(valor) -> bool:
    """CUIL/CUIT: 11 dígitos, verificador módulo 11."""
    d = solo_digitos(valor)
    if len(d) != 11:
        return False
    suma = sum(int(c) * p for c, p in zip(d[:10], PESOS_CUIT))
    resto = 11 - suma % 11
    if resto == 11:
        resto = 0
    elif resto == 10:
        resto = 9
    return resto == int(d[10])


CON_VERIFICADOR = {
    "emisor_cbu": cbu_valido,
    "receptor_cbu": cbu_valido,
    "emisor_cuil": cuil_valido,
    "receptor_cuil": cuil_valido,
}

# --- normalización: borrar las diferencias que el cliente nunca ve ------------


def norm(valor) -> str:
    if valor is None:
        return ""
    texto = str(valor).strip()
    if texto.lower() in {"none", "null", "n/a", "-"}:
        return ""
    texto = unicodedata.normalize("NFKD", texto)
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", texto).lower()


def norm_monto(valor) -> str:
    texto = re.sub(r"[^\d,.-]", "", norm(valor))
    if not texto:
        return ""
    # 1.234,56 (es-AR) -> 1234.56 ; 1234.56 se queda como está
    if "," in texto and "." in texto:
        texto = texto.replace(".", "").replace(",", ".")
    elif "," in texto:
        texto = texto.replace(",", ".")
    try:
        return f"{float(texto):.2f}"
    except ValueError:
        return texto


def norm_fecha(valor) -> str:
    partes = re.findall(r"\d+", norm(valor))
    if len(partes) < 3:
        return norm(valor)
    d, m, a = partes[0], partes[1], partes[2]
    if len(d) == 4:  # venía en orden ISO
        d, m, a = partes[2], partes[1], partes[0]
    if len(a) == 2:
        a = "20" + a
    return f"{int(d):02d}/{int(m):02d}/{a}"


def canon(campo: str, valor) -> str:
    if campo == "monto":
        return norm_monto(valor)
    if campo == "fecha_operacion":
        return norm_fecha(valor)
    if campo in CON_VERIFICADOR:
        return solo_digitos(valor)
    return norm(valor)


# --- carga --------------------------------------------------------------------


def cargar_openai(ruta: Path) -> dict:
    corridas = json.loads(ruta.read_text())
    return {
        norm(item["archivo"]): {
            c: (item.get(c) or {}).get("datos") for c in ("viejo", "viejo2", "nuevo")
        }
        for item in corridas
    }


def cargar_asus(ruta: Path) -> dict:
    with ruta.open(newline="", encoding="utf-8") as fh:
        return {norm(fila["archivo"]): fila for fila in csv.DictReader(fh)}


def comparar(izq, der, claves) -> tuple[int, dict]:
    """Desacuerdos por campo sobre los comprobantes que ambos lados contestaron."""
    cuenta = {c: 0 for c in CAMPOS}
    n = 0
    for k in claves:
        a, b = izq(k), der(k)
        if a is None or b is None:
            continue
        n += 1
        for c in CAMPOS:
            if canon(c, a.get(c)) != canon(c, b.get(c)):
                cuenta[c] += 1
    return n, cuenta


def main() -> None:
    openai = cargar_openai(JSON_OPENAI)
    asus = cargar_asus(CSV_ASUS)
    claves = sorted(set(openai) & set(asus))

    print(f"Comprobantes en ambos lados: {len(claves)}")
    print(f"  solo en OpenAI: {len(set(openai) - set(asus))}")
    print(f"  solo en ASUS:   {len(set(asus) - set(openai))}")

    def de_openai(corrida):
        return lambda k: openai.get(k, {}).get(corrida)

    def de_asus(k):
        fila = asus.get(k)
        # `ok != SI` es un fallo de la ASUS, no un desacuerdo. Se cuenta aparte.
        return fila if fila and fila.get("ok") == "SI" else None

    n_piso, piso = comparar(de_openai("viejo"), de_openai("viejo2"), claves)
    n_vs, contra = comparar(de_asus, de_openai("viejo"), claves)

    print("\n=== 1. DIFF contra el piso de ruido ===")
    print(f"{'campo':<20}{'OpenAI vs sí mismo':>20}{'ASUS vs OpenAI':>17}")
    print("-" * 60)
    for c in CAMPOS:
        marca = " *" if c in CRITICOS else "  "
        print(f"{c:<18}{marca}{piso[c]:>12}/{n_piso:<5}{contra[c]:>10}/{n_vs}")
    print("\n(* = campo crítico: plata o identidad)")
    print("Ojo: este cuadro NO dice quién tiene razón. Para eso está el punto 3.")

    print("\n=== 2. SALUD ESTRUCTURAL: valores imposibles sobre el total ===")
    print(f"{'campo':<18}{'ASUS':>10}{'OpenAI':>10}{'OpenAI 2da':>13}")
    print("-" * 51)
    for campo, valida in CON_VERIFICADOR.items():
        def malos(traer) -> int:
            total = 0
            for k in claves:
                fila = traer(k)
                if not fila:
                    continue
                valor = fila.get(campo)
                # Vacío no es inválido: abstenerse es una respuesta legítima.
                if solo_digitos(valor) and not valida(valor):
                    total += 1
            return total

        print(f"{campo:<18}{malos(de_asus):>10}{malos(de_openai('viejo')):>10}"
              f"{malos(de_openai('viejo2')):>13}")
    print("\nSi las dos columnas de OpenAI dan casi igual, no es ruido de serving:")
    print("es un error sistemático y reproducible del modelo.")

    print("\n=== 3. ADJUDICACIÓN: quién tiene razón en cada desacuerdo ===")
    total = Counter()
    for campo, valida in CON_VERIFICADOR.items():
        parcial = Counter()
        perdidas = []
        for k in claves:
            fila_a, fila_o = de_asus(k), de_openai("viejo")(k)
            if not fila_a or not fila_o:
                continue
            va, vo = fila_a.get(campo), fila_o.get(campo)
            if solo_digitos(va) == solo_digitos(vo):
                continue
            hay_a, hay_o = bool(solo_digitos(va)), bool(solo_digitos(vo))
            ok_a, ok_o = valida(va), valida(vo)
            if not hay_a and hay_o:
                v = "OpenAI inventó (ASUS vacío)" if not ok_o else "ASUS se abstuvo (OpenAI válido)"
            elif hay_a and not hay_o:
                v = "ASUS llenó lo que OpenAI dejó vacío"
            elif ok_a and not ok_o:
                v = "gana ASUS (OpenAI mal formado)"
            elif ok_o and not ok_a:
                v = "gana OpenAI (ASUS mal formado)"
            elif ok_a and ok_o:
                v = "ambos válidos - indecidible"
            else:
                v = "los dos mal formados"
            parcial[v] += 1
            total[v] += 1
            if v.startswith("gana OpenAI"):
                perdidas.append((k, va, vo))

        print(f"\n  {campo}  ({sum(parcial.values())} desacuerdos)")
        for v, n in parcial.most_common():
            print(f"     {n:>3}  {v}")
        # Las derrotas de la ASUS se listan siempre: son las que hay que mirar.
        for k, va, vo in perdidas:
            print(f"          ! {k[:44]:<44} ASUS={va!r} OpenAI={vo!r}")

    print("\n=== VEREDICTO ===")
    for v, n in total.most_common():
        print(f"  {n:>4}  {v}")
    gana_asus = sum(n for v, n in total.items()
                    if v.startswith("gana ASUS") or v.startswith("OpenAI inventó"))
    gana_openai = sum(n for v, n in total.items() if v.startswith("gana OpenAI"))
    print(f"\n  ASUS demostrablemente mejor:   {gana_asus}")
    print(f"  OpenAI demostrablemente mejor: {gana_openai}")


if __name__ == "__main__":
    main()
