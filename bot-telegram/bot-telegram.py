#!/usr/bin/env python3
"""
Bot de Telegram para descargar videos con yt-dlp — hp-server.

Uso: Roger manda un link en el chat del bot (TikTok, Instagram, YouTube,
páginas web, Facebook o X) y el bot lo baja en el servidor, lo guarda en
descargas-bot/<sitio>/ y le confirma título, peso y dónde quedó.
Si el video pesa 50 MB o menos, además se lo devuelve en el mismo chat.
Si es una playlist de YouTube, la baja completa (máx 50 videos) a
descargas-bot/youtube/<título de la playlist>/ y avisa con un resumen.
También acepta links magnet y archivos .torrent: los agrega a qBittorrent
y la película queda en la biblioteca Torrent de Jellyfin.

  - Solo obedece al ID numérico de Telegram de Roger (lista blanca).
  - Polling: el bot sale a buscar mensajes, no escucha en ningún puerto.
  - Una descarga a la vez; los links que llegan mientras tanto esperan en cola.
  - Antes de bajar, revisa el espacio libre; si no hay sitio, avisa y no baja.
  - Nunca sobrescribe un video ya existente (el nombre lleva el ID del video).

Configuración (config.json junto al script, permisos 600):
  {
    "telegram": {"token": "TOKEN_DE_BOTFATHER", "user_id": "ID_NUMERICO"},
    "base_dir": "/home/roger1317/descargas-bot",
    "min_espacio_libre_gb": 1
  }
El token y el ID también se pueden pasar por entorno:
  TELEGRAM_BOT_TOKEN, TELEGRAM_USER_ID (tienen prioridad sobre config.json).

Modos de prueba (sin Telegram, útiles en la instalación):
  python3 bot-telegram.py --probar-config
  python3 bot-telegram.py --probar "https://www.youtube.com/watch?v=..."
"""

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_DESCARGAS = "descargas.log"

# Límite de Telegram para que un bot mande archivos: 50 MB.
LIMITE_DEVOLUCION_BYTES = 50 * 1024 * 1024
# Máximo de videos por playlist (para no llenar el disco ni tardar días).
MAX_VIDEOS_PLAYLIST = 50
# yt-dlp: si el link es de un video, bajar solo ese video, no la lista entera.
URL_RE = re.compile(r"https?://\S+")

# qBittorrent: el bot agrega torrents (magnet o .torrent) por su API.
# Desde el propio servidor no pide contraseña (bypass solo-servidor).
QBIT_URL = "http://192.168.1.83:8080"
MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[a-zA-Z0-9]+[^\s\"'<>]*")

# extractor_key de yt-dlp -> carpeta dentro de descargas-bot/
CARPETAS_POR_SITIO = {
    "youtube": "youtube",
    "tiktok": "tiktok",
    "instagram": "instagram",
    "facebook": "facebook",
    "twitter": "x",
    "generic": "web",
}


def log(mensaje):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {mensaje}", flush=True)


def formatear_tamano(nbytes):
    """12345678 -> '11.8 MB'."""
    n = float(nbytes or 0)
    for unidad in ("B", "KB", "MB", "GB"):
        if n < 1024 or unidad == "GB":
            return f"{n:.1f} {unidad}" if unidad != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def carpeta_para_sitio(extractor_key):
    """'TikTok' -> 'tiktok'; 'twitter' -> 'x'; desconocido -> 'web'."""
    clave = (extractor_key or "generic").lower()
    return CARPETAS_POR_SITIO.get(clave, "web")


def es_url_playlist(url):
    """¿Es un link de playlist de YouTube? Un watch?v=...&list=... NO cuenta:
    eso baja solo ese video, como antes."""
    u = (url or "").lower()
    return "youtube.com/playlist" in u or "music.youtube.com/playlist" in u


def limpiar_nombre_carpeta(nombre):
    """Nombre seguro para carpeta: sin caracteres prohibidos, máx 80 chars."""
    limpio = re.sub(r'[\\/:*?"<>|]', "", nombre or "").strip()
    limpio = re.sub(r"\s+", " ", limpio)
    return (limpio or "playlist")[:80]


