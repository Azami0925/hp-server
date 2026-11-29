# Bot de Telegram — descargar videos con yt-dlp

Roger manda un link en el chat del bot (TikTok, Instagram, YouTube, páginas
web, Facebook o X) y el bot lo baja en hp-server, lo guarda en
`descargas-bot/<sitio>/` y le confirma título, peso y dónde quedó.
Si pesa 50 MB o menos, además se lo devuelve en el mismo chat.

- **Solo obedece a Roger:** lista blanca por su ID numérico de Telegram.
  Cualquier otro chat se ignora por completo, sin responder.
- **Polling:** el bot sale a buscar mensajes a Telegram; no escucha en ningún
  puerto, no se abre nada en el router.
- **Una descarga a la vez:** los links que llegan mientras tanto esperan en cola.
- **Antes de bajar, mira el espacio libre** (mínimo 1 GB, configurable).
  Si no hay sitio, avisa y no descarga a medias.
- **Nombres claros** (sitio, título, fecha e ID del video) y **nunca sobrescribe**
  un video ya existente.
- **Comandos:** `/start` (ayuda) y `/estado` (vivo, espacio libre, descargas).

Plan completo (fases 0–5): `~/workspace/planes-luis/plan-bot-telegram-descargas.pdf`.

## Archivos

| Archivo | Qué es |
|---|---|
| `bot-telegram.py` | El programa del bot (stdlib + `requests` + `yt-dlp` por línea de comandos). |
| `config.json.example` | Plantilla de la configuración privada. **Nunca subir `config.json` a GitHub** (lleva el token y el ID). |
| `bot-telegram.service` | Unidad systemd, mismo patrón que el monitor y la app de cámaras. |
| `requirements.txt` | `requests` y `yt-dlp` (se instalan en un venv). |

## Estado (28 nov 2026)

- Código y servicio listos en este repo, **sin subir a GitHub todavía**.
- **Falta el token:** Roger ya creó el bot con BotFather; él pone el token
  directo en el servidor, en `config.json` (nunca por chat ni correo).
- **Falta el ID numérico de Roger:** lo pasa por el chat; se anota en
  `config.json -> telegram.user_id`.
- **Falta acceso SSH de Muse al servidor:** la llave pública de este Muse
  todavía no está en `~/.ssh/authorized_keys` de `roger1317` en hp-server.
  Sin eso no se puede instalar nada desde aquí; Roger (o Luis) la agrega con:
  `echo "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFx12PJAvNFN/iFkLHNQHmON2QlEhQMOyUYHQ5lOk9wQ hatch" >> ~/.ssh/authorized_keys`
  (ejecutado en hp-server como `roger1317`).
- Deno 2.9.8 y ffmpeg 7.0.2 estático ya instalados en el servidor
  (28 nov 2026, sin apt: deno en `~/.deno/bin`, ffmpeg en `venv/bin`;
  el servicio ya los tiene en el PATH). El bot usa
  `--impersonate chrome` y cliente Android de YouTube (ver Fase 1).

## Instalación en hp-server (cuando haya acceso)

```bash
# 1. Copiar la carpeta del bot al servidor (desde este repo)
scp -r bot-telegram roger1317@100.100.101.1:/home/roger1317/
# 2. Entrar al servidor
ssh roger1317@100.100.101.1
cd ~/bot-telegram

# 3. Carpetas de descargas (en el disco interno liberado; NUNCA en Toshiba
#    ni dentro de la librería de Immich). El bot también las crea solo al
#    arrancar, pero Jellyfin necesita que existan antes del montaje.
mkdir -p ~/descargas-bot/{tiktok,instagram,youtube,facebook,x,web}

# 4. Entorno virtual e instalación (yt-dlp se actualiza seguido; es
#    mantenimiento normal: pip install -U yt-dlp cuando un sitio falle)
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

# 5. ffmpeg (para unir video+audio a mp4). Si no está, el bot baja un solo
#    archivo por video y avisa al arrancar.
which ffmpeg || sudo apt install -y ffmpeg

# 6. Configuración privada (permisos 600). El token lo pone Roger aquí mismo.
cp config.json.example config.json
chmod 600 config.json
nano config.json   # token de BotFather + ID numérico de Roger

# 7. Probar sin Telegram (Fase 1: un link de TikTok y uno de YouTube)
./venv/bin/python bot-telegram.py --probar-config
./venv/bin/python bot-telegram.py --probar "https://www.youtube.com/watch?v=..."

# 8. Servicio (arranque automático, como el monitor)
sudo cp bot-telegram.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bot-telegram
sudo systemctl status bot-telegram
sudo journalctl -u bot-telegram -f   # ver el registro en vivo
```

> El servicio **no se habilita** hasta tener token e ID en `config.json`:
> sin ellos el programa sale con error claro y systemd lo deja parado tras
> 5 intentos (StartLimitBurst), no en bucle.

## Jellyfin — biblioteca "Videos descargados"

1. Encontrar el compose de Jellyfin en el servidor (la ubicación exacta se
   confirma ahí; el montaje de Avatar fue `/home/roger1317/series:/media/series:ro`):
   ```bash
   find /home/roger1317 -maxdepth 3 -name "docker-compose*" 2>/dev/null
   ```
2. Agregar el montaje a la sección `volumes` del servicio `jellyfin`:
   ```yaml
   - /home/roger1317/descargas-bot:/media/descargas-bot:ro
   ```
   (solo lectura, como el de Series: Jellyfin no debe borrar ni renombrar
   descargas).
3. Recrear el contenedor: `docker compose down && docker compose up -d`
   (desde la carpeta del compose) y verificar adentro:
   `docker exec jellyfin ls /media/descargas-bot`.
4. Crear la biblioteca en la interfaz web de Jellyfin (como se hizo con
   Series): **Bibliotecas → Añadir biblioteca → Videos descargados → carpeta
   `/media/descargas-bot`**. Alternativa por API (requiere clave API de
   Jellyfin): `POST /Library/VirtualFolders` con `Name: "Videos descargados"`
   y `Paths: ["/media/descargas-bot"]`.

## Mantenimiento

- **Actualizar yt-dlp** cuando un sitio deje de bajar:
  `~/bot-telegram/venv/bin/pip install -U yt-dlp` y reiniciar el servicio.
- **Instagram** a veces pide inicio de sesión: queda como caso de Fase 4,
  no bloquea lo demás. El bot responde claro cuando eso pasa.
- **Registro de descargas:** `~/descargas-bot/descargas.log`
  (fecha, sitio, título y peso, una línea por video).
- **Si algo falla:** `sudo systemctl stop bot-telegram` — el monitor, Immich
  y Jellyfin siguen igual; el bot no toca nada de ellos.

## Seguridad

- El token vive solo en `config.json` (600) en hp-server o en
  `/etc/bot-telegram.env` (600). Nunca en GitHub, correo ni chat. Si se
  sospecha que se filtró, se revoca en BotFather y se emite uno nuevo.
- Los links que Roger manda pasan por Telegram (el bot tiene que hablar con
  sus servidores para recibirlos). Para videos públicos no es problema; lo
  privado sigue yendo por Matrix dentro de Tailscale.
- Lo descargado se queda en casa: la única copia que sale es la devolución
  por Telegram (50 MB o menos) al chat de Roger.
