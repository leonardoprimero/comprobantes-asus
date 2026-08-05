# Comprobantes OCR — sesión de Claude en la ASUS

Lee comprobantes de transferencia usando el CLI de `claude` con la suscripción
de esta máquina, en lugar de una API de OCR paga. No hay API key en ningún lado.

```
quien llama ──POST /api/v1/extract──► server.py ──► claude_ocr.py ──► claude -p
                                                          │
                                              sesión nueva por comprobante
```

## Contrato

`POST /api/v1/extract`, header `X-API-Key: <ASUS_OCR_API_KEY>`

```json
{ "file_base64": "<bytes en base64>", "mime_type": "image/jpeg" }
```

Devuelve exactamente los 13 campos que ya consume el cliente Windows —
`storage/excel_storage.py` los mapea uno a uno a las columnas E–O del Excel:

```json
{ "success": true, "source": "claude-asus",
  "data": { "emisor_nombre": "...", "emisor_cuil": "...", "monto": 650000,
            "fecha_operacion": "...", "confianza": 0.95, "...": "..." } }
```

Acepta **imágenes y PDF**. Los 6 PDF del corpus salieron completos leídos
directo, sin poppler.

**`503` significa "no puedo con este, pedíselo a otro"** — nunca `500`. El que
llama debe tratarlo como redirección a su camino alternativo, no como un pedido
mal formado que conviene dejar de mandar. `kind: "busy"` viene con `Retry-After`.

`GET /health` devuelve el historial de la sesión y responde `503` después de
`UNHEALTHY_AFTER` fallos seguidos. **Nunca llama a Claude**: consultar la salud
no debería gastar cuota, y el registro de comprobantes reales es mejor evidencia
que una prueba sintética — dice si el tráfico del cliente se está atendiendo.

## Instalación

```bash
sudo bash instalar.sh
```

Verifica requisitos antes de tocar nada, crea el usuario `comprobantes` con su
propio HOME, arma el venv, genera la clave y deja la unidad de systemd puesta.
**No arranca el servicio**: falta el login de la cuenta del bot, que es
interactivo. El script te dice exactamente qué correr.

## Lo que se midió, y por qué el código es así

Los 126 comprobantes reales del cliente, corridos el 2026-08-05 con Opus 5.

| | |
|---|---|
| Procesados | **126 / 126**, ninguno falló |
| **Sin monto** | **0** |
| CUIL que no validan | 4 filas = **2 transferencias** (fotografiadas dos veces cada una) |
| Sin nombre de emisor | 30 — y son correctos |
| Cuota | $8.97 · promedio $0.071 · 17s por comprobante |

Tres cosas del código salen de acá y no conviene revertirlas sin volver a medir:

**Una sesión nueva por comprobante** (`RECEIPTS_PER_SESSION=1`). Resumir parece
lo barato y es lo caro: la caché de prompt se indexa por **contenido, no por
sesión**, así que el prefijo de ~63k queda tibio una hora y lo lee cualquier
sesión a 0.1x. Reanudar mete el comprobante anterior adentro de ese prefijo, lo
cambia, y obliga a reescribir ~20k tokens.

```
sesión nueva + caché tibia   $0.041      reanudada   $0.240
```

**El comprobante siempre se escribe con el mismo nombre de archivo**. La ruta va
adentro del prompt, y el prompt es el prefijo. Un nombre único por comprobante
cambia el prefijo en cada llamada e invalida la caché entera:

```
ruta única   $0.17      ruta fija   $0.067
```

**El modelo está fijado** (`CLAUDE_MODEL=claude-opus-5`). No es cuestión de
gusto: en el primer comprobante que probamos, Haiku 4.5 convirtió un **DNI
impreso en el comprobante** en un CUIL inventado —con dígito verificador
fabricado y una confianza *mayor* que la de Opus, que había dejado el campo
vacío—. Ese valor habría entrado al Excel del cliente y después habría sido
validado contra ARCA como si fuera real. Heredar "el modelo que esté por
defecto" hace que esa regresión pueda llegar sola un martes cualquiera.

### Dos cosas más que conviene saber

**~63.000 tokens por llamada son piso, no configuración.** Es el harness de
Claude Code: el set completo de herramientas se carga aunque solo permitas
`Read`, y `--setting-sources project` lo movió un 7% costando más. Sacarle la
configuración personal al bot vale por **comportamiento**, no por costo.

**El tráfico espaciado es caro.** Un comprobante que llega más de una hora
después del anterior paga $0.18 en vez de $0.041, porque hay que reescribir la
caché. Tanda seguida sale barato; de a uno cada tanto, no.

Nada de esto se factura: es consumo de suscripción. El número igual importa,
porque es la velocidad a la que se vacía la ventana del plan, y una ventana
agotada significa que los comprobantes del cliente dejan de leerse.

## El bot corre pelado, y el kernel lo hace cumplir

Corre como usuario propio con `ProtectHome=yes` en la unidad. Todo lo que se
cargue a nivel usuario —CLAUDE.md, skills, plugins, MCP, output styles— se
antepone a **cada** comprobante: se paga en cada uno y, peor, cambia la
respuesta. Un asistente al que le pediste calidez termina envolviendo el JSON en
una frase amable; uno al que le pediste que registre lo que aprende va a
intentar hacerlo después de leer un comprobante. Las dos cosas rompen el
`json.loads`, de manera intermitente, en producción.

Eso no impide tener el setup personal completo en esta máquina: va en una cuenta
personal. No se cruzan nunca, que es el punto — el día que cambiás tus skills, el
bot se comporta igual.

## Campos vacíos: son normales

30 de los 126 vinieron sin nombre de emisor, y está bien. Son capturas sacadas
por **el que envía** desde su propia app, que no tiene motivo para imprimir el
nombre del titular de la cuenta. El dato no está en la imagen.

Del lado del cliente ningún campo es obligatorio: `app/extractor.py:507` marca
`requiere_revision = confianza < MIN_CONFIDENCE`. La revisión manual la dispara
la confianza, nada más.

## Sin reintentos, a propósito

Un fallo devuelve 503 y listo. El reintento es el fallback de quien llama: mucho
mejor que gaste medio centavo en el camino pago que agregarle 20 segundos de
espera a un cliente que ya está esperando. Los fallos que vimos —login vencido,
límite de uso— tampoco mejoran reintentando enseguida.

## Falta

- **Cloudflare Tunnel** — el servicio está atado a `127.0.0.1` a propósito.
- **El cambio en `comprobantes-server`**: llamar acá con fallback a OpenAI,
  detrás de `ASUS_OCR_ENABLED`.
- **Telegram.** La alerta que importa no es "la ASUS se cayó" —esa es obvia—
  sino *"hace una hora que responde el camino pago"*, que es lo que parece un
  login vencido: todo funciona y la factura vuelve sin que nadie se entere.