def info_playlist(url):
    """Ficha de una playlist con yt-dlp (--flat-playlist, sin bajar nada).
    Devuelve (titulo_playlist, [(id_video, titulo_video), ...]).
    Lanza DescargaError si no es una playlist o no se puede leer.

    Nota: con --flat-playlist yt-dlp devuelve UN JSON por video (una línea
    por entrada), no un solo objeto con 'entries'. Cada entrada de una
    playlist trae playlist_title; un video suelto no lo trae."""
    ruta_ydl = ruta_yt_dlp()
    if not ruta_ydl:
        raise DescargaError("yt-dlp no está instalado en el servidor.")
    cmd = [ruta_ydl, "--dump-json", "--flat-playlist", "--no-warnings",
           "--impersonate", "chrome", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise DescargaError("El sitio tardó demasiado en responder; inténtalo más tarde.")
    if r.returncode != 0:
        raise DescargaError(_mensaje_amable(r.stderr or r.stdout))
    videos = []
    titulo_lista = None
    for linea in (r.stdout or "").splitlines():
        linea = linea.strip()
        if not linea:
            continue
        try:
            entrada = json.loads(linea)
        except Exception:
            continue
        # Solo entradas de una playlist: tienen playlist_title.
        if not entrada.get("playlist_title"):
            continue
        if titulo_lista is None:
            titulo_lista = entrada.get("playlist_title") or "playlist"
        vid = entrada.get("id")
        if vid:
            videos.append((vid, entrada.get("title") or vid))
    if not titulo_lista or not videos:
        raise DescargaError("Ese link no es una playlist con videos.")
    return titulo_lista, videos


def extraer_urls(texto):
    """Saca los links http(s) de un mensaje, sin signos de puntuación final."""
    urls = []
    for m in URL_RE.findall(texto or ""):
        urls.append(m.rstrip(").,;!?"))
    return urls


def extraer_magnets(texto):
    """Saca los links magnet de un mensaje, sin puntuación final."""
    return [m.rstrip(").,;!?") for m in MAGNET_RE.findall(texto or "")]


def infohash_de_magnet(magnet):
    """Hash (hex o base32, en minúsculas) de un link magnet, o None."""
    m = re.search(r"xt=urn:btih:([a-zA-Z0-9]+)", magnet or "")
    return m.group(1).lower() if m else None


def qbit_agregar_magnet(magnet, qbit_url):
    """Agrega un magnet a qBittorrent. Devuelve (ok, motivo)."""
    try:
        r = requests.post(f"{qbit_url}/api/v2/torrents/add",
                          data={"urls": magnet}, timeout=15)
        if r.status_code == 200:
            return True, ""
        return False, f"qBittorrent respondió HTTP {r.status_code}."
    except Exception as e:
        return False, f"no se pudo contactar a qBittorrent ({e})."


def qbit_agregar_archivo(ruta_archivo, qbit_url):
    """Sube un archivo .torrent a qBittorrent. Devuelve (ok, motivo)."""
    try:
        with open(ruta_archivo, "rb") as f:
            r = requests.post(
                f"{qbit_url}/api/v2/torrents/add",
                files={"torrents": (os.path.basename(ruta_archivo), f,
                                    "application/x-bittorrent")},
                timeout=60)
        if r.status_code == 200:
            return True, ""
        return False, f"qBittorrent respondió HTTP {r.status_code}."
    except Exception as e:
        return False, f"no se pudo contactar a qBittorrent ({e})."


def qbit_nombre_torrent(infohash, qbit_url, intentos=6):
    """Nombre del torrent por su hash, esperando a que aparezca (hasta ~12 s).
    Devuelve el nombre o None si no aparece."""
    for _ in range(intentos):
        try:
            r = requests.get(f"{qbit_url}/api/v2/torrents/info",
                             params={"hashes": infohash}, timeout=10)
            if r.status_code == 200:
                lista = r.json()
                if lista:
                    return lista[0].get("name") or None
        except Exception:
            pass
        time.sleep(2)
    return None


def cargar_config(ruta=CONFIG_PATH):
    """Lee config.json y aplica los valores por defecto. El entorno manda."""
    cfg = {}
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        log(f"No existe {ruta}; se usará el entorno si tiene los datos.")
    except Exception as e:
        log(f"No se pudo leer {ruta}: {e}")
        return None
    cfg.setdefault("telegram", {})
    cfg["telegram"].setdefault("token", "")
    cfg["telegram"].setdefault("user_id", "")
    cfg.setdefault("base_dir", "/home/roger1317/descargas-bot")
    cfg.setdefault("min_espacio_libre_gb", 1)
    cfg.setdefault("qbit_url", QBIT_URL)
    cfg["qbit_url"] = os.environ.get("QBIT_URL") or cfg["qbit_url"]
    cfg["telegram"]["token"] = (
        os.environ.get("TELEGRAM_BOT_TOKEN") or cfg["telegram"]["token"]
    )
    cfg["telegram"]["user_id"] = (
        os.environ.get("TELEGRAM_USER_ID") or cfg["telegram"]["user_id"]
    )
    return cfg


def config_valida(cfg):
    """True solo si hay token real y un ID numérico. Devuelve el motivo si no."""
    if not cfg:
        return False, "no se pudo leer la configuración"
    token = str(cfg.get("telegram", {}).get("token", "")).strip()
    user_id = str(cfg.get("telegram", {}).get("user_id", "")).strip()
    if not token or token.startswith("TU_"):
        return False, "falta el token del bot (config.json -> telegram.token)"
    if not user_id or user_id.startswith("TU_") or not user_id.isdigit():
        return False, "falta el ID numérico de Roger (config.json -> telegram.user_id)"
    return True, ""


# ---------- Telegram (API directa, como la app de cámaras) ----------

def api_telegram(token, metodo, timeout=60, **kwargs):
    url = f"https://api.telegram.org/bot{token}/{metodo}"
    r = requests.post(url, timeout=timeout, **kwargs)
    try:
        data = r.json()
    except Exception:
        return {"ok": False, "description": f"HTTP {r.status_code} sin JSON"}
    return data


def enviar_mensaje(token, chat_id, texto, timeout=15):
    try:
        res = api_telegram(token, "sendMessage", timeout=timeout,
                           data={"chat_id": chat_id, "text": texto})
        if not res.get("ok"):
            log(f"sendMessage falló: {res.get('description')}")
        return bool(res.get("ok"))
    except Exception as e:
        log(f"sendMessage error: {e}")
        return False


def enviar_video(token, chat_id, ruta_video, caption, timeout=300):
    try:
        with open(ruta_video, "rb") as f:
            res = api_telegram(
                token, "sendVideo", timeout=timeout,
                data={"chat_id": chat_id, "caption": caption},
                files={"video": (os.path.basename(ruta_video), f, "video/mp4")},
            )
        if not res.get("ok"):
            log(f"sendVideo falló: {res.get('description')}")
        return bool(res.get("ok"))
    except Exception as e:
        log(f"sendVideo error: {e}")
        return False


# ---------- Descargas ----------

class DescargaError(Exception):
    """Fallo al bajar un video, con mensaje claro para el chat."""


def espacio_libre_gb(ruta):
    try:
        return shutil.disk_usage(ruta).free / (1024 ** 3)
    except Exception:
        return 0.0


def _mensaje_amable(stderr):
    """Traduce el error de yt-dlp a algo que Roger entienda."""
    texto = (stderr or "").lower()
    if "private video" in texto or "video is private" in texto:
        return "Ese video es privado, no se puede bajar."
    if "video unavailable" in texto or "removed" in texto or "deleted" in texto:
        return "Ese video ya no está disponible (borrado o retirado)."
    if "login required" in texto or "log in" in texto or "cookies" in texto:
        return "Ese sitio pidió inicio de sesión; sin cuenta no se puede bajar."
    if "unsupported url" in texto or "no video" in texto:
        return "Ese link no es un video que yt-dlp sepa bajar."
    if "no space left" in texto or "disk full" in texto:
        return "No quedó espacio en el disco; no se bajó nada a medias."
    return "No se pudo bajar ese link. Puede ser privado, borrado o que el sitio cambió."


def ruta_yt_dlp():
    """Ruta al ejecutable yt-dlp: primero junto al intérprete de Python que
    corre el bot (el venv del servicio), y si no, lo que haya en el PATH."""
    junto_a_python = os.path.join(os.path.dirname(sys.executable), "yt-dlp")
    if os.path.isfile(junto_a_python) and os.access(junto_a_python, os.X_OK):
        return junto_a_python
    return shutil.which("yt-dlp")


def _formato_yt_dlp():
    """Si hay ffmpeg, baja video+audio y los une a mp4; si no, un solo archivo."""
    if shutil.which("ffmpeg"):
        return "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"
    log("Sin ffmpeg en el servidor: se bajará un solo archivo por video.")
    return "b[ext=mp4]/b"


def descargar_video(url, base_dir, min_libre_gb=1.0, subcarpeta=None):
    """Baja un video con yt-dlp. Devuelve dict con titulo, ruta, tamano y sitio.
    Lanza DescargaError con mensaje claro si algo falla; no deja archivos a medias.

    Primero pide la ficha del video (--dump-json) para saber el sitio real
    (TikTok, YouTube, ...) y el peso aproximado; con eso se elige la carpeta
    (tiktok, youtube, ...) y se revisa el espacio libre antes de bajar.
    subcarpeta: si se pasa (p. ej. el título de una playlist), el video queda
    en descargas-bot/<sitio>/<subcarpeta>/ en vez de descargas-bot/<sitio>/."""
    ruta_ydl = ruta_yt_dlp()
    if not ruta_ydl:
        raise DescargaError("yt-dlp no está instalado en el servidor.")
    # 1) Ficha del video: sitio, título y peso esperado.
    cmd_info = [ruta_ydl, "--dump-json", "--no-playlist", "--no-warnings",
                "--impersonate", "chrome",
                "--extractor-args", "youtube:player_client=android",
                "-f", _formato_yt_dlp(), url]
    try:
        r = subprocess.run(cmd_info, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise DescargaError("El sitio tardó demasiado en responder; inténtalo más tarde.")
    if r.returncode != 0:
        raise DescargaError(_mensaje_amable(r.stderr or r.stdout))
    try:
        info = json.loads((r.stdout or "").strip().splitlines()[0])
    except Exception:
        raise DescargaError("No se pudo leer la información de ese link.")
    sitio = carpeta_para_sitio(info.get("extractor_key"))
    peso_esperado = info.get("filesize") or info.get("filesize_approx") or 0
    # 2) Espacio libre: al menos el mínimo configurado y el peso esperado.
    libre_gb = espacio_libre_gb(base_dir)
    necesario_gb = max(float(min_libre_gb), (peso_esperado or 0) / (1024 ** 3) + 0.1)
    if libre_gb < necesario_gb:
        raise DescargaError(
            f"No hay espacio en el servidor (quedan {libre_gb:.1f} GB y este "
            f"video pesa unos {formatear_tamano(peso_esperado)}).")
    # 3) Descarga a descargas-bot/<sitio>/ (o <sitio>/<subcarpeta>/ si es
    # parte de una playlist) con nombre claro y sin sobrescribir.
    partes = [base_dir, sitio]
    if subcarpeta:
        partes.append(subcarpeta)
    plantilla = os.path.join(
        *partes,
        "%(title).120B [%(upload_date)s] [%(id)s].%(ext)s",
    )
    cmd = [
        ruta_ydl,
        "--no-playlist",
        "--no-warnings",
        "--impersonate", "chrome",
        "--extractor-args", "youtube:player_client=android",
        "--retries", "3",
        "--socket-timeout", "30",
        "-f", _formato_yt_dlp(),
        "--merge-output-format", "mp4",
        "--no-overwrites",
        "--print", "after_move:filename",
        "-o", plantilla,
        url,
    ]
    log(f"Descargando ({sitio}): {info.get('title') or url}")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        raise DescargaError("La descarga tardó demasiado (más de 30 min) y se canceló.")
    if r.returncode != 0:
        # Limpiar archivos .part que hayan quedado a medias.
        for raiz, _, archivos in os.walk(base_dir):
            for a in archivos:
                if a.endswith(".part"):
                    try:
                        os.remove(os.path.join(raiz, a))
                    except Exception:
                        pass
        raise DescargaError(_mensaje_amable(r.stderr or r.stdout))
    # La última línea de --print after_move:filename es el archivo final.
    rutas = [l.strip() for l in (r.stdout or "").splitlines() if l.strip()]
    ruta_final = rutas[-1] if rutas else ""
    if not ruta_final or not os.path.isfile(ruta_final):
        raise DescargaError("yt-dlp terminó pero no apareció el archivo final.")
    tamano = os.path.getsize(ruta_final)
    if tamano <= 0:
        try:
            os.remove(ruta_final)
        except Exception:
            pass
        raise DescargaError("El archivo bajado quedó vacío.")
    return {
        "titulo": os.path.basename(ruta_final),
        "ruta": ruta_final,
        "tamano": tamano,
        "sitio": sitio,
    }


def registrar_descarga(base_dir, sitio, titulo, tamano):
    """Una línea por descarga en descargas-bot/descargas.log."""
    try:
        ruta_log = os.path.join(base_dir, LOG_DESCARGAS)
        with open(ruta_log, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M')} | {sitio} | "
                    f"{titulo} | {formatear_tamano(tamano)}\n")
    except Exception as e:
        log(f"No se pudo escribir el registro de descargas: {e}")


def contar_descargas(base_dir):
    try:
        with open(os.path.join(base_dir, LOG_DESCARGAS), "r", encoding="utf-8") as f:
            return sum(1 for _ in f)
    except Exception:
        return 0


# ---------- El bot ----------

TEXTO_AYUDA = (
    "Mándame un link de TikTok, Instagram, YouTube, una página web, "
    "Facebook o X y lo bajo en el servidor.\n\n"
    "Si es una playlist de YouTube, la bajo completa (máx 50 videos) "
    "y te aviso cuando termine.\n\n"
    "Un video de 50 MB o menos te lo devuelvo aquí mismo; si pesa más, "
    "queda guardado y lo ves en Jellyfin o en casa.\n\n"
    "También agrego torrents: mándame un link magnet o un archivo "
    ".torrent y lo pongo a bajar en qBittorrent; cuando termine lo ves "
    "en Jellyfin (biblioteca Torrent).\n\n"
    "/estado — ver si estoy vivo, cuánto espacio libre queda y cuántas "
    "descargas llevo."
)


class BotDescargas:
    def __init__(self, cfg):
        self.token = str(cfg["telegram"]["token"]).strip()
        self.user_id = int(str(cfg["telegram"]["user_id"]).strip())
        self.base_dir = cfg["base_dir"]
        self.min_libre_gb = float(cfg.get("min_espacio_libre_gb", 1))
        self.qbit_url = str(cfg.get("qbit_url") or QBIT_URL).strip().rstrip("/")
        self.cola = queue.Queue()
        self.trabajando = None  # url que se está bajando ahora, o None
        self._lock = threading.Lock()
        self._parar = threading.Event()
        os.makedirs(self.base_dir, exist_ok=True)
        for sub in ("tiktok", "instagram", "youtube", "facebook", "x", "web"):
            os.makedirs(os.path.join(self.base_dir, sub), exist_ok=True)

    def _es_roger(self, update):
        try:
            return update["message"]["from"]["id"] == self.user_id
        except Exception:
            return False

    def _responder(self, chat_id, texto):
        enviar_mensaje(self.token, chat_id, texto)

    def estado_texto(self):
        libre = espacio_libre_gb(self.base_dir)
        total = contar_descargas(self.base_dir)
        ahora = self.trabajando or "nada ahora"
        return (f"Estoy vivo.\nEspacio libre: {libre:.1f} GB\n"
                f"Descargas: {total}\nBajando: {ahora}")

    def _procesar_playlist(self, chat_id, url):
        """Una playlist de YouTube: bajar todos los videos al servidor
        (descargas-bot/youtube/<título de la playlist>/) y mandar un resumen
        al final. No se manda cada video al chat para no inundarlo."""
        try:
            titulo_lista, videos = info_playlist(url)
        except DescargaError as e:
            self._responder(chat_id, str(e))
            return
        total = len(videos)
        aviso_limite = ""
        if total > MAX_VIDEOS_PLAYLIST:
            aviso_limite = (f"\n(La playlist tiene {total} videos; "
                            f"bajo los primeros {MAX_VIDEOS_PLAYLIST}.)")
            videos = videos[:MAX_VIDEOS_PLAYLIST]
        self._responder(
            chat_id,
            f"Es una playlist: {titulo_lista}\n"
            f"Bajando {len(videos)} videos al servidor… esto puede tardar."
            f"{aviso_limite}")
        carpeta = limpiar_nombre_carpeta(titulo_lista)
        bajados = []
        fallidos = []
        peso_total = 0
        for vid, titulo_video in videos:
            video_url = f"https://www.youtube.com/watch?v={vid}"
            try:
                info = descargar_video(video_url, self.base_dir,
                                       self.min_libre_gb, subcarpeta=carpeta)
            except DescargaError as e:
                msg = str(e)
                fallidos.append((titulo_video, msg))
                if "espacio" in msg.lower():
                    log(f"Playlist '{titulo_lista}': sin espacio, se detiene.")
                    break
                continue
            registrar_descarga(self.base_dir, info["sitio"],
                               info["titulo"], info["tamano"])
            bajados.append(info)
            peso_total += info["tamano"]
        n_ok = len(bajados)
        n_fallo = len(fallidos)
        resumen = (f"Playlist lista: {titulo_lista}\n"
                   f"Bajados: {n_ok} de {len(videos)} videos\n"
                   f"Peso total: {formatear_tamano(peso_total)}\n"
                   f"Quedaron en: descargas-bot/youtube/{carpeta}/\n"
                   "Los ves en Jellyfin (biblioteca Videos descargados).")
        if n_fallo:
            nombres_fallo = "\n".join(f"• {t}" for t, _ in fallidos[:5])
            resumen += f"\n\nFallaron {n_fallo}:\n{nombres_fallo}"
            if n_fallo > 5:
                resumen += f"\n(y {n_fallo - 5} más)"
        self._responder(chat_id, resumen)

    def _agregar_magnet(self, chat_id, magnet):
        """Un link magnet: agregarlo a qBittorrent y confirmar con el nombre."""
        infohash = infohash_de_magnet(magnet)
        if not infohash:
            self._responder(chat_id, "Ese magnet no se entiende (le falta el hash).")
            return
        ok, motivo = qbit_agregar_magnet(magnet, self.qbit_url)
        if not ok:
            self._responder(chat_id, f"No pude agregar el torrent: {motivo}")
            return
        nombre = qbit_nombre_torrent(infohash, self.qbit_url)
        if nombre:
            self._responder(
                chat_id,
                f"Torrent agregado: {nombre}\n"
                "Se está descargando en qBittorrent. Cuando termine lo ves "
                "en Jellyfin (biblioteca Torrent).")
        else:
            self._responder(
                chat_id,
                "Torrent agregado a qBittorrent.\n"
                "Cuando termine lo ves en Jellyfin (biblioteca Torrent).")

    def _agregar_archivo_torrent(self, chat_id, file_id, nombre_archivo):
        """Un archivo .torrent: bajarlo de Telegram y subirlo a qBittorrent."""
        try:
            res = api_telegram(self.token, "getFile", data={"file_id": file_id})
            if not res.get("ok"):
                self._responder(chat_id, "No pude bajar ese archivo .torrent de Telegram.")
                return
            ruta_remota = res["result"]["file_path"]
            url = f"https://api.telegram.org/file/bot{self.token}/{ruta_remota}"
            r = requests.get(url, timeout=60)
            if r.status_code != 200:
                self._responder(chat_id, "No pude bajar ese archivo .torrent de Telegram.")
                return
            ruta_tmp = os.path.join("/tmp", f"bot-torrent-{int(time.time())}.torrent")
            with open(ruta_tmp, "wb") as f:
                f.write(r.content)
        except Exception as e:
            log(f"Error bajando .torrent de Telegram: {e}")
            self._responder(chat_id, "No pude bajar ese archivo .torrent de Telegram.")
            return
        try:
            ok, motivo = qbit_agregar_archivo(ruta_tmp, self.qbit_url)
        finally:
            try:
                os.remove(ruta_tmp)
            except Exception:
                pass
        if not ok:
            self._responder(chat_id, f"No pude agregar el torrent: {motivo}")
            return
        self._responder(
            chat_id,
            f"Torrent agregado: {nombre_archivo}\n"
            "Se está descargando en qBittorrent. Cuando termine lo ves "
            "en Jellyfin (biblioteca Torrent).")

    def _trabajar_cola(self):
        """Hilo trabajador: una descarga a la vez, en orden de llegada."""
        while not self._parar.is_set():
            try:
                chat_id, url = self.cola.get(timeout=1)
            except queue.Empty:
                continue
            with self._lock:
                self.trabajando = url
            try:
                libre = espacio_libre_gb(self.base_dir)
                if libre < self.min_libre_gb:
                    self._responder(
                        chat_id,
                        f"No hay espacio en el servidor (quedan {libre:.1f} GB). "
                        "Libera algo y vuelve a mandar el link.")
                    continue
                if es_url_playlist(url):
                    self._procesar_playlist(chat_id, url)
                    continue
                self._responder(chat_id, f"Descargando…\n{url}")
                info = descargar_video(url, self.base_dir, self.min_libre_gb)
                registrar_descarga(self.base_dir, info["sitio"],
                                   info["titulo"], info["tamano"])
                rel = os.path.relpath(info["ruta"], os.path.dirname(self.base_dir))
                texto = (f"Listo: {info['titulo']}\n"
                         f"Peso: {formatear_tamano(info['tamano'])}\n"
                         f"Quedó en: {rel}")
                if info["tamano"] <= LIMITE_DEVOLUCION_BYTES:
                    if not enviar_video(self.token, chat_id, info["ruta"], texto):
                        self._responder(chat_id, texto + "\n(No pude devolverlo en el chat.)")
                else:
                    self._responder(
                        chat_id,
                        texto + "\nPesa más de 50 MB, así que no lo puedo devolver "
                        "por Telegram; lo ves en Jellyfin o en casa.")
            except DescargaError as e:
                self._responder(chat_id, str(e))
            except Exception as e:
                log(f"Error inesperado bajando {url}: {e}")
                self._responder(chat_id, "Algo falló al bajar ese link; no quedó nada a medias.")
            finally:
                with self._lock:
                    self.trabajando = None
                self.cola.task_done()

    def _procesar_mensaje(self, update):
        """Un mensaje de Telegram: comandos, links, o ignorar si no es Roger."""
        mensaje = update.get("message") or {}
        if not self._es_roger(update):
            # Cualquier otro chat se ignora por completo, sin responder.
            try:
                log(f"Mensaje ignorado de otro usuario: {mensaje.get('from', {}).get('id')}")
            except Exception:
                pass
            return
        chat_id = mensaje.get("chat", {}).get("id")
        texto = (mensaje.get("text") or mensaje.get("caption") or "").strip()
        documento = mensaje.get("document") or {}
        if not chat_id or (not texto and not documento):
            return
        if texto.startswith("/start") or texto.startswith("/help"):
            self._responder(chat_id, TEXTO_AYUDA)
            return
        if texto.startswith("/estado"):
            self._responder(chat_id, self.estado_texto())
            return
        magnets = extraer_magnets(texto)
        if magnets:
            for magnet in magnets:
                self._agregar_magnet(chat_id, magnet)
            return
        nombre_doc = documento.get("file_name") or ""
        if nombre_doc.lower().endswith(".torrent") and documento.get("file_id"):
            self._agregar_archivo_torrent(chat_id, documento["file_id"], nombre_doc)
            return
        urls = extraer_urls(texto)
        if not urls:
            self._responder(chat_id, "Mándame un link de video y lo bajo.\n\n" + TEXTO_AYUDA)
            return
        for url in urls:
            if self.cola.qsize() > 0 or self.trabajando is not None:
                self._responder(chat_id, f"En cola (posición {self.cola.qsize() + 1}):\n{url}")
            self.cola.put((chat_id, url))

    def correr(self):
        """Polling: pedir mensajes nuevos a Telegram hasta que se pare el servicio."""
        log("Bot de descargas arrancando (polling, sin puertos abiertos).")
        if not ruta_yt_dlp():
            log("AVISO: yt-dlp no está instalado; las descargas fallarán hasta instalarlo.")
        if not shutil.which("ffmpeg"):
            log("AVISO: sin ffmpeg, los videos se bajarán en un solo archivo (sin unir audio y video).")
        threading.Thread(target=self._trabajar_cola, daemon=True).start()
        offset = None
        while not self._parar.is_set():
            try:
                params = {"timeout": 30, "allowed_updates": ["message"]}
                if offset:
                    params["offset"] = offset
                res = api_telegram(self.token, "getUpdates", timeout=45, data=params)
                if not res.get("ok"):
                    log(f"getUpdates falló: {res.get('description')}; reintentando en 10 s.")
                    time.sleep(10)
                    continue
                for update in res.get("result", []):
                    offset = update["update_id"] + 1
                    try:
                        self._procesar_mensaje(update)
                    except Exception as e:
                        log(f"Error procesando un mensaje: {e}")
            except requests.exceptions.RequestException as e:
                log(f"Sin conexión a Telegram ({e}); reintentando en 10 s.")
                time.sleep(10)
            except Exception as e:
                log(f"Error en polling: {e}; reintentando en 10 s.")
                time.sleep(10)

    def parar(self):
        self._parar.set()


def revisar_entorno(cfg):
    """Revisión de arranque: imprime qué falta antes de salir con error."""
    ok, motivo = config_valida(cfg)
    if not ok:
        log(f"No se puede arrancar: {motivo}.")
        return False
    if not ruta_yt_dlp():
        log("AVISO: yt-dlp no está instalado todavía (se instala en la Fase 1).")
    return True


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cfg = cargar_config()
    if "--probar-config" in argv:
        ok, motivo = config_valida(cfg)
        if ok:
            print("Configuración OK.")
            print(f"  Carpeta de descargas: {cfg['base_dir']}")
            os.makedirs(cfg["base_dir"], exist_ok=True)
            print(f"  Espacio libre: {espacio_libre_gb(cfg['base_dir']):.1f} GB")
            print(f"  yt-dlp: {'sí' if ruta_yt_dlp() else 'NO instalado'}")
            print(f"  ffmpeg: {'sí' if shutil.which('ffmpeg') else 'no (se baja un solo archivo)'}")
            return 0
        print(f"Configuración incompleta: {motivo}")
        return 2
    if "--probar" in argv:
        try:
            url = argv[argv.index("--probar") + 1]
        except (ValueError, IndexError):
            print("Uso: bot-telegram.py --probar <url>")
            return 2
        if not cfg:
            print("No hay configuración.")
            return 2
        base = cfg.get("base_dir", "/home/roger1317/descargas-bot")
        os.makedirs(base, exist_ok=True)
        try:
            info = descargar_video(url, base, cfg.get("min_espacio_libre_gb", 1))
        except DescargaError as e:
            print(f"Fallo: {e}")
            return 1
        print(f"OK: {info['titulo']}")
        print(f"  Peso: {formatear_tamano(info['tamano'])}")
        print(f"  Ruta: {info['ruta']}")
        return 0
    if not revisar_entorno(cfg):
        return 2
    bot = BotDescargas(cfg)

    def al_recibir_senal(signum, _frame):
        log("Señal de apagado recibida, parando el bot…")
        bot.parar()

    signal.signal(signal.SIGTERM, al_recibir_senal)
    signal.signal(signal.SIGINT, al_recibir_senal)
    try:
        bot.correr()
    except KeyboardInterrupt:
        bot.parar()
    return 0


if __name__ == "__main__":
    sys.exit(main())
