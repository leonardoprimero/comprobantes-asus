#!/usr/bin/env bash
# Instala el servicio de OCR en esta máquina. Idempotente: se puede correr de
# nuevo sin romper nada.
#
#   sudo bash instalar.sh
#
# No deja el servicio andando: falta un paso interactivo (el login de la cuenta
# del bot) que nadie puede hacer por vos. El script termina diciéndote cuál es.
set -euo pipefail

USUARIO=comprobantes
DESTINO=/opt/comprobantes-asus
ESTADO=/var/lib/comprobantes-asus
ENV_FILE=/etc/comprobantes-asus.env
UNIDAD=/etc/systemd/system/comprobantes-asus.service
PUERTO=8110

rojo()  { printf '\033[31m%s\033[0m\n' "$*"; }
verde() { printf '\033[32m%s\033[0m\n' "$*"; }
paso()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }

[[ $EUID -eq 0 ]] || { rojo "Corré esto con sudo."; exit 1; }

ORIGEN="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for f in server.py claude_ocr.py prompt.py comprobantes-asus.service; do
    [[ -f "$ORIGEN/$f" ]] || { rojo "Falta $f junto al instalador."; exit 1; }
done

paso "Requisitos"
# Se chequea antes de tocar nada: un requisito faltante a mitad de camino deja
# una instalación a medias, que es peor que no haber empezado.
CLAUDE_BIN="$(command -v claude || true)"
[[ -n "$CLAUDE_BIN" ]] || { rojo "No encuentro 'claude' en el PATH."; exit 1; }
command -v node >/dev/null || { rojo "No encuentro 'node'."; exit 1; }
python3 -c 'import venv' 2>/dev/null || { rojo "Falta el módulo venv de python3."; exit 1; }
echo "claude : $CLAUDE_BIN"
echo "node   : $(node -v)"
echo "python : $(python3 -V)"

# Un claude instalado dentro de un home personal no le sirve al bot: corre como
# otro usuario y ese directorio suele ser 0700. Mejor decirlo ahora que
# descubrirlo cuando el servicio no arranque.
case "$(readlink -f "$CLAUDE_BIN")" in
    /home/*) rojo "OJO: claude vive en un home personal ($CLAUDE_BIN)."
             rojo "El usuario $USUARIO probablemente no pueda ejecutarlo."
             rojo "Instalalo a nivel sistema antes de seguir."; exit 1;;
esac

paso "Usuario del bot"
if id "$USUARIO" &>/dev/null; then
    echo "ya existe"
else
    # --shell real: el login de más abajo corre COMO este usuario, y una cuenta
    # de sistema con nologin no puede autenticarse a sí misma.
    useradd --system --shell /bin/bash --home-dir "$ESTADO" --create-home "$USUARIO"
    verde "creado"
fi

paso "Directorios"
install -d -o "$USUARIO" -g "$USUARIO" -m 755 "$DESTINO"
install -d -o "$USUARIO" -g "$USUARIO" -m 700 "$ESTADO" "$ESTADO/work" "$ESTADO/spool"
echo "$DESTINO y $ESTADO listos"

paso "Código"
install -o "$USUARIO" -g "$USUARIO" -m 644 \
    "$ORIGEN"/server.py "$ORIGEN"/claude_ocr.py "$ORIGEN"/prompt.py "$DESTINO"/
[[ -f "$ORIGEN/README.md" ]] && install -o "$USUARIO" -g "$USUARIO" -m 644 "$ORIGEN/README.md" "$DESTINO/"
echo "copiado a $DESTINO"

paso "Entorno de Python"
if [[ ! -x "$DESTINO/.venv/bin/uvicorn" ]]; then
    sudo -u "$USUARIO" python3 -m venv "$DESTINO/.venv"
    sudo -u "$USUARIO" "$DESTINO/.venv/bin/pip" install --quiet --upgrade pip
    sudo -u "$USUARIO" "$DESTINO/.venv/bin/pip" install --quiet fastapi uvicorn
    verde "venv creado"
else
    echo "ya estaba"
fi

paso "Configuración"
if [[ -f "$ENV_FILE" ]]; then
    echo "$ENV_FILE ya existe, no lo piso"
    CLAVE="$(grep -E '^ASUS_OCR_API_KEY=' "$ENV_FILE" | cut -d= -f2- || true)"
else
    # Se genera acá para que no exista una clave por defecto que alguien pueda
    # adivinar, ni un paso manual que sea fácil saltearse.
    CLAVE="$(head -c 32 /dev/urandom | base64 | tr -d '/+=' | head -c 40)"
    cat > "$ENV_FILE" <<EOF
# Clave compartida con quien llama a este servicio. Sin ella no arranca.
ASUS_OCR_API_KEY=$CLAVE

# Una sesión nueva por comprobante: medido, resumir sale 6 veces más caro.
RECEIPTS_PER_SESSION=1

# Fijado a propósito. Haiku inventó un CUIL a partir de un DNI en la primera
# prueba; Opus dejó el campo vacío, que es lo correcto.
CLAUDE_MODEL=claude-opus-5

CLAUDE_BIN=$CLAUDE_BIN
CLAUDE_WORKDIR=$ESTADO/work
CLAUDE_SPOOL=$ESTADO/spool
CLAUDE_TIMEOUT=180

# Cuántos pueden esperar antes de rechazar. Rechazar rápido manda al que llama
# a su camino alternativo; hacerlo esperar lo manda a un timeout.
MAX_QUEUE=3
UNHEALTHY_AFTER=3
EOF
    chmod 600 "$ENV_FILE"
    verde "$ENV_FILE creado"
fi

paso "Servicio"
install -m 644 "$ORIGEN/comprobantes-asus.service" "$UNIDAD"
systemctl daemon-reload
echo "unidad instalada (todavía sin arrancar)"

LOGUEADO=no
[[ -f "$ESTADO/.claude/.credentials.json" ]] && LOGUEADO=si

cat <<EOF

$(verde "=== instalado ===")

  código      $DESTINO
  estado      $ESTADO
  config      $ENV_FILE
  clave       $CLAVE

EOF

if [[ "$LOGUEADO" == "no" ]]; then
cat <<EOF
$(rojo "FALTA UN PASO, y es interactivo:")

  1) Logueate con la cuenta del bot (abre el navegador, /login, y salís):

       sudo -u $USUARIO -H claude

  2) Comprobá que responde pelado — tiene que decir OK y nada más:

       sudo -u $USUARIO -H claude -p "reply with exactly: OK"

  3) Recién ahí, arrancá el servicio:

       sudo systemctl enable --now comprobantes-asus
       curl -s localhost:$PUERTO/health | python3 -m json.tool

EOF
else
cat <<EOF
La cuenta del bot ya está logueada. Arrancá con:

  sudo systemctl enable --now comprobantes-asus
  curl -s localhost:$PUERTO/health | python3 -m json.tool

EOF
fi
